"""Regression tests for Ponytail Round-6 full-repo audit fixes (Findings #1–#18)."""

from __future__ import annotations

import base64
import json
import sqlite3
import subprocess
import threading
import wave
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from hawedit.sentences import Sentence
from hawedit.transcripts import Word


def test_finding1_2_studio_ui_master_export_and_revise_contracts() -> None:
    """Findings #1 & #2: Studio JS sends string repairs, guards previewEpoch, 5-min timeout."""
    from hawedit.studio_ui import DASHBOARD_HTML

    assert "async function api(path, options = {}, timeoutMs = 30000)" in DASHBOARD_HTML
    assert "300000" in DASHBOARD_HTML
    assert "rep?.repaired" in DASHBOARD_HTML
    assert "state.editorPendingBrollSwaps = new Map()" in DASHBOARD_HTML
    assert "if (epoch !== state.previewEpoch) return;" in DASHBOARD_HTML
    assert "exportMaster1080Btn" in DASHBOARD_HTML
    assert "exportMaster4kBtn" in DASHBOARD_HTML


def test_finding3_7_16_web_concurrent_report_protected_studio_and_ssrf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Findings #3, #7, #16, #17: locked report RMW, protected-studio 503, SSRF & range guards."""
    from hawedit import web
    from hawedit.studio_artifacts import UnsatisfiableRange, byte_range
    from hawedit.v8.blind_review import _CRITERIA
    from hawedit.v8.doctor import _normalize_models_url
    from hawedit.v8.team_review import ReviewStore, _ReviewHTTPServer

    # 1. byte_range on empty 0-byte file must raise UnsatisfiableRange (not return (0, -1)).
    with pytest.raises(UnsatisfiableRange):
        byte_range("bytes=-10", 0)

    # 2. Doctor URL validator rejects cleartext non-loopback SSRF & embedded creds.
    with pytest.raises(ValueError):
        _normalize_models_url("http://169.254.169.254/latest/meta-data")
    with pytest.raises(ValueError):
        _normalize_models_url("http://user:pass@127.0.0.1:1234/v1")
    assert _normalize_models_url("http://127.0.0.1:1234") == "http://127.0.0.1:1234/v1/models"

    # 3. Team review server sets daemon_threads=True and ReviewStore strips extra ballot keys.
    assert _ReviewHTTPServer.daemon_threads is True
    store = ReviewStore(tmp_path / "review_state")
    valid_scores = dict.fromkeys(_CRITERIA, 5)
    store.record(
        "clip-a",
        ("alice", True),
        {
            "scores": valid_scores,
            "notes": "great",
            "decision": "approve",
            "evil_blob": "x" * 500,
        },
    )
    with sqlite3.connect(store.db) as conn:
        raw_payload = conn.execute("SELECT payload FROM ballots WHERE bundle = 'clip-a'").fetchone()
    assert raw_payload is not None
    stored = json.loads(raw_payload[0])
    assert set(stored) == {"scores", "notes", "decision"}
    assert "evil_blob" not in stored

    # 4. Shared clip edit payload parser rejects control chars in hook and >80-char tokens.
    replies: list[tuple[int, dict[str, Any]]] = []
    dummy_handler = web.HawEditWebHandler.__new__(web.HawEditWebHandler)
    monkeypatch.setattr(dummy_handler, "_json_reply", lambda st, body: replies.append((st, body)))
    assert dummy_handler._parse_v8_clip_edit_payload({"hook_title_ckb": "سڵاو\x07کوردی"}) is None
    assert replies[-1][0] == 400 and "control" in replies[-1][1]["error"]
    assert (
        dummy_handler._parse_v8_clip_edit_payload(
            {"repairs": [{"word_index": 0, "original": "ا", "repaired": "ک" * 81}]}
        )
        is None
    )
    assert replies[-1][0] == 400

    # 5. Concurrent _update_v8_report_doc mutations on same job preserve both fields.
    monkeypatch.setattr(web.JOB_MANAGER, "_jobs_dir", tmp_path)
    job_id = "job-race-r6"
    job_dir = tmp_path / job_id
    job_dir.mkdir(parents=True)
    report_path = job_dir / "report.json"
    init_doc: dict[str, Any] = {
        "job_id": job_id,
        "clips": [{"clip_id": "c1", "hook_title_ckb": "سەرەتا", "nle_exports": []}],
    }
    report_path.write_text(json.dumps(init_doc, ensure_ascii=False), encoding="utf-8")
    barrier = threading.Barrier(2, timeout=5.0)
    errors: list[BaseException] = []

    def _run_mut(kind: str) -> None:
        try:
            barrier.wait()

            def _mut(doc: dict[str, Any]) -> None:
                c0 = doc["clips"][0]
                if kind == "hook":
                    c0["hook_title_ckb"] = "ناونیشانی نوێ"
                else:
                    c0["nle_exports"] = ["capcut"]

            dummy_handler._update_v8_report_doc(job_dir, job_id, dict(init_doc), mutate=_mut)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=_run_mut, args=("hook",))
    t2 = threading.Thread(target=_run_mut, args=("nle",))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert not errors
    merged = json.loads(report_path.read_text(encoding="utf-8"))
    assert merged["clips"][0]["hook_title_ckb"] == "ناونیشانی نوێ"
    assert merged["clips"][0]["nle_exports"] == ["capcut"]

    # 6. Protected studio flag active.
    monkeypatch.setenv("HAWEDIT_PROTECTED_STUDIO", "1")
    assert web.protected_studio_enabled() is True


def test_finding8_10_mcp_validation_dubbing_stdout_styles_and_bom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Findings #8 & #10: strict MCP args, dubbing stdout DEVNULL, custom styles, honest BOM."""
    from dataclasses import replace

    from hawedit.mcp_server import dispatch_mcp_message
    from hawedit.v8.__main__ import _default_hawedit_bom_manifest
    from hawedit.v8.dubbing import dub_reel
    from hawedit.v8.styles import (
        _CUSTOM_STYLE_PRESETS,
        CLIENT_STYLE_PRESETS,
        get_client_style_preset,
        register_custom_style_preset,
    )

    # 1. MCP rejects unknown keys, string "false" booleans, negative cover_at, and SSRF URLs.
    r_unk = dispatch_mcp_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "hawedit_doctor", "arguments": {"bogus_key": 123}},
        }
    )
    assert r_unk is not None and r_unk["result"]["isError"] is True
    assert "Unknown argument" in r_unk["result"]["structuredContent"]["error"]

    r_bool = dispatch_mcp_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "hawedit_doctor", "arguments": {"live_check": "false"}},
        }
    )
    assert r_bool is not None and r_bool["result"]["isError"] is True
    assert "boolean" in r_bool["result"]["structuredContent"]["error"]

    r_ssrf = dispatch_mcp_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "hawedit_doctor",
                "arguments": {"omni_url": "http://169.254.169.254/v1"},
            },
        }
    )
    assert r_ssrf is not None and r_ssrf["result"]["isError"] is True

    r_cov = dispatch_mcp_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "hawedit_remux_subs",
                "arguments": {"clip_target": "x.v8.mp4", "cover_at_seconds": -2.5},
            },
        }
    )
    assert r_cov is not None and r_cov["result"]["isError"] is True
    assert "cover_at_seconds" in r_cov["result"]["structuredContent"]["error"]

    # 2. Dubbing redirects child subprocess stdout to DEVNULL so MCP framing cannot corrupt.
    movie = tmp_path / "m.mp4"
    movie.write_bytes(b"mp4")
    srt = tmp_path / "m.en.srt"
    srt.write_text("1\n00:00:00,100 --> 00:00:01,000\nHello\n", encoding="utf-8")
    seen_stdout_args: list[Any] = []

    def _fake_dub_run(_cmd: list[str], **kwargs: Any) -> None:
        seen_stdout_args.append(kwargs.get("stdout"))
        raise RuntimeError("stop-after-worker")

    monkeypatch.setattr("hawedit.v8.dubbing.find_ffmpeg", lambda: tmp_path / "ffmpeg")
    monkeypatch.setattr("hawedit.v8.dubbing.probe_duration_ms", lambda *_: 5000)
    monkeypatch.setattr("hawedit.v8.dubbing.subprocess.run", _fake_dub_run)
    with pytest.raises(RuntimeError, match="stop-after-worker"):
        dub_reel(movie, srt, "en", worker=tmp_path / "py", weights=tmp_path / "w")
    assert seen_stdout_args == [subprocess.DEVNULL]

    # 3. Custom registered style preset overrides builtin of the same name.
    base = CLIENT_STYLE_PRESETS["viral_gold"]
    custom = replace(base, display_name="Custom Viral Gold Override")
    register_custom_style_preset(custom)
    try:
        assert get_client_style_preset("viral_gold").display_name == "Custom Viral Gold Override"
    finally:
        _CUSTOM_STYLE_PRESETS.pop("viral_gold", None)

    # 4. Default BOM manifest lists real hawedit version/digest + klpt (CC-BY-SA-4.0) + fonttools.
    bom = _default_hawedit_bom_manifest("studio-installation")
    by_name = {a.name: a for a in bom.assets}
    assert "klpt" in by_name
    assert by_name["klpt"].license_spdx == "CC-BY-SA-4.0"
    assert "fonttools" in by_name
    assert by_name["hawedit"].version != "1.1.0"


def test_finding4_master_export_preserves_variants_speakers_hook_and_failstops_broll(
    tmp_path: Path,
) -> None:
    """Finding #4: export_v8_clip_master preserves zip variants & speakers and syncs hook."""
    from hawedit.v8.compiler import SubtitleArtifact, V8CompileError
    from hawedit.v8.post_compile import export_v8_clip_master
    from hawedit.v8.schema import DirectorScript, WordRepair
    from hawedit.v8.tiktok_subs import ViralCaptionChunk, ViralCaptionWord

    src_mp4 = tmp_path / "src.mp4"
    src_mp4.write_bytes(b"source-mp4")
    clip_id = "c-master"
    mp4_path = tmp_path / f"{clip_id}.v8.mp4"
    mp4_path.write_bytes(b"old-mp4")
    srt_path = tmp_path / f"{clip_id}.v8.srt"
    srt_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nسڵاو\n", encoding="utf-8")
    cover_path = tmp_path / f"{clip_id}.v8.cover.png"
    cover_path.write_bytes(b"\x89PNG\r\n\x1a\nold")
    social_zip = tmp_path / f"{clip_id}.v8.social.zip"
    with zipfile.ZipFile(social_zip, "w") as zf:
        zf.writestr("reel.mp4", b"old-mp4")
        zf.writestr("captions.ckb.srt", "1\n00:00:00,000 --> 00:00:01,000\nسڵاو\n")
        zf.writestr("cover.png", b"\x89PNG\r\n\x1a\nold")
        zf.writestr("post.txt", "Custom Sorani Post Caption\n#کوردی\n")
        zf.writestr("captions.en.draft.srt", "1\n00:00:00,000 --> 00:00:01,000\nHello\n")

    script = DirectorScript(
        clip_id=clip_id,
        hook_title_ckb="ئەمرۆ باسی کوردی دەکەین",
        word_repairs=(),
        camera_moves=(),
        caption_beats=(),
        visual_interrupts=(),
    )
    (tmp_path / f"{clip_id}.director.json").write_text(script.to_json(indent=2), encoding="utf-8")
    (tmp_path / f"{clip_id}.words.json").write_text(
        json.dumps(
            {
                "clip_id": clip_id,
                "source_mp4": str(src_mp4),
                "clip_in_ms": 0,
                "clip_out_ms": 2000,
                "duration_ms": 2000,
                "fps": 25.0,
                "source_width": 1920,
                "source_height": 1080,
                "sub_engine": "skia",
                "words": [
                    {
                        "idx": 0,
                        "w": "ئەمرۆ",
                        "start_ms": 100,
                        "end_ms": 600,
                        "conf": 0.9,
                        "speaker": "SPK_0",
                    },
                    {
                        "idx": 1,
                        "w": "کوردی",
                        "start_ms": 700,
                        "end_ms": 1400,
                        "conf": 0.95,
                        "speaker": "SPK_1",
                    },
                ],
                "b_roll": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    class _StubSub:
        def render_subtitles(self, **kw: Any) -> SubtitleArtifact:
            words = kw["words"]
            ch = ViralCaptionChunk(
                words=tuple(
                    ViralCaptionWord(index=i, text=w.w, start_ms=w.start_ms, end_ms=w.end_ms)
                    for i, w in enumerate(words)
                ),
                start_ms=words[0].start_ms,
                end_ms=words[-1].end_ms,
            )
            return SubtitleArtifact(
                engine="skia",
                ass_path=tmp_path / f"{clip_id}.v8.ass",
                overlay_path=None,
                chunk_count=1,
                chunks=(ch,),
            )

    class _StubRnd:
        def render_clip_media(self, **kw: Any) -> Path:
            out = Path(kw["output_mp4"])
            out.write_bytes(b"new-4k-mp4")
            return out

    export_v8_clip_master(
        mp4_path,
        width=2160,
        height=3840,
        repairs=(WordRepair(word_index=0, original="ئەمرۆ", repaired="ئەمڕۆ", reason="fix"),),
        enable_grill=False,
        clip_renderer=_StubRnd(),
        subtitle_renderer=_StubSub(),
    )

    # 1. Existing social.zip post.txt & English draft SRT preserved!
    with zipfile.ZipFile(social_zip, "r") as zf:
        names = set(zf.namelist())
        assert "captions.en.draft.srt" in names
        assert "Custom Sorani Post Caption" in zf.read("post.txt").decode("utf-8")
        assert zf.read("reel.mp4") == b"new-4k-mp4"

    # 2. Speaker tags preserved and hook title + script.word_repairs synced!
    updated_words = json.loads((tmp_path / f"{clip_id}.words.json").read_text(encoding="utf-8"))
    assert updated_words["words"][0]["speaker"] == "SPK_0"
    assert updated_words["words"][1]["speaker"] == "SPK_1"
    assert updated_words["words"][0]["w"] == "ئەمڕۆ"
    assert "ئەمڕۆ" in updated_words["hook_title_ckb"]
    updated_script = DirectorScript.from_json(
        (tmp_path / f"{clip_id}.director.json").read_text(encoding="utf-8")
    )
    assert len(updated_script.word_repairs) == 1
    assert updated_script.word_repairs[0].repaired == "ئەمڕۆ"

    # 3. Missing B-roll asset path fails loudly instead of silently dropping slot.
    updated_words["b_roll"] = [
        {"path": str(tmp_path / "deleted_broll.mp4"), "start_ms": 200, "duration_ms": 1000}
    ]
    (tmp_path / f"{clip_id}.words.json").write_text(
        json.dumps(updated_words, ensure_ascii=False), encoding="utf-8"
    )
    with pytest.raises(V8CompileError, match="Missing B-roll asset"):
        export_v8_clip_master(
            mp4_path,
            width=1080,
            height=1920,
            enable_grill=False,
            clip_renderer=_StubRnd(),
            subtitle_renderer=_StubSub(),
        )


def test_finding5_hook_caption_collision_escapes_without_protected_boxes() -> None:
    """Finding #5: colliding 1310px hook escapes 0-3s Kurdish captions without OCR boxes."""
    from hawedit.v8.hyperframes_subs import _build_overlay_payload
    from hawedit.v8.styles import get_client_style_preset
    from hawedit.v8.tiktok_subs import (
        ViralCaptionChunk,
        ViralCaptionWord,
        build_viral_tiktok_ass,
    )

    chunks = (
        ViralCaptionChunk(
            words=(ViralCaptionWord(0, "کوردی", 100, 900),),
            start_ms=100,
            end_ms=900,
        ),
        ViralCaptionChunk(
            words=(ViralCaptionWord(1, "دواتر", 4_500, 5_200),),
            start_ms=4_500,
            end_ms=5_200,
        ),
    )
    # Split-screen starts at 1800 ms -> hook_y_top_px=1310 overlaps solo captions at 0..900 ms.
    ass = build_viral_tiktok_ass(
        chunks,
        clip_duration_ms=6_000,
        hook_title_ckb="بۆچی ئەمە گرنگە",
        hook_y_top_px=1310.0,
        split_screen_windows_ms=((1_800, 3_600),),
        protected_boxes_ms=(),
    )
    dialogues = [ln for ln in ass.splitlines() if ln.startswith("Dialogue: 0,")]
    assert len(dialogues) == 2
    assert r"\an5\pos(540," in dialogues[0]
    assert r"\an5\pos(540," not in dialogues[1]

    # HyperFrames handles s == 0 split-screen and emits platform-safe split_y_top_px on Reels.
    payload = _build_overlay_payload(
        chunks,
        duration_ms=6_000,
        hook_title_ckb="بۆچی ئەمە گرنگە",
        visual_interrupts=(),
        style=get_client_style_preset("viral_gold"),
        speaker_bio=None,
        end_card=None,
        fps=25.0,
        width=1080,
        height=1920,
        y_center_px=1380,
        hook_y_top_px=140.0,
        split_screen_windows_ms=((0, 2_500),),
        face_boxes_ms=((0, 2_500, 180, 720),),
        protected_boxes_ms=(),
        cold_open_end_ms=None,
        platform_profile="reels",
    )
    assert payload["hook"] is not None
    assert payload["hook"]["split_y_top_px"] >= 180


def test_finding9_11_broll_cache_poisoning_and_delivery_srt_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Findings #9 & #11: rejected Mirage AI B-roll never poisons cache; SRT uses chunks."""
    from hawedit.v8.broll import resolve_visual_cues_to_broll
    from hawedit.v8.compiler import SubtitleArtifact, V8CompileResult
    from hawedit.v8.delivery_pack import _sentences_for_v8_srt
    from hawedit.v8.schema import DirectorScript
    from hawedit.v8.story_editor import VisualCue
    from hawedit.v8.tiktok_subs import ViralCaptionChunk, ViralCaptionWord

    # 1. Mirage-rejected bespoke AI image must NOT remain in permanent cache_dir.
    ok_png, png_buf = cv2.imencode(".png", np.full((64, 64, 3), 120, dtype=np.uint8))
    assert ok_png
    b64_png = base64.b64encode(png_buf.tobytes()).decode("ascii")

    def _fake_img_tx(_url: str, _body: bytes | None, _hdrs: Mapping[str, str]) -> tuple[int, bytes]:
        return (
            200,
            json.dumps(
                {"candidates": [{"content": {"parts": [{"inlineData": {"data": b64_png}}]}}]}
            ).encode("utf-8"),
        )

    class _RejectVerdict:
        passed = False
        reason = "contains gibberish text"
        detected_tags = ("text",)

    monkeypatch.setattr(
        "hawedit.v8.cactus_mirage.audit_broll_frame_with_mirage",
        lambda *_a, **_k: _RejectVerdict(),
    )
    cache_dir = tmp_path / "broll_cache"
    cue = VisualCue(
        anchor_word_idx=0, duration_ms=3_000, layout="broll_fullscreen", query_en="neural network"
    )
    items, _ = resolve_visual_cues_to_broll(
        (cue,),
        {0: 5_000},
        duration_ms=20_000,
        cache_dir=cache_dir,
        enable_web_stock=False,
        enable_ai_images=True,
        verify_with_gemini=False,
        verify_with_mirage=True,
        api_key="test-key",
        transport=_fake_img_tx,
    )
    assert items == ()
    assert list(cache_dir.glob("nb_*.png")) == []

    # 2. _sentences_for_v8_srt preserves rendered subtitle chunks (including split breaks).
    w0 = Word("سڵاو", 100, 400, 0.99)
    w1 = Word("هاوڕێ", 450, 800, 0.99)
    rendered_chunks = (
        ViralCaptionChunk(words=(ViralCaptionWord(0, "سڵاو", 100, 400),), start_ms=100, end_ms=400),
        ViralCaptionChunk(
            words=(ViralCaptionWord(1, "هاوڕێ", 450, 800),), start_ms=450, end_ms=800
        ),
    )
    res = V8CompileResult(
        clip_id="c-srt",
        output_mp4=tmp_path / "c.mp4",
        script_path=tmp_path / "c.director.json",
        script=DirectorScript(
            clip_id="c-srt",
            hook_title_ckb="سڵاو",
            word_repairs=(),
            camera_moves=(),
            caption_beats=(),
            visual_interrupts=(),
        ),
        subtitles=SubtitleArtifact(
            engine="skia",
            ass_path=tmp_path / "c.ass",
            overlay_path=None,
            chunk_count=2,
            chunks=rendered_chunks,
        ),
        repaired_words=(w0, w1),
        locked_crops=(),
        camera_filter="",
        camera_jump_cuts_ms=(),
        critique=None,
        critique_revisions=0,
        sub_engine="skia",
        director_backend="offline",
    )
    srt_sents = _sentences_for_v8_srt(res, None, 2000)
    assert len(srt_sents) == 2
    assert [s.words[0].w for s in srt_sents] == ["سڵاو", "هاوڕێ"]


def test_finding6_12_13_14_failstop_kurdish_clustering_otio_and_fast_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Findings #6/#12/#13/#14: fail-stop editor/cut-picker, Kurdish ه\u200c stems, OTIO, geq."""
    from hawedit.content_type import ContentType
    from hawedit.edit_plan import (
        EditorialBrief,
        EffectiveConfiguration,
        SourceTimeMapping,
        VisualEditPlan,
    )
    from hawedit.render import BRollItem, build_broll_overlay_clause
    from hawedit.v8.collections import _ckb_stem, build_thematic_collections
    from hawedit.v8.episode import _score_span_heuristics, discover_viral_arcs_offline
    from hawedit.v8.nle_export import NLEExportError, _load_clip_nle_model
    from hawedit.v8.story_editor import (
        MultiCutStoryRecipe,
        StoryEditorError,
        WordSpan,
        compile_story_to_assembly_spans,
        plan_local_block_multicut_stories,
        snap_story_bookends_with_llm,
    )
    from hawedit.v8.style_cloner import StyleClonerError, clone_style_from_video

    # 1. snap_story_bookends_with_llm fails loudly on LLM error (never swallows StoryEditorError).
    words = tuple(Word(f"وشە{i}", i * 400, i * 400 + 350, 0.99) for i in range(40))
    rec = MultiCutStoryRecipe(
        story_id="s1",
        hook_title_ckb="تێست",
        keep_spans=(WordSpan(0, 39, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="تێست",
        viral_score=80.0,
    )
    monkeypatch.setattr(
        "hawedit.v8.story_editor._call_structured_llm",
        lambda **_k: (_ for _ in ()).throw(StoryEditorError("HTTP 400 invalid schema")),
    )
    with pytest.raises(StoryEditorError, match="HTTP 400"):
        snap_story_bookends_with_llm(words, rec, backend="gemini", max_duration_ms=45_000)

    # 2. Multi-window local planner fails loudly if window 2 fails (never silently drops chapters).
    # Create >=90 blocks (each 9 words followed by 600ms pause) so windows_to_scan has >=2 windows.
    long_words: list[Word] = []
    t_cursor = 0
    for b_i in range(95):
        for w_i in range(9):
            long_words.append(Word(f"وشە{b_i}_{w_i}", t_cursor, t_cursor + 300, 0.95))
            t_cursor += 350
        t_cursor += 600
    calls = {"n": 0}

    def _fail_second_win(**_kw: Any) -> tuple[dict[str, Any], str]:
        calls["n"] += 1
        if calls["n"] == 1:
            return (
                {
                    "stories": [
                        {
                            "story_id": "ok-1",
                            "hook_title_ckb": "چیرۆکی یەکەم",
                            "keep_block_ids": [0, 1, 2, 3, 4],
                            "cold_open_block_id": -1,
                            "stat_cues": [],
                            "rationale_ckb": "تەواو",
                            "viral_score": 0.9,
                        }
                    ]
                },
                "local-omni",
            )
        raise StoryEditorError("window 2 HTTP 500")

    monkeypatch.setattr("hawedit.v8.story_editor._call_structured_llm", _fail_second_win)
    with pytest.raises(StoryEditorError, match="window 2 HTTP 500"):
        plan_local_block_multicut_stories(long_words, max_stories=2, model_id="local-test")

    # 3. compile_story_to_assembly_spans refuses cut_picker_mode='guarded' without audio_wav.
    with pytest.raises(StoryEditorError, match="requires audio_wav"):
        compile_story_to_assembly_spans(words, rec, audio_wav=None, cut_picker_mode="guarded")

    # 4. NLE export validates missing start_ms with NLEExportError.
    nle_dir = tmp_path / "nle"
    nle_dir.mkdir()
    (nle_dir / "c1.v8.mp4").write_bytes(b"mp4")
    (nle_dir / "c1.words.json").write_text(
        json.dumps({"words": [{"w": "سڵاو", "end_ms": 500}]}), encoding="utf-8"
    )
    with pytest.raises(NLEExportError, match="Malformed word timing"):
        _load_clip_nle_model(nle_dir / "c1.v8.mp4")

    # 5. Style cloner rejects unimplemented VLM backend BEFORE touching missing video file.
    with pytest.raises(StyleClonerError, match="offline-cv"):
        clone_style_from_video(
            tmp_path / "nonexistent.mp4",
            name="x",
            out_zip=tmp_path / "x.zip",
            backend="gemini",
        )

    # 6. Kurdish collections normalize ه\u200c -> ە and disambiguate colliding clip stems.
    assert _ckb_stem("فێربوونه\u200cکان") == _ckb_stem("فێربوونەکان")
    assert _ckb_stem("کوردستانى") == _ckb_stem("کوردستانی")
    ep1 = tmp_path / "ep1"
    ep2 = tmp_path / "ep2"
    for ep_d, word_txt in ((ep1, "فێربوونه\u200cکان"), (ep2, "فێربوونەکان")):
        ep_d.mkdir()
        (ep_d / "clip-01.v8.mp4").write_bytes(b"mp4")
        (ep_d / "clip-01.words.json").write_text(
            json.dumps(
                {
                    "duration_ms": 10_000,
                    "words": [
                        {"w": word_txt, "start_ms": 0, "end_ms": 500},
                        {"w": "تەکنەلۆژیا", "start_ms": 600, "end_ms": 1200},
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    manifest = build_thematic_collections([ep1, ep2], min_cluster_size=2, similarity_threshold=0.2)
    assert manifest.total_clips == 2
    assert len(manifest.collections) == 1
    assert len({c.clip_id for c in manifest.collections[0].clips}) == 2

    # 7. VisualEditPlan.derive_otio attaches output-timeline markers to Video Track.1 as well.
    mapping = SourceTimeMapping(
        clip_in_ms=1000, clip_out_ms=9000, retained_intervals_ms=((1000, 4000), (6000, 9000))
    )
    plan = VisualEditPlan(
        version=1,
        clip_id="otio-r6",
        media_id="ep01",
        media_sha256="a" * 64,
        brief=EditorialBrief(
            viewer_takeaway="کوردی",
            content_type=ContentType.PODCAST,
            target_duration_ms=(5000, 10000),
        ),
        time_mapping=mapping,
        config=EffectiveConfiguration.resolve(),
        punch_in_ms=(7500,),
        speaker_turns=((1000, 4000, "S0"), (6000, 9000, "S1")),
    )
    otio = plan.derive_otio("/media/src.mp4")
    v_track = otio["tracks"]["children"][0]
    assert "markers" in v_track and len(v_track["markers"]) >= 3

    # 8. Static top_pip B-roll runs rounded-corner geq BEFORE loop=loop=-1:size=2.
    img_p = tmp_path / "still.png"
    img_p.write_bytes(b"\x89PNG\r\n\x1a\n")
    clause, _ = build_broll_overlay_clause(
        1,
        BRollItem(path=img_p, start_ms=4000, duration_ms=3000, position="top_pip", ken_burns=False),
        0,
        "[v0]",
        fps=25.0,
        target_width=1080,
        target_height=1920,
    )
    assert clause.index("geq=") < clause.index("loop=loop=-1:size=2")

    # 9. Precomputed O(1) discover_viral_arcs_offline matches _score_span_heuristics parity.
    wav_p = tmp_path / "ep.wav"
    sr = 16_000
    with wave.open(str(wav_p), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        pcm = (np.sin(np.linspace(0, 120 * np.pi, sr * 40)) * 8000).astype(np.int16)
        wf.writeframes(pcm.tobytes())
    sents = tuple(
        Sentence(
            words=(
                Word("بۆچی" if k == 0 else "سەتا", k * 4000, k * 4000 + 800, 0.99),
                Word("٨٠٪", k * 4000 + 900, k * 4000 + 1800, 0.99),
                Word("کوردستانە.", k * 4000 + 1900, k * 4000 + 3600, 0.99),
            ),
            complete=True,
        )
        for k in range(10)
    )
    arcs = discover_viral_arcs_offline(
        sents, wav_p, max_clips=1, min_duration_ms=20_000, max_duration_ms=36_000
    )
    assert len(arcs) == 1
    from hawedit.audio_signals import analyze_sentence_audio

    metrics = analyze_sentence_audio(wav_p, sents)
    idxs, fast_score, _ = arcs[0]
    ref_score, _ = _score_span_heuristics(
        sents, metrics, idxs[0], idxs[-1], min_duration_ms=20_000, max_duration_ms=36_000
    )
    assert fast_score <= ref_score + 1e-4


def test_round7_bounded_windows_env_caps_128_and_strips_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round-7 #1: _bounded_windows_environment satisfies native_process under >128 shell vars."""
    import os

    from hawedit import bounded_audit_io, native_process

    bloated = {f"MSYS_EXTRA_{i}": f"val_{i}" for i in range(180)}
    bloated.update(
        {
            "SystemRoot": r"C:\Windows",
            "PATH": r"C:\Windows\System32",
            "TEMP": r"C:\Temp",
            "GEMINI_API_KEY": "super-secret-key",
            "BASH_FUNC_bad%%": "() {\n echo multiline\n}",
        }
    )
    monkeypatch.setattr(os, "environ", bloated)
    env = bounded_audit_io._bounded_windows_environment()
    assert 1 <= len(env) <= 128
    assert env.get("SystemRoot") == r"C:\Windows"
    assert "GEMINI_API_KEY" not in env
    assert "BASH_FUNC_bad%%" not in env
    block = native_process._environment(env)
    assert "SystemRoot=C:\\Windows" in block


def test_round7_reframe_read_frame_at_ms_exact_sequential_index() -> None:
    """Round-7 #2: _read_frame_at_ms advances delta+1 grabs so sequential reads never lag by 1."""
    from types import SimpleNamespace

    from hawedit.reframe import _read_frame_at_ms

    class _FakeCap:
        def __init__(self) -> None:
            self.pos = 0  # next frame index to read/grab (matches OpenCV CAP_PROP_POS_FRAMES)
            self.grabbed = -1
            self.seeks = 0

        def set(self, prop: int, val: float) -> bool:
            if prop == 0:  # POS_MSEC
                self.pos = int(round(val * 25.0 / 1000.0))
                self.seeks += 1
            return True

        def get(self, prop: int) -> float:
            return float(self.pos) if prop == 1 else 0.0

        def read(self) -> tuple[bool, int]:
            self.grabbed = self.pos
            self.pos += 1
            return True, self.grabbed

        def grab(self) -> bool:
            self.grabbed = self.pos
            self.pos += 1
            return True

        def retrieve(self) -> tuple[bool, int]:
            return True, self.grabbed

    fake_cv2 = SimpleNamespace(CAP_PROP_POS_MSEC=0, CAP_PROP_POS_FRAMES=1)
    cap = _FakeCap()
    cur = -1
    for target_idx in (0, 1, 2, 5, 10, 11):
        ok, frame_idx, cur = _read_frame_at_ms(fake_cv2, cap, target_idx * 40.0, 25.0, cur)
        assert ok is True
        assert frame_idx == target_idx
        assert cur == target_idx + 1
    assert cap.seeks == 1  # only the initial frame seeked; all subsequent hops used grab()


def test_round7_subprocess_mirage_runner_concurrency_stderr_restart_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round-7 #3: _SubprocessMirageRunner serializes calls, drains stderr, restarts, times out."""
    import sys
    from concurrent.futures import ThreadPoolExecutor

    from hawedit.v8 import cactus_mirage

    stub_worker = """
import json, sys, time
print(json.dumps({"ready": True}), flush=True)
for raw in sys.stdin:
    req = json.loads(raw)
    op = req.get("op")
    if op == "spam_stderr":
        sys.stderr.write("W" * 131072 + "\\n")
        sys.stderr.flush()
        print(json.dumps({"id": req["id"], "ok": True}), flush=True)
    elif op == "crash":
        sys.stderr.write("intentional-crash\\n")
        sys.stderr.flush()
        sys.exit(2)
    elif op == "hang":
        time.sleep(5.0)
    else:
        time.sleep(0.01)
        print(json.dumps({"id": req["id"], "ok": True}), flush=True)
"""
    monkeypatch.setattr(cactus_mirage, "_MIRAGE_WORKER_CODE", stub_worker)
    weights = tmp_path / "mirage.cact"
    weights.write_bytes(b"weights")
    runner = cactus_mirage._SubprocessMirageRunner(
        Path(sys.executable), weights, None, call_timeout_s=0.6
    )
    try:
        # 1. 128 KiB stderr burst must never deadlock the worker.
        resp_spam = runner._call({"op": "spam_stderr", "id": 99})
        assert resp_spam == {"id": 99, "ok": True}

        # 2. 8 concurrent threads must each receive their exact matching response ID.
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(runner._call, {"op": "echo", "id": idx}) for idx in range(8)]
            results = [f.result() for f in futs]
        assert [r["id"] for r in results] == list(range(8))

        # 3. Worker crash raises CactusMirageError cleanly, then auto-restarts on next call.
        with pytest.raises(cactus_mirage.CactusMirageError, match="intentional-crash"):
            runner._call({"op": "crash", "id": 100})
        assert runner._call({"op": "echo", "id": 101}) == {"id": 101, "ok": True}

        # 4. Hung worker triggers timeout cleanly and terminates child.
        with pytest.raises(cactus_mirage.CactusMirageError, match="timed out"):
            runner._call({"op": "hang", "id": 102})
    finally:
        runner.close()


def test_round7_web_clip_lock_isolation_eviction_guard_and_ui_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round-7 #4/#6: clip mutations do not block on _exec_lock, lock eviction safe, UI resets."""
    from hawedit import web
    from hawedit.studio_ui import DASHBOARD_HTML

    # 1. Studio UI resets both master-export buttons inside loadClipEditor.
    loader_pos = DASHBOARD_HTML.index("async function loadClipEditor(")
    loader_slice = DASHBOARD_HTML[loader_pos : loader_pos + 1800]
    assert "$('exportMaster1080Btn').disabled = false;" in loader_slice
    assert "$('exportMaster4kBtn').disabled = false;" in loader_slice

    # 2. _remove_job_locked defers popping active _save_locks/_persisted_seq until persist finishes.
    mgr = web.JobManager(jobs_dir=tmp_path / "jobs", create_dir=True)
    jid = "job-evict-r7"
    lock_a = mgr._job_save_lock(jid)
    with mgr._save_locks_guard:
        mgr._persisting_counts[jid] = 1
        mgr._persisted_seq[jid] = 7
    with mgr._lock:
        mgr._remove_job_locked(jid)
    assert mgr._save_locks.get(jid) is lock_a
    assert mgr._persisted_seq.get(jid) == 7
    assert jid in mgr._retired_save_jobs
    # A stale seq=3 snapshot must be skipped while seq=7 is still recorded.
    mgr._persist_job_snapshot(jid, '{"stale": true}', seq=3)
    assert not (tmp_path / "jobs" / jid / "job.json").exists()
    # Release the simulated in-flight count so the final persist triggers retired cleanup.
    with mgr._save_locks_guard:
        mgr._persisting_counts[jid] = 0
    mgr._persist_job_snapshot(jid, '{"fresh": true}', seq=8)
    assert (tmp_path / "jobs" / jid / "job.json").is_file()
    # Once remaining count hits 0 for a retired job, lock/seq are cleaned up.
    assert jid not in mgr._save_locks
    assert jid not in mgr._persisted_seq

    # 3. _handle_v8_clip_cover runs even while JOB_MANAGER._exec_lock is held and rejects zip-slip.
    job_id = "job-cover-r7"
    clip_id = "clip-01"
    job_dir = tmp_path / "jobs" / job_id
    job_dir.mkdir(parents=True)
    mp4 = job_dir / f"{clip_id}.v8.mp4"
    mp4.write_bytes(b"mp4-bytes")
    social_zip = job_dir / f"{clip_id}.v8.social.zip"
    with zipfile.ZipFile(social_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("../escape.txt", b"bad")
    report_doc = {
        "job_id": job_id,
        "v8_episode": {"clips": {clip_id: {"mp4": mp4.name}}},
    }
    (job_dir / "report.json").write_text(json.dumps(report_doc), encoding="utf-8")

    monkeypatch.setattr(web, "JOB_MANAGER", mgr)
    monkeypatch.setattr(
        "hawedit.v8.delivery_pack.extract_v8_cover_png",
        lambda _m, out, **_kw: Path(out).write_bytes(b"\x89PNG\r\n\x1a\n1234") or Path(out),
    )

    replies: list[tuple[int, dict[str, Any]]] = []
    handler = web.HawEditWebHandler.__new__(web.HawEditWebHandler)
    monkeypatch.setattr(handler, "_read_json", lambda: {"at_seconds": 0.5})
    monkeypatch.setattr(handler, "_json_reply", lambda st, body: replies.append((st, body)))

    # Hold _exec_lock on main thread and invoke _handle_v8_clip_cover on a worker thread:
    # if _handle_v8_clip_cover still touched _exec_lock, this join would deadlock/timeout!
    with mgr._exec_lock:
        t = threading.Thread(target=handler._handle_v8_clip_cover, args=(job_id, clip_id))
        t.start()
        t.join(timeout=3.0)
        assert not t.is_alive(), "_handle_v8_clip_cover deadlocked waiting on _exec_lock"
    assert replies and replies[-1][0] == 422
    assert "unsafe member path" in replies[-1][1]["error"]


def test_round7_style_cloner_nle_dubbing_and_mcp_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round-7 #4/#5/#9: stylepack read cap, FCPXML clamping/XML-safe, dubbing script, MCP args."""
    import tempfile
    import xml.etree.ElementTree as ET

    from hawedit.mcp_server import dispatch_mcp_message
    from hawedit.v8 import dubbing, style_cloner
    from hawedit.v8.nle_export import (
        NLEExportError,
        _build_fcpxml,
        _ClipNLEModel,
        _SubtitleCue,
        export_nle_project,
    )

    # 1. Style pack zip enforces actual decompressed byte limit even when header is spoofed.
    pack = tmp_path / "bomb.stylepack.zip"
    with zipfile.ZipFile(pack, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("preset.json", json.dumps({"pad": "A" * 512}))
    monkeypatch.setattr(style_cloner, "_MAX_STYLEPACK_MEMBER_BYTES", 128)
    with pytest.raises(style_cloner.StyleClonerError, match="exceeds 128 bytes"):
        style_cloner.load_style_pack_zip(pack)

    # 2. FCPXML strips XML 1.0 control chars, uses exact 23.976 timebase, clamps boundary markers.
    dummy_mp4 = tmp_path / "clip.v8.mp4"
    dummy_mp4.write_bytes(b"mp4")
    model = _ClipNLEModel(
        clip_id="c\x071",
        media_path=dummy_mp4,
        duration_ms=4_000,
        fps=23.976,
        width=1080,
        height=1920,
        hook_title_ckb="سڵاو\x00کوردی",
        segments_ms=((0, 2_000), (2_000, 4_000)),
        cues=(_SubtitleCue(1, 4_000, 4_500, "تێست\x08"),),
    )
    fcpxml = _build_fcpxml(model)
    root = ET.fromstring(fcpxml)
    fmt = root.find(".//resources/format")
    assert fmt is not None and fmt.attrib["frameDuration"] == "1001/24000s"
    clips = root.findall(".//spine/asset-clip")
    last_clip = clips[-1]
    clip_start = int(last_clip.attrib["start"].rstrip("s").split("/")[0])
    clip_dur = int(last_clip.attrib["duration"].rstrip("s").split("/")[0])
    mk = last_clip.find("marker")
    assert mk is not None and mk.attrib["value"] == "تێست"
    mk_start = int(mk.attrib["start"].rstrip("s").split("/")[0])
    mk_dur = int(mk.attrib["duration"].rstrip("s").split("/")[0])
    assert clip_start <= mk_start < clip_start + clip_dur
    assert mk_start + mk_dur <= clip_start + clip_dur

    # 3. CapCut draft writer refuses reparse-point root.
    (tmp_path / "clip.words.json").write_text(
        json.dumps(
            {
                "clip_id": "clip",
                "duration_ms": 2000,
                "fps": 25.0,
                "width": 1080,
                "height": 1920,
                "words": [{"w": "سڵاو", "start_ms": 100, "end_ms": 500, "conf": 0.99}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    bad_root = tmp_path / "capcut_root"
    bad_root.mkdir()
    monkeypatch.setattr("hawedit.v8.nle_export.is_reparse_point", lambda _st: True)
    with pytest.raises(NLEExportError, match="symlink/reparse"):
        export_nle_project(
            dummy_mp4, fmt="capcut", write_capcut_draft=True, capcut_drafts_root=bad_root
        )

    # 4. Dubbing lock lives in user-private dir (not shared /tmp) & uses -filter_complex_script.
    lock_p = dubbing._user_private_gpu_lock_path()
    assert not lock_p.resolve().is_relative_to(Path(tempfile.gettempdir()).resolve())

    dub_movie = tmp_path / "dub.mp4"
    dub_movie.write_bytes(b"mp4")
    dub_srt = tmp_path / "dub.en.srt"
    dub_srt.write_text("1\n00:00:00,100 --> 00:00:01,100\nHello world\n", encoding="utf-8")
    seen_cmds: list[list[str]] = []

    def _fake_dub_exec(cmd: list[str], **_kw: Any) -> Any:
        seen_cmds.append(list(cmd))
        if len(seen_cmds) == 1:
            req_p = Path(cmd[-1])
            cue_wav = req_p.parent / "cue-0.wav"
            with wave.open(str(cue_wav), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(b"\x00\x00" * 8000)
            return None
        Path(cmd[-1]).write_bytes(b"dubbed-mp4")
        return None

    monkeypatch.setattr(dubbing, "find_ffmpeg", lambda: tmp_path / "ffmpeg")
    monkeypatch.setattr(dubbing, "probe_duration_ms", lambda *_: 2000)
    monkeypatch.setattr("hawedit.v8.dubbing.subprocess.run", _fake_dub_exec)
    out_dub = dubbing.dub_reel(dub_movie, dub_srt, "en", worker=tmp_path / "py", weights=tmp_path)
    assert out_dub.is_file() and out_dub.read_bytes() == b"dubbed-mp4"
    assert len(seen_cmds) == 2
    assert "-filter_complex_script" in seen_cmds[1]
    assert "-filter_complex" not in seen_cmds[1]

    # 5. MCP rejects empty/non-string optional path & style args instead of coercing to CWD/default.
    for tool_name, bad_args in (
        ("hawedit_export_nle", {"clip_target": "x.v8.mp4", "format": "premiere", "out_dir": ""}),
        ("hawedit_export_nle", {"clip_target": "x.v8.mp4", "format": "premiere", "out_dir": 123}),
        ("hawedit_build_collections", {"clip_dirs": [""]}),
        ("hawedit_build_collections", {"clip_dirs": ["d"], "out_path": ""}),
        (
            "hawedit_compile_episode",
            {"source_mp4": "a.mp4", "out_dir": "out", "transcript_path": ""},
        ),
        (
            "hawedit_compile_episode",
            {"source_mp4": "a.mp4", "out_dir": "out", "style_preset": 42},
        ),
        (
            "hawedit_compile_episode",
            {"source_mp4": "a.mp4", "out_dir": "out", "style_pack": ""},
        ),
    ):
        resp = dispatch_mcp_message(
            {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": bad_args},
            }
        )
        assert resp is not None and resp["result"]["isError"] is True, (tool_name, bad_args)
