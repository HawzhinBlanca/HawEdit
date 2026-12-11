"""Focused regression tests for Commit 2 (OCR3 Batch 2 & Batch 3A — all 17 items)."""

from __future__ import annotations

import json
import re
import types
import wave
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from hawedit.assembly import AssemblySpan, _select_cold_open_span
from hawedit.editorial.compile import plan_from_v8_artifacts
from hawedit.editorial.verify import verify_editorial_plan
from hawedit.render import BRollItem
from hawedit.sentences import Sentence
from hawedit.transcripts import Word
from hawedit.v8 import compiler as compiler_mod
from hawedit.v8 import post_compile as post_compile_mod
from hawedit.v8._llm_http import MODEL_PARAM_CACHE
from hawedit.v8.broll import extract_english_stat_interrupts
from hawedit.v8.compiler import (
    DefaultV8SubtitleRenderer,
    LockedCropWindow,
    SubtitleArtifact,
    V8CompileConfig,
    V8CompileError,
    _align_virtual_cuts_off_double_cut_zone,
    _snap_virtual_camera_crops_to_perceptual_anchors,
    _split_caption_beats_at_breaks,
    _split_overlong_three_word_beats,
    compile_v8_clip,
    measure_audio_seam_clicks_db,
)
from hawedit.v8.director import LocalOmniDirector
from hawedit.v8.editorial_polish import EditorialPolishResult, is_hallucinated_fused_echo_repair
from hawedit.v8.episode import _ends_with_dangling
from hawedit.v8.hyperframes_subs import build_hyperframes_overlay_html
from hawedit.v8.post_compile import remux_v8_clip_subtitles
from hawedit.v8.schema import (
    CameraMove,
    CaptionBeat,
    CritiqueVerdict,
    DirectorScript,
    VisualInterrupt,
    WordRepair,
    compile_restrained_camera_filter,
)
from hawedit.v8.story_editor import VisualCue
from hawedit.v8.tiktok_subs import (
    ViralCaptionChunk,
    ViralCaptionWord,
    build_viral_tiktok_ass,
    overlay_band_metadata_path,
    pace_viral_captions,
)
from hawedit.visual_saliency import (
    VisualSaliencyTimeline,
    solve_overlay_card_placements,
)


def _make_wav(path: Path, duration_s: float = 0.5) -> Path:
    n_frames = max(1, int(round(16_000 * duration_s)))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16_000)
        wf.writeframes(b"\x00\x00" * n_frames)
    return path


def _extract_hf_data(html_doc: str) -> dict[str, Any]:
    m = re.search(r"const DATA = (\{.*?\});\s*\n", html_doc, re.S)
    assert m is not None
    data = json.loads(m.group(1))
    assert isinstance(data, dict)
    return data


# ---------------------------------------------------------------------------
# Items 1-4: hyperframes_subs.py (bio clamp, physical align, doc_rtl+is_rtl, corner CSS)
# ---------------------------------------------------------------------------


def test_batch2_hyperframes_bio_clamp_physical_align_per_chunk_rtl_and_compact_css() -> None:
    """Covers OCR3 Batch 2 items 1, 2, 3, and 4 in hyperframes_subs.py."""
    en_chunk = ViralCaptionChunk(
        words=(
            ViralCaptionWord(0, "Hello", 500, 1_000, False),
            ViralCaptionWord(1, "world", 1_050, 1_600, True),
        ),
        start_ms=500,
        end_ms=1_600,
    )
    ckb_chunk = ViralCaptionChunk(
        words=(ViralCaptionWord(2, "سڵاو", 1_700, 2_400, False),),
        start_ms=1_700,
        end_ms=2_400,
    )

    # 1. Explicit speaker_bio_window_ms=(2000, 6000) with hook_end_ms=3000 clamps start to 3350
    #    without extending end past 6000; too-short remaining span (2000, 4000) suppresses bio.
    html_clamped = build_hyperframes_overlay_html(
        (en_chunk,),
        duration_ms=15_000,
        hook_title_ckb="ئەنجامێکی گەورە",
        speaker_bio=("Dr. Sara", "Researcher"),
        speaker_bio_window_ms=(2_000, 6_000),
    )
    data_clamped = _extract_hf_data(html_clamped)
    assert data_clamped["speaker_bio"] is not None
    assert data_clamped["speaker_bio"]["start_ms"] == 3_350
    assert data_clamped["speaker_bio"]["end_ms"] == 6_000

    html_suppressed = build_hyperframes_overlay_html(
        (en_chunk,),
        duration_ms=15_000,
        hook_title_ckb="Big Hook",
        speaker_bio=("Dr. Sara", "Researcher"),
        speaker_bio_window_ms=(2_000, 4_000),
    )
    data_suppressed = _extract_hf_data(html_suppressed)
    assert data_suppressed["speaker_bio"] is None

    # 2. Physical alignment (left / right) instead of logical flex-start / flex-end.
    assert "justify-content: left;" in html_clamped
    assert "justify-content: right;" in html_clamped
    assert (
        "#stat-wrap.pos-upper_left {\n        left: 4.5%;\n        right: auto;\n"
        "        width: 37%;\n        justify-content: left;"
    ) in html_clamped
    assert (
        "#stat-wrap.pos-upper_right {\n        left: auto;\n        right: 4.5%;\n"
        "        width: 37%;\n        justify-content: right;"
    ) in html_clamped

    # 3. doc_rtl computed from caption words first (English captions + Kurdish hook => dir="ltr");
    #    empty captions fall back to hook/other surfaces (=> dir="rtl"); per-chunk is_rtl & JS dir.
    assert '<html lang="en" dir="ltr">' in html_clamped
    assert data_clamped["chunks"][0]["is_rtl"] is False
    cap_dir_idx = html_clamped.index('capLine.dir = ch.is_rtl ? "rtl" : "ltr";')
    rects_idx = html_clamped.index("wordRects = wordEls.map")
    assert cap_dir_idx < rects_idx

    html_mixed = build_hyperframes_overlay_html((en_chunk, ckb_chunk), duration_ms=15_000)
    data_mixed = _extract_hf_data(html_mixed)
    assert [c["is_rtl"] for c in data_mixed["chunks"]] == [False, True]

    html_empty_caps = build_hyperframes_overlay_html(
        (), duration_ms=15_000, hook_title_ckb="ئەنجامێکی گەورە"
    )
    assert '<html lang="ckb" dir="rtl">' in html_empty_caps

    # 4. Corner card compact CSS overrides for VS and checklist cards.
    for selector in (
        "#stat-wrap.pos-upper_left #stat-vs-grid",
        "grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);",
        "#stat-wrap.pos-upper_left .vs-pill",
        "width: 40px;",
        "#stat-wrap.pos-upper_left .vs-side",
        "overflow-wrap: anywhere;",
        "#stat-wrap.pos-upper_left .chk-row",
        "#stat-wrap.pos-upper_left .chk-badge",
        "width: 26px;",
        "#stat-wrap.pos-upper_left .chk-text",
        "font-size: 24px;",
    ):
        assert selector in html_clamped


# ---------------------------------------------------------------------------
# Items 5-6: visual_saliency.py + compiler.py clip_duration_ms wiring
# ---------------------------------------------------------------------------


def test_batch2_overlay_solver_nudge_collision_sorting_and_upper_bound() -> None:
    """Covers OCR3 Batch 2 items 5 & 6 in solve_overlay_card_placements."""
    # Item 5a: Nudged card must not overlap an already-placed card (even in another zone)
    # or a later pending interrupt, and output is sorted chronologically.
    early_placed = VisualInterrupt(6_000, 8_500, "10x | Speed", "chest")
    blocked_mid = VisualInterrupt(9_200, 11_700, "50% | Gain", "top")
    later_pending = VisualInterrupt(12_800, 15_300, "3x | Scale", "chest")
    # B-roll blocks [10_500, 11_800].
    # -1200 -> [8_000, 10_500] overlaps early_placed [6_000, 8_500] (rejected!)
    # +1200 -> [10_400, 12_900] overlaps B-roll AND later_pending [12_800, 15_300] (rejected!)
    # -1500 -> [7_700, 10_200] overlaps early_placed (rejected!)
    # +1500 -> [10_700, 13_200] overlaps later_pending (rejected!)
    placed, decs = solve_overlay_card_placements(
        (early_placed, blocked_mid, later_pending),
        (),
        blocked_broll_windows_ms=((10_500, 11_800),),
        clip_duration_ms=25_000,
    )
    assert len(placed) == 2
    assert decs[1].action == "suppressed"
    assert [v.start_ms for v in placed] == sorted(v.start_ms for v in placed)

    # Item 5b: Out-of-order placement after nudge returns sorted by (start_ms, end_ms).
    card_late_first = VisualInterrupt(12_000, 14_500, "2x | Later", "top")
    card_early_nudge = VisualInterrupt(7_200, 9_700, "5x | Earlier", "top")
    placed_sorted, _ = solve_overlay_card_placements(
        (card_late_first, card_early_nudge),
        (),
        blocked_broll_windows_ms=((8_800, 10_500),),
        clip_duration_ms=25_000,
    )
    assert len(placed_sorted) == 2
    assert placed_sorted[0].start_ms < placed_sorted[1].start_ms

    # Item 6a: When clip_duration_ms is None and end_card_start_ms is None, positive nudges are
    # disallowed while negative nudges still work.
    vi_pos_only = VisualInterrupt(13_100, 15_600, "2x | OnlyPos", "top")
    placed_no_bound, decs_no_bound = solve_overlay_card_placements(
        (vi_pos_only,),
        (),
        split_windows_ms=((9_000, 14_000),),
    )
    assert placed_no_bound == ()
    assert decs_no_bound[0].action == "suppressed"

    placed_with_bound, decs_with_bound = solve_overlay_card_placements(
        (vi_pos_only,),
        (),
        split_windows_ms=((9_000, 14_000),),
        clip_duration_ms=25_000,
    )
    assert len(placed_with_bound) == 1
    assert placed_with_bound[0].start_ms == 14_300
    assert "nudged_+1200ms" in decs_with_bound[0].reason


# ---------------------------------------------------------------------------
# Item 7: broll.py compound spoken English number parser
# ---------------------------------------------------------------------------


def test_batch2_broll_english_compound_spoken_numbers_and_unconsumed_prefix_guard() -> None:
    """Covers OCR3 Batch 2 item 7 in extract_english_stat_interrupts."""

    def _words_from(tokens: list[str], start_ms: int = 4_000) -> tuple[Word, ...]:
        out: list[Word] = []
        t = start_ms
        for tok in tokens:
            out.append(Word(tok, t, t + 300, 0.98))
            t += 350
        return tuple(out)

    # 1. "five hundred million dollars" -> "$500M"
    w1 = _words_from(
        ["They", "raised", "five", "hundred", "million", "dollars", "for", "clean", "power"]
    )
    c1 = extract_english_stat_interrupts(w1, clip_duration_ms=20_000)
    assert len(c1) == 1 and c1[0].text_ckb.startswith("$500M |")

    # 2. "twenty five percent" -> "25%"
    w2 = _words_from(["Costs", "dropped", "twenty", "five", "percent", "across", "solar", "grids"])
    c2 = extract_english_stat_interrupts(w2, clip_duration_ms=20_000)
    assert len(c2) == 1 and c2[0].text_ckb.startswith("25% |")

    # 3. "thirty two years" -> "32 years"
    w3 = _words_from(["It", "took", "thirty", "two", "years", "for", "bridges", "rebuilding"])
    c3 = extract_english_stat_interrupts(w3, clip_duration_ms=20_000)
    assert len(c3) == 1 and c3[0].text_ckb.startswith("32 years |")

    # 4. "two hundred dollars" -> "$200" and "two hundred and fifty percent" -> "250%"
    w4 = _words_from(["Every", "ticket", "cost", "two", "hundred", "dollars", "during", "launch"])
    c4 = extract_english_stat_interrupts(w4, clip_duration_ms=20_000)
    assert len(c4) == 1 and c4[0].text_ckb.startswith("$200 |")

    w5 = _words_from(
        ["Output", "jumped", "two", "hundred", "and", "fifty", "percent", "over", "winter"]
    )
    c5 = extract_english_stat_interrupts(w5, clip_duration_ms=20_000)
    assert len(c5) == 1 and c5[0].text_ckb.startswith("250% |")

    # 5. Unconsumed number word sitting at i - 1 blocks truncated tail emission.
    w_trunc = _words_from(["Only", "fourteen", "twenty", "five", "percent", "survived", "floods"])
    c_trunc = extract_english_stat_interrupts(w_trunc, clip_duration_ms=20_000)
    assert c_trunc == ()


# ---------------------------------------------------------------------------
# Items 8-10: schema.py, tiktok_subs.py, post_compile.py
# ---------------------------------------------------------------------------


def test_batch2_schema_moving_ge2_gate_and_stationary_scale() -> None:
    """Covers OCR3 Batch 2 item 8 in compile_restrained_camera_filter."""
    # Single-frame moving segment (40ms at 25fps => 1 frame) must bypass split+trim+concat.
    flt_1f, _ = compile_restrained_camera_filter(
        4_000,
        (CameraMove(1_000, 1_040, "slow_push", 1.0, 1.15, "emphasis"),),
        fps=25.0,
        width=1080,
        height=1920,
        supersample=True,
    )
    assert not flt_1f.startswith("split=")
    assert "zoompan=" in flt_1f

    # >=2-frame moving segment uses split+trim+concat AND stationary segments include scale=W:H.
    flt_ok, _ = compile_restrained_camera_filter(
        4_000,
        (CameraMove(1_000, 2_000, "slow_push", 1.0, 1.15, "emphasis"),),
        fps=25.0,
        width=720,
        height=1280,
        supersample=True,
    )
    assert flt_ok.startswith("split=4[cm_in_0]")
    assert (
        "[cm_in_0]trim=start_frame=0:end_frame=25,setpts=PTS-STARTPTS,"
        "scale=720:1280:flags=lanczos,setsar=1[cm_out_0]"
    ) in flt_ok


def test_batch2_tiktok_subs_ass_center_x_respects_platform_right_rail() -> None:
    """Covers OCR3 Batch 2 item 9 in build_viral_tiktok_ass."""
    words = (
        Word("Hello", 0, 1_000, 0.99),
        Word("world", 1_050, 2_000, 0.99),
    )
    chunks = pace_viral_captions(words, duration_ms=3_000)
    ass_reels = build_viral_tiktok_ass(
        chunks,
        clip_duration_ms=3_000,
        play_res_x=1080,
        play_res_y=1920,
        split_screen_windows_ms=((0, 3_000),),
        platform_profile="reels",
    )
    # Reels right UI rail shifts ass_center_x strictly left of generic (474 vs 517).
    m = re.search(r"\\an5\\pos\((\d+),(\d+)\)", ass_reels)
    assert m is not None
    assert int(m.group(1)) == 474

    ass_generic = build_viral_tiktok_ass(
        chunks,
        clip_duration_ms=3_000,
        play_res_x=1080,
        play_res_y=1920,
        split_screen_windows_ms=((0, 3_000),),
        platform_profile="generic",
    )
    assert r"\an5\pos(517," in ass_generic


def test_batch2_post_compile_remux_splits_overlong_3word_caption_beat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers OCR3 Batch 2 item 10 in remux_v8_clip_subtitles."""
    cid = "remux-3w"
    clean_mp4 = tmp_path / f"{cid}.v8.clean.mp4"
    clean_mp4.write_bytes(b"clean")
    final_mp4 = tmp_path / f"{cid}.v8.mp4"
    final_mp4.write_bytes(b"final")
    director_json = tmp_path / f"{cid}.director.json"
    words_json = tmp_path / f"{cid}.words.json"

    init_script = DirectorScript(
        clip_id=cid,
        hook_title_ckb="Short Hook",
        caption_beats=(CaptionBeat(word_indices=(0, 1, 2), power_word_index=1),),
    )
    director_json.write_text(json.dumps(init_script.to_dict()), encoding="utf-8")
    words_json.write_text(
        json.dumps(
            {
                "clip_id": cid,
                "duration_ms": 3_000,
                "fps": 25.0,
                "width": 1080,
                "height": 1920,
                "sub_engine": "skia",
                "words": [
                    {"idx": 0, "w": "one", "start_ms": 0, "end_ms": 900, "conf": 0.99},
                    {"idx": 1, "w": "two", "start_ms": 950, "end_ms": 1_800, "conf": 0.99},
                    {"idx": 2, "w": "six", "start_ms": 1_850, "end_ms": 2_900, "conf": 0.99},
                ],
            }
        ),
        encoding="utf-8",
    )

    seen_scripts: list[DirectorScript] = []

    class _FakeSub:
        def render_subtitles(self, **kw: Any) -> SubtitleArtifact:
            seen_scripts.append(kw["script"])
            ass_p = Path(kw["out_dir"]) / f"{cid}.v8.ass"
            ass_p.write_text("[Script Info]\n", encoding="utf-8")
            ov_p = Path(kw["out_dir"]) / f"{cid}.v8.overlay.mov"
            ov_p.write_bytes(b"mov")
            return SubtitleArtifact(engine="skia", ass_path=ass_p, overlay_path=ov_p, chunk_count=2)

    ns_dict = {k: getattr(compiler_mod, k) for k in dir(compiler_mod) if not k.startswith("__")}

    def _fake_comp(*a: Any, **kw: Any) -> Path:
        out_p = Path(kw.get("output_mp4", a[2]))
        out_p.write_bytes(b"remuxed")
        return out_p

    ns_dict["composite_subtitle_overlay_onto_clean_base"] = _fake_comp
    ns_dict["burn_ass_onto_clean_base"] = _fake_comp
    monkeypatch.setattr(post_compile_mod, "_c", lambda: types.SimpleNamespace(**ns_dict))
    monkeypatch.setattr(
        "hawedit.v8.delivery_pack.extract_v8_cover_png",
        lambda _mp4, out_png, **_kw: (
            Path(out_png).write_bytes(b"\x89PNG\r\n\x1a\n"),
            Path(out_png),
        )[1],
    )

    remux_v8_clip_subtitles(
        final_mp4,
        repairs=(WordRepair(word_index=1, original="two", repaired="extraordinary", reason="fix"),),
        enable_grill=False,
        subtitle_renderer=_FakeSub(),
    )
    assert seen_scripts
    assert [b.word_indices for b in seen_scripts[0].caption_beats] == [(0, 1), (2,)]


# ---------------------------------------------------------------------------
# Items 11-15: compiler.py (overlay cleanup, 3-word beat split, critique repair preserve,
#              seam click 2nd-largest adj2, 3-way parallel B-roll 1500ms padding)
# ---------------------------------------------------------------------------


def test_batch3a_render_subtitles_unlinks_temp_overlay_on_base_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers OCR3 Batch 3A item 11a: render_subtitles cleans temp SSD overlay on BaseException."""
    fonts_dir = tmp_path / "fonts"
    fonts_dir.mkdir()
    (fonts_dir / "Vazirmatn.ttf").write_bytes(b"ttf")
    words = (Word("Hello", 0, 600, 0.98), Word("world", 650, 1_200, 0.98))
    script = DirectorScript(clip_id="ov-clean", hook_title_ckb="Hook")
    created_paths: list[Path] = []

    def _boom_kb(*_a: Any, **kw: Any) -> Path:
        ov = Path(kw["output_mov_or_mkv"])
        ov.write_bytes(b"partial-mov")
        overlay_band_metadata_path(ov).write_text("{}", encoding="utf-8")
        created_paths.append(ov)
        raise KeyboardInterrupt("ctrl-c")

    monkeypatch.setattr(compiler_mod, "render_tiktok_overlay_video", _boom_kb)
    rend = DefaultV8SubtitleRenderer(fonts_dir=fonts_dir, keep_overlay=False)
    with pytest.raises(KeyboardInterrupt):
        rend.render_subtitles(
            words=words,
            script=script,
            clip_duration_ms=2_000,
            out_dir=tmp_path,
            engine="skia",
        )
    assert created_paths and not created_paths[0].exists()
    assert not overlay_band_metadata_path(created_paths[0]).exists()

    def _boom_rt(*_a: Any, **kw: Any) -> Path:
        ov = Path(kw["output_mov_or_webm"])
        ov.write_bytes(b"partial-hf")
        overlay_band_metadata_path(ov).write_text("{}", encoding="utf-8")
        created_paths.append(ov)
        raise RuntimeError("hf crash")

    monkeypatch.setattr(compiler_mod, "render_hyperframes_overlay_video", _boom_rt)
    with pytest.raises(V8CompileError, match="HyperFrames motion-graphics overlay failed"):
        rend.render_subtitles(
            words=words,
            script=script,
            clip_duration_ms=2_000,
            out_dir=tmp_path,
            engine="hyperframes",
        )
    assert len(created_paths) == 2 and not created_paths[1].exists()
    assert not overlay_band_metadata_path(created_paths[1]).exists()


def test_batch3a_compiler_finally_overlay_cleanup_3word_splits_and_local_repair_preserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers OCR3 Batch 3A items 6b, 11b, 12, and 13 in compiler.py."""
    # Direct unit test of _split_overlong_three_word_beats (with and without repairs).
    w_long = (
        Word("super", 0, 400, 0.99),
        Word("duper", 420, 800, 0.99),
        Word("longword", 820, 1_200, 0.99),
    )
    raw_beats = (CaptionBeat(word_indices=(0, 1, 2), power_word_index=2),)
    split = _split_overlong_three_word_beats(raw_beats, w_long)
    assert [b.word_indices for b in split] == [(0, 1), (2,)]
    assert split[1].power_word_index == 2

    # End-to-end compile_v8_clip covering:
    # - item 6b: solve_overlay_card_placements receives clip_duration_ms=effective_duration_ms
    # - item 11b: keep_overlay=True keeps ONLY final retry overlay & unlinks stale attempt overlay
    # - item 12: overlong 3-word beat split before _run (with 0 repairs!) AND after critique repair
    # - item 13: local-omni malformed non-empty word_repairs preserves prev_script.word_repairs
    src = tmp_path / "src.mp4"
    src.write_bytes(b"mp4")
    wav = _make_wav(tmp_path / "c.wav")
    words = (
        Word("one", 0, 500, 0.99),
        Word("two", 550, 1_000, 0.99),
        Word("six", 1_050, 1_500, 0.99),
        Word("super", 2_000, 2_500, 0.99),
        Word("duper", 2_550, 3_000, 0.99),
        Word("longword", 3_050, 3_600, 0.99),
    )
    seen_clip_dur_args: list[int | None] = []
    real_solver = solve_overlay_card_placements

    def _spy_solver(*a: Any, **kw: Any) -> Any:
        seen_clip_dur_args.append(kw.get("clip_duration_ms"))
        return real_solver(*a, **kw)

    monkeypatch.setattr("hawedit.visual_saliency.solve_overlay_card_placements", _spy_solver)
    monkeypatch.setattr(
        compiler_mod,
        "_prepare_real_timeline",
        lambda **_kw: compiler_mod._PreparedTimeline(
            source_width=1920,
            source_height=1080,
            source_fps=25.0,
            effective_duration_ms=10_000,
            effective_words=words,
            raw_shot_cuts_ms=(),
            effective_shot_cuts_ms=(),
            effective_jump_cuts_ms=(),
            silence_plan=None,
            assembly_spans=None,
            clip_wav_path=wav,
            proxy_mp4_path=src,
            director_proxy_mp4=None,
        ),
    )
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_kw: VisualSaliencyTimeline((), (), (), (), ("test",)),
    )

    overlay_paths_emitted: list[Path] = []
    sub_call = 0

    class _RetrySub:
        def render_subtitles(self, **kw: Any) -> SubtitleArtifact:
            nonlocal sub_call
            sub_call += 1
            out_d = Path(kw["out_dir"])
            out_d.mkdir(parents=True, exist_ok=True)
            ass_p = out_d / f"{kw['script'].clip_id}.v8.ass"
            ass_p.write_text("[Script Info]\n", encoding="utf-8")
            ov_p = out_d / f"{kw['script'].clip_id}.attempt{sub_call}.overlay.mov"
            ov_p.write_bytes(b"mov")
            overlay_band_metadata_path(ov_p).write_text("{}", encoding="utf-8")
            overlay_paths_emitted.append(ov_p)
            return SubtitleArtifact(engine="skia", ass_path=ass_p, overlay_path=ov_p, chunk_count=2)

    monkeypatch.setattr(
        compiler_mod.DefaultV8ClipRenderer,
        "render_clip_media",
        lambda _self, **kw: (
            Path(kw["output_mp4"]).write_bytes(b"mp4"),
            Path(kw["output_mp4"]),
        )[1],
    )
    monkeypatch.setattr(
        compiler_mod.DefaultV8ClipRenderer,
        "render_clean_base_media",
        lambda _self, **kw: (
            Path(kw["clean_base_mp4"]).write_bytes(b"clean"),
            Path(kw["clean_base_mp4"]),
        )[1],
    )
    monkeypatch.setattr(
        compiler_mod,
        "composite_subtitle_overlay_onto_clean_base",
        lambda **kw: (
            Path(kw["output_mp4"]).write_bytes(b"mp4"),
            Path(kw["output_mp4"]),
        )[1],
    )

    crit_call = 0

    class _DirCrit:
        def direct_clip(self, **kw: Any) -> DirectorScript:
            return DirectorScript(
                clip_id=kw["clip_id"],
                hook_title_ckb="Clean Hook",
                word_repairs=(WordRepair(0, "one", "won", "init"),),
                caption_beats=(
                    CaptionBeat(word_indices=(0, 1, 2)),  # 11 chars -> valid initially
                    CaptionBeat(word_indices=(3, 4, 5)),  # 20 chars -> MUST split before _run!
                ),
                visual_interrupts=(VisualInterrupt(4_000, 6_500, "2x | Fast", "top"),),
            )

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            nonlocal crit_call
            crit_call += 1
            if crit_call == 1:
                # Patch includes malformed word_repairs (must NOT wipe prev repair!) + hook edit.
                return CritiqueVerdict(
                    approved=False,
                    score=70.0,
                    issues=("tweak hook",),
                    patch={
                        "hook_title_ckb": "Sharper Hook",
                        "word_repairs": [{"bad_key": "invalid"}],
                    },
                )
            return CritiqueVerdict(approved=True, score=95.0)

    res = compile_v8_clip(
        source_mp4=src,
        clip_id="b3a-combo",
        clip_in_ms=0,
        clip_out_ms=10_000,
        words=words,
        out_dir=tmp_path / "out_combo",
        config=V8CompileConfig(
            director_backend="local-omni",
            language="en",
            sub_engine="skia",
            show_cards=True,
            keep_overlay=True,
            keep_clean_base=False,
            enable_asd=False,
            enable_grill=False,
            enable_critique=True,
            max_critique_revisions=1,
            enable_local_vlm=False,
        ),
        director=_DirCrit(),
        subtitle_renderer=_RetrySub(),
    )
    assert seen_clip_dur_args and all(d == 10_000 for d in seen_clip_dur_args)
    # Malformed non-empty local-omni word_repairs did NOT wipe prev_script.word_repairs!
    assert len(res.script.word_repairs) == 1 and res.script.word_repairs[0].repaired == "won"
    # Overlong 3-word beat (3,4,5) was split to (3,4),(5,) even without new repairs!
    assert (3, 4) in [b.word_indices for b in res.script.caption_beats]
    assert (5,) in [b.word_indices for b in res.script.caption_beats]
    # keep_overlay=True kept ONLY final overlay (attempt2) and cleaned stale attempt1!
    assert len(overlay_paths_emitted) == 2
    assert not overlay_paths_emitted[0].exists()
    assert not overlay_band_metadata_path(overlay_paths_emitted[0]).exists()
    assert overlay_paths_emitted[1].exists()


def test_batch3a_seam_clicks_catches_1sample_dirac_pop_and_rejects_sibilant() -> None:
    """Covers OCR3 Batch 3A item 14: 2nd-largest adj2 detects 1-sample pops, rejects /s/."""
    sr = 48_000
    n = sr  # 1 second
    # 1. Pure 1-sample Dirac pop at 500ms -> np.diff has TWO equal adjacent spikes [14000, 14000]!
    pop_pcm = np.zeros(n, dtype=np.float64)
    pop_pcm[sr // 2] = 14_000.0
    pop_db, pop_defects = measure_audio_seam_clicks_db(pop_pcm, sr, (500,))
    assert pop_db is not None and pop_db > 20.0
    assert pop_defects

    # 2. 2-sample bandlimited step at 500ms -> still detected!
    step2_pcm = np.zeros(n, dtype=np.float64)
    step2_pcm[sr // 2] = 5_000.0
    step2_pcm[sr // 2 + 1 :] = 14_000.0
    s2_db, s2_defects = measure_audio_seam_clicks_db(step2_pcm, sr, (500,))
    assert s2_db is not None and s2_db > 20.0
    assert s2_defects

    # 3. Broadband >=4-sample /s/ sibilant burst -> still rejected!
    sib_pcm = np.zeros(n, dtype=np.float64)
    c = sr // 2
    burst = np.array([6_000, -6_000, 6_500, -6_500, 7_000, -6_800, 6_200, -5_800], dtype=np.float64)
    sib_pcm[c - 4 : c + 4] = burst
    sib_db, sib_defects = measure_audio_seam_clicks_db(sib_pcm, sr, (500,))
    assert sib_defects == ()
    assert sib_db == 0.0


def test_batch3a_parallel_broll_merge_pads_sem_broll_wins_by_1500ms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers OCR3 Batch 3A item 15: 3-way parallel B-roll pads sem_broll_wins by +-1500 ms."""
    src = tmp_path / "broll_pad_src.mp4"
    src.write_bytes(b"mp4")
    wav = _make_wav(tmp_path / "broll_pad.wav")
    broll_file = tmp_path / "clip_broll.mp4"
    broll_file.write_bytes(b"broll")
    words = (
        Word("سڵاو", 0, 2_000, 0.99),
        Word("کوردستان", 2_500, 6_000, 0.99),
        Word("جوانە", 10_500, 14_000, 0.99),
    )
    seen_blocked_calls: list[tuple[tuple[int, int], ...]] = []
    call_num = 0

    def _fake_resolve_broll(*_a: Any, **kw: Any) -> tuple[tuple[BRollItem, ...], tuple[Any, ...]]:
        nonlocal call_num
        call_num += 1
        seen_blocked_calls.append(tuple(kw.get("blocked_windows_ms", ())))
        if call_num == 1:
            return (
                (
                    BRollItem(
                        path=broll_file, start_ms=5_000, duration_ms=3_000, position="top_pip"
                    ),
                ),
                (),
            )
        return (), ()

    monkeypatch.setattr(compiler_mod, "resolve_visual_cues_to_broll", _fake_resolve_broll)
    monkeypatch.setattr(compiler_mod, "_extract_wav_from_media", lambda *_a, **_kw: wav)
    monkeypatch.setattr(
        "hawedit.v8.editorial_polish.polish_clip_editorial_ckb",
        lambda *_a, **_kw: EditorialPolishResult(
            hook_title_ckb="سڵاو کوردستان",
            insight_interrupts=(),
            word_repairs=(),
            visual_cues=(
                VisualCue(
                    anchor_word_idx=2,
                    query_en="mountains landscape",
                    layout="broll_pip",
                    duration_ms=2_500,
                ),
            ),
        ),
    )
    monkeypatch.setattr(
        compiler_mod,
        "_prepare_real_timeline",
        lambda **_kw: compiler_mod._PreparedTimeline(
            source_width=1920,
            source_height=1080,
            source_fps=25.0,
            effective_duration_ms=16_000,
            effective_words=words,
            raw_shot_cuts_ms=(),
            effective_shot_cuts_ms=(),
            effective_jump_cuts_ms=(),
            silence_plan=None,
            assembly_spans=None,
            clip_wav_path=wav,
            proxy_mp4_path=src,
            director_proxy_mp4=src,
        ),
    )
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_kw: VisualSaliencyTimeline((), (), (), (), ("test",)),
    )

    def _fake_render_subtitles(_self: Any, **skw: Any) -> SubtitleArtifact:
        out_d = Path(skw["out_dir"])
        out_d.mkdir(parents=True, exist_ok=True)
        ass_p = out_d / f"{skw['script'].clip_id}.v8.ass"
        ass_p.write_text("[Script Info]\n", encoding="utf-8")
        return SubtitleArtifact(engine="libass", ass_path=ass_p, chunk_count=1)

    monkeypatch.setattr(
        compiler_mod.DefaultV8SubtitleRenderer,
        "render_subtitles",
        _fake_render_subtitles,
    )
    monkeypatch.setattr(
        compiler_mod.DefaultV8ClipRenderer,
        "render_clip_media",
        lambda _self, **rkw: (
            Path(rkw["output_mp4"]).write_bytes(b"mp4"),
            Path(rkw["output_mp4"]),
        )[1],
    )
    monkeypatch.setattr(
        compiler_mod,
        "create_director_brain",
        lambda *_a, **_kw: types.SimpleNamespace(
            direct_clip=lambda **dkw: DirectorScript(
                clip_id=dkw["clip_id"], hook_title_ckb="سڵاو کوردستان"
            ),
            critique_clip=lambda **_dkw: CritiqueVerdict(approved=True, score=95.0),
        ),
    )

    compile_v8_clip(
        source_mp4=src,
        clip_id="broll-pad-3way",
        clip_in_ms=0,
        clip_out_ms=16_000,
        words=words,
        out_dir=tmp_path / "out_broll_pad",
        config=V8CompileConfig(
            director_backend="gemini",
            language="ckb",
            sub_engine="libass",
            enable_broll=True,
            max_broll_items=3,
            allow_web_stock=True,
            auto_match_broll_lut=False,
            enable_asd=False,
            enable_grill=False,
            enable_critique=False,
            enable_local_vlm=False,
            enable_coherence_pass=False,
        ),
        semantic_visual_cues=(
            VisualCue(
                anchor_word_idx=1,
                query_en="city skyline",
                layout="broll_pip",
                duration_ms=3_000,
            ),
        ),
        semantic_word_idx_to_ms={1: 2_500},
    )
    assert len(seen_blocked_calls) == 2
    # Sem B-roll at [5000, 8000] must be padded by +-1500 ms -> (3500, 9500)!
    assert (3_500, 9_500) in seen_blocked_calls[1]


# ---------------------------------------------------------------------------
# Items 16-17: director.py bounded param retry & editorial_polish.py fused-echo guard
# ---------------------------------------------------------------------------


def test_batch3a_director_bounded_optional_param_retry_handles_reverse_order() -> None:
    """Covers OCR3 Batch 3A item 16: rejects frequency_penalty first, then reasoning_effort."""
    MODEL_PARAM_CACHE.clear()
    base_url = "http://127.0.0.1:9999/v1"
    sent_payloads: list[dict[str, Any]] = []

    def _fake_transport(
        url: str, body: bytes | None, _headers: Mapping[str, str]
    ) -> tuple[int, str]:
        if url.endswith("/models"):
            return 200, json.dumps({"data": [{"id": "test-omni-model"}]})
        assert body is not None
        payload = json.loads(body.decode("utf-8"))
        sent_payloads.append(payload)
        # Reject in REVERSE order of tuple ("reasoning_effort", "frequency_penalty")!
        if "frequency_penalty" in payload:
            return 400, json.dumps({"error": {"message": "Unknown parameter: frequency_penalty"}})
        if "reasoning_effort" in payload:
            return 400, json.dumps({"error": {"message": "Unsupported field: reasoning_effort"}})
        return 200, json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "hook_title_ckb": "سڵاو",
                                    "word_repairs": [],
                                    "cuts": [],
                                    "camera_moves": [],
                                    "caption_beats": [],
                                    "visual_interrupts": [],
                                }
                            )
                        }
                    }
                ]
            }
        )

    dir_obj = LocalOmniDirector(
        base_url=base_url,
        model_id="test-omni-model",
        modality="text",
        transport=_fake_transport,
    )
    resp = dir_obj._call_chat_completion(
        system_prompt="sys",
        user_prompt="usr",
        frames=(),
        audio_bytes=None,
        schema_name="test_schema",
        schema={"type": "object", "properties": {}, "required": []},
    )
    assert isinstance(resp, str) and "hook_title_ckb" in resp
    assert len(sent_payloads) == 3
    assert "frequency_penalty" in sent_payloads[0] and "reasoning_effort" in sent_payloads[0]
    assert "frequency_penalty" not in sent_payloads[1] and "reasoning_effort" in sent_payloads[1]
    assert (
        "frequency_penalty" not in sent_payloads[2] and "reasoning_effort" not in sent_payloads[2]
    )
    assert MODEL_PARAM_CACHE.is_unsupported(base_url, "test-omni-model", "frequency_penalty")
    assert MODEL_PARAM_CACHE.is_unsupported(base_url, "test-omni-model", "reasoning_effort")
    MODEL_PARAM_CACHE.clear()


def test_batch3a_editorial_polish_fused_echo_does_not_drop_short_preposition() -> None:
    """Covers OCR3 Batch 3A item 17: short Kurdish preposition 'لە' is not falsely flagged."""
    # Short preposition matching only clean_prev[-2] prefix must NOT be dropped!
    assert (
        is_hallucinated_fused_echo_repair(
            original="بۆ",
            repaired="لە",
            prev_tokens=("لە", "کوردستان"),
        )
        is False
    )
    # Real fused echo spanning past clean_prev[-2] into clean_prev[-1] IS still caught!
    assert (
        is_hallucinated_fused_echo_repair(
            original="جارێکە",
            repaired="بەوجۆرە",
            prev_tokens=("بەو", "جۆرەیە"),
        )
        is True
    )
    assert (
        is_hallucinated_fused_echo_repair(
            original="جارێکە",
            repaired="بەوجۆرەیە",
            prev_tokens=("بەو", "جۆرەیە"),
        )
        is True
    )


# ---------------------------------------------------------------------------
# R8-v2 surgical edge cases (#588): cold-open beat split, pronoun guard, "بێ" tail
# ---------------------------------------------------------------------------


def test_r8v2_split_caption_beats_at_breaks_and_editorial_ir_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CaptionBeats never straddle cold_open_end_ms/non-monotonic seams; Editorial IR verifies."""
    # 1. Direct unit check on _split_caption_beats_at_breaks preserving power_word & accent_color.
    words_co = (
        Word("سەرکەوتن", 100, 900, 0.99),  # mid 500 < 2200 (cold_open)
        Word("نزیکە", 1_000, 2_100, 0.99),  # mid 1550 < 2200 (cold_open)
        Word("چیرۆکی", 2_300, 3_100, 0.99),  # mid 2700 >= 2200 (body)
        Word("ئێمە", 3_200, 4_000, 0.99),  # mid 3600 >= 2200 (body)
        Word("سەرکەوتن", 5_100, 5_900, 0.99),  # body repeat of cold_open
        Word("نزیکە", 6_000, 7_100, 0.99),  # body repeat of cold_open
    )
    straddling = (
        CaptionBeat(word_indices=(0, 1, 2), power_word_index=1, accent_color="#D9FF00"),
        CaptionBeat(word_indices=(3, 4), power_word_index=4, accent_color="#FFD700"),
    )
    split_b = _split_caption_beats_at_breaks(straddling, words_co, (2_200,))
    assert [b.word_indices for b in split_b] == [(0, 1), (2,), (3, 4)]
    assert split_b[0].power_word_index == 1 and split_b[0].accent_color == "#D9FF00"
    assert split_b[1].power_word_index is None and split_b[1].accent_color == "#D9FF00"

    # 2. Full compile_v8_clip + real plan_from_v8_artifacts + verify_editorial_plan with cold_open!
    src = tmp_path / "r8v2_src.mp4"
    src.write_bytes(b"mp4")
    wav = _make_wav(tmp_path / "r8v2.wav")
    co_span = AssemblySpan(
        span_index=0,
        source_in_ms=12_900,
        source_out_ms=15_100,
        duration_ms=2_200,
        sentences=(
            Sentence(
                words=(
                    Word("سەرکەوتن", 13_000, 13_800, 0.99),
                    Word("نزیکە", 13_900, 15_000, 0.99),
                ),
                complete=True,
            ),
        ),
        role="cold_open",
    )
    body_span = AssemblySpan(
        span_index=1,
        source_in_ms=10_000,
        source_out_ms=15_200,
        duration_ms=5_200,
        sentences=(
            Sentence(
                words=(
                    Word("چیرۆکی", 10_100, 10_900, 0.99),
                    Word("ئێمە", 11_000, 11_800, 0.99),
                    Word("سەرکەوتن", 12_900, 13_700, 0.99),
                    Word("نزیکە", 13_800, 14_900, 0.99),
                ),
                complete=True,
            ),
        ),
        role="body",
    )
    monkeypatch.setattr(
        compiler_mod,
        "_prepare_real_timeline",
        lambda **_kw: compiler_mod._PreparedTimeline(
            source_width=1920,
            source_height=1080,
            source_fps=25.0,
            effective_duration_ms=7_400,
            effective_words=words_co,
            raw_shot_cuts_ms=(),
            effective_shot_cuts_ms=(),
            effective_jump_cuts_ms=(),
            silence_plan=None,
            assembly_spans=(co_span, body_span),
            clip_wav_path=wav,
            proxy_mp4_path=src,
            director_proxy_mp4=None,
        ),
    )
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_kw: VisualSaliencyTimeline((), (), (), (), ("test",)),
    )

    def _fake_subs(_self: Any, **skw: Any) -> SubtitleArtifact:
        out_d = Path(skw["out_dir"])
        out_d.mkdir(parents=True, exist_ok=True)
        ass_p = out_d / f"{skw['script'].clip_id}.v8.ass"
        ass_p.write_text("[Script Info]\n", encoding="utf-8")
        return SubtitleArtifact(engine="libass", ass_path=ass_p, chunk_count=3)

    monkeypatch.setattr(compiler_mod.DefaultV8SubtitleRenderer, "render_subtitles", _fake_subs)
    monkeypatch.setattr(
        compiler_mod.DefaultV8ClipRenderer,
        "render_clip_media",
        lambda _self, **rkw: (
            Path(rkw["output_mp4"]).write_bytes(b"mp4"),
            Path(rkw["output_mp4"]),
        )[1],
    )

    class _StraddleDir:
        def direct_clip(self, **kw: Any) -> DirectorScript:
            return DirectorScript(
                clip_id=kw["clip_id"],
                hook_title_ckb="سەرکەوتن نزیکە",
                caption_beats=(
                    CaptionBeat(word_indices=(0,)),
                    CaptionBeat(word_indices=(1, 2), power_word_index=1),  # straddles co_end=2200!
                    CaptionBeat(word_indices=(3, 4)),
                    CaptionBeat(word_indices=(5,)),
                ),
            )

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            return CritiqueVerdict(approved=True, score=95.0)

    out_dir = tmp_path / "out_r8v2_ir"
    res = compile_v8_clip(
        source_mp4=src,
        clip_id="r8v2-co-ir",
        clip_in_ms=10_000,
        clip_out_ms=15_200,
        words=words_co,
        out_dir=out_dir,
        config=V8CompileConfig(
            director_backend="offline",
            language="ckb",
            sub_engine="libass",
            enable_asd=False,
            enable_grill=False,
            enable_critique=False,
            enable_local_vlm=False,
            enable_coherence_pass=False,
        ),
        director=_StraddleDir(),
        semantic_assembly_spans=(co_span, body_span),
    )
    assert all(not (1 in b.word_indices and 2 in b.word_indices) for b in res.script.caption_beats)
    plan = plan_from_v8_artifacts(
        director_json_path=res.script_path,
        words_json_path=out_dir / "r8v2-co-ir.words.json",
        source_mp4=src,
    )
    report = verify_editorial_plan(plan)
    assert report.passed is True, f"Unexpected Editorial IR issues: {report.issues}"
    assert not any(v.code == "unordered_token_coverage" for v in report.issues)


def test_r8v2_select_cold_open_skips_unresolved_demonstrative_pronoun() -> None:
    """_select_cold_open_span skips 'ئەوە ...' teaser in favor of a self-contained clause."""
    s0 = Sentence(
        words=(
            Word("سەرەتا", 0, 3_500, 0.99),
            Word("باسێکی", 3_700, 7_500, 0.99),
            Word("گرنگمان", 7_700, 11_500, 0.99),
            Word("هەیە.", 11_700, 15_000, 0.99),
        ),
        complete=True,
    )
    s_pronoun = Sentence(
        words=(
            Word("ئەوە", 18_000, 18_500, 0.99),
            Word("زۆر", 18_550, 19_000, 0.99),
            Word("گرنگە", 19_050, 19_600, 0.99),
            Word("بۆ", 19_650, 20_000, 0.99),
            Word("هەموومان.", 20_050, 20_700, 0.99),
        ),
        complete=True,
    )
    s_clean = Sentence(
        words=(
            Word("سەرکەوتنی", 22_500, 23_100, 0.99),
            Word("ئەم", 23_150, 23_600, 0.99),
            Word("کارە", 23_650, 24_200, 0.99),
            Word("بە", 24_250, 24_600, 0.99),
            Word("هەوڵدانە.", 24_650, 25_300, 0.99),
        ),
        complete=True,
    )
    all_words = (*s0.words, *s_pronoun.words, *s_clean.words)
    body_span = AssemblySpan(
        span_index=0,
        source_in_ms=0,
        source_out_ms=28_000,
        duration_ms=28_000,
        sentences=(s0, s_pronoun, s_clean),
        role="body",
    )
    chosen = _select_cold_open_span(
        (body_span,),
        all_words,
        clip_in_ms=0,
        clip_out_ms=28_000,
        payoff_at_ms=19_000,  # points right at s_pronoun, forcing skip to clean clause!
        excited_intervals_ms=((18_000, 20_700),),
        cold_open_min_ms=1_800,
        cold_open_max_ms=3_400,
        boundary_pad_ms=80,
    )
    assert chosen is not None
    first_w = chosen.sentences[0].words[0].w.strip().rstrip(".,،!؟?؛;:")
    assert first_w not in {"ئەوە", "ئەمە", "ئەوان", "ئەمان", "ئەوانە", "ئەمانە"}


def test_r8v2_offline_ends_with_dangling_rejects_bare_be_allows_predicates() -> None:
    """Offline _ends_with_dangling rejects 'ئاوە بێ' while allowing complete predicates."""

    def _mk_sent(toks: list[str]) -> Sentence:
        return Sentence(
            words=tuple(Word(t, i * 300, (i + 1) * 300 - 20, 0.99) for i, t in enumerate(toks)),
            complete=True,
        )

    assert _ends_with_dangling(_mk_sent(["کەسێک", "لە", "ئاوە", "بێ"])) is True
    assert _ends_with_dangling(_mk_sent(["بێ"])) is True
    for ok_prev in ("چی", "چۆن", "باش", "خۆش", "ساڵ"):
        assert _ends_with_dangling(_mk_sent(["ئەم", "کارە", ok_prev, "بێ"])) is False


def test_r8v3_virtual_camera_double_cut_guard_and_alignment() -> None:
    """Covers #590: perceptual snap guard_ms=420 and double-cut virtual cut alignment."""
    # 1. Perceptual anchor snapping refuses to snap a virtual cut to 280 ms from a hard cut
    #    (3000 ms vs 3280 ms), while still snapping an isolated virtual cut (>420 ms away).
    crops_snap = (
        LockedCropWindow(0, 2_820, 960, 420, 240, active_track_id=1),
        LockedCropWindow(2_820, 8_000, 500, 420, 240, active_track_id=2),
        LockedCropWindow(8_000, 12_000, 1400, 420, 240, active_track_id=1),
    )
    snapped = _snap_virtual_camera_crops_to_perceptual_anchors(
        crops_snap,
        duration_ms=12_000,
        hard_visual_cuts_ms=(3_280,),
        blink_windows_ms=((2_960, 3_000), (7_960, 8_080)),
        saccade_peaks_ms=(),
    )
    # 2820 ms must NOT snap onto 3000 ms (280 ms before hard cut 3280 ms)!
    assert snapped[1].start_ms == 2_820
    # 8000 ms (far from 3280 ms) DOES snap onto blink end 8080 ms!
    assert snapped[2].start_ms == 8_080

    # 2. _align_virtual_cuts_off_double_cut_zone snaps 3000 ms (280 ms before hard cut 3280 ms)
    #    directly onto 3280 ms, while preserving a genuine >420 ms virtual cut (2500 ms vs 3280 ms).
    crops_close = (
        LockedCropWindow(0, 3_000, 960, 420, 240, active_track_id=1),
        LockedCropWindow(3_000, 8_000, 500, 420, 240, active_track_id=2),
    )
    aligned_close = _align_virtual_cuts_off_double_cut_zone(
        crops_close, duration_ms=8_000, hard_visual_cuts_ms=(3_280,)
    )
    assert aligned_close[0].end_ms == 3_280
    assert aligned_close[1].start_ms == 3_280

    crops_far = (
        LockedCropWindow(0, 2_500, 960, 420, 240, active_track_id=1),
        LockedCropWindow(2_500, 8_000, 500, 420, 240, active_track_id=2),
    )
    aligned_far = _align_virtual_cuts_off_double_cut_zone(
        crops_far, duration_ms=8_000, hard_visual_cuts_ms=(3_280,)
    )
    assert aligned_far[0].end_ms == 2_500
    assert aligned_far[1].start_ms == 2_500
