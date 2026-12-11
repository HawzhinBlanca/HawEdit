"""Regression tests for all 33 delegated Open Code Review findings (OCR2, items 1-28)."""

from __future__ import annotations

import atexit
import hashlib
import importlib.util
import json
import stat
import subprocess
import sys
import threading
import types
import wave
import zipfile
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from hawedit.transcripts import Word

REPO_ROOT = Path(__file__).resolve().parents[1]
FONTS_DIR = REPO_ROOT / "assets" / "fonts"


def _write_silent_wav(path: Path, duration_s: float = 4.0, sr: int = 16_000) -> Path:
    n_samples = int(duration_s * sr)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(b"\x00\x00" * n_samples)
    return path


def _make_stub_clip(clip_id: str, media_sha256: str, words: tuple[Word, ...]) -> Any:
    from hawedit.boundary import Boundary
    from hawedit.clip import (
        Clip,
        ClipTranscript,
        DiscoveryPath,
        Editorial,
        Output,
        Provenance,
        Qc,
    )
    from hawedit.transcripts import AsrProvenance

    in_ms = words[0].start_ms
    out_ms = words[-1].end_ms
    return Clip(
        clip_id=clip_id,
        media_id="ocr2-src",
        media_sha256=media_sha256,
        in_ms=in_ms,
        out_ms=out_ms,
        discovery_path=DiscoveryPath.VERBAL,
        boundary=Boundary(in_ms, out_ms, in_ms, out_ms, None, None, True, 0.99),
        transcript=ClipTranscript(
            raw_ckb=" ".join(w.w for w in words),
            norm_ckb=" ".join(w.w for w in words),
            en_aux=None,
            words=words,
            asr=AsrProvenance(canonical="omniASR_LLM_7B_v2"),
        ),
        editorial=Editorial(
            hook_score=0.9,
            self_contained=True,
            meaning_fidelity=0.9,
            misleading_edit_risk=0.05,
            cultural_landing=0.9,
            narrative_role="complete",
            judge="gemini-4-carbon",
        ),
        qc=Qc(auto_pass=True),
        output=Output(
            title_ckb="تاقیکردنەوە",
            description_ckb="تاقیکردنەوە",
            crop_target="static_centre",
            caption_style="tiktok_skia",
            durations=(max(1_000, out_ms - in_ms),),
        ),
        provenance=Provenance.current(),
    )


def test_ocr2_01_web_director_model_local_vs_gemini() -> None:
    """Finding #1: local-omni allows Ollama ':' & single '/'; gemini keeps strict URL-segment."""
    from hawedit import web

    base: dict[str, Any] = {
        "schema": 1,
        "source_id": "a" * 32,
        "client_token": "tok_" + "a" * 16,
        "engine": "v8",
    }
    for ok_local in ("qwen3:8b", "qwen/qwen2.5-omni-7b", "org/model-v1.2:q4_k_m"):
        _, _, parsed = web._parse_v8_repurpose_payload(
            {**base, "director": "local-omni", "director_model": ok_local}
        )
        assert parsed["director_model"] == ok_local

    for bad_local in (
        "../etc/passwd",
        "a/../b",
        "a/b/c",
        "/leading",
        "trailing/",
        "qwen3:8b?key=leak",
        "qwen3:8b#frag",
        "qwen3\\bad",
        "qwen3 8b",
        "qwen3\n8b",
    ):
        with pytest.raises(ValueError, match="director_model"):
            web._parse_v8_repurpose_payload(
                {**base, "director": "local-omni", "director_model": bad_local}
            )

    for bad_gemini in ("qwen3:8b", "qwen/qwen2.5-omni-7b", "../../v1beta/files?k=1"):
        with pytest.raises(ValueError, match="director_model"):
            web._parse_v8_repurpose_payload(
                {
                    **base,
                    "director": "gemini",
                    "cloud_consent_token": base["client_token"],
                    "director_model": bad_gemini,
                }
            )


def test_ocr2_02_bom_audit_cli_rejects_string_bool_and_none_fields(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Finding #2: BOM CLI passes raw JSON types to BomAsset without bool()/str() coercion."""
    from hawedit.v8.__main__ import _run_bom_audit_cli

    base_asset: dict[str, Any] = {
        "name": "hawedit",
        "version": "1.0.0",
        "category": "code",
        "license_spdx": "Apache-2.0",
        "sha256": "a" * 64,
        "source_commit": "abc123",
        "training_data_cleared": True,
        "redistribution_profile": "redistributed-software",
    }

    bad_bool = tmp_path / "bad_bool.json"
    bad_bool.write_text(
        json.dumps({"assets": [{**base_asset, "training_data_cleared": "false"}]}),
        encoding="utf-8",
    )
    assert _run_bom_audit_cli(["--manifest", str(bad_bool)]) == 2
    assert "asset[0]" in capsys.readouterr().err

    bad_none = tmp_path / "bad_none.json"
    bad_none.write_text(
        json.dumps({"assets": [{**base_asset, "name": None}]}),
        encoding="utf-8",
    )
    assert _run_bom_audit_cli(["--manifest", str(bad_none)]) == 2
    assert "asset[0]" in capsys.readouterr().err


def test_ocr2_03_pace_viral_captions_backward_rescue_respects_hard_breaks() -> None:
    """Finding #3: 1-word flash-cue backward rescue respects hard_breaks_ms (incl. br==start)."""
    from hawedit.v8.tiktok_subs import pace_viral_captions

    words = (
        Word("سڵاو", 0, 450, 0.99),
        Word("هاوڕێیان", 460, 950, 0.99),
        Word("پێش", 1_000, 1_120, 0.99),  # 120 ms flash cue starting right on hard break 1000 ms
        Word("ئێستا", 1_130, 1_900, 0.99),
    )
    # Hard breaks at 1000 ms (before 'پێش') and 1125 ms (after 'پێش') trap 'پێش' in [1000, 1125].
    chunks = pace_viral_captions(words, duration_ms=2_000, hard_breaks_ms=(1_000, 1_125))
    flash = next(c for c in chunks if c.text.strip() == "پێش")
    assert flash.start_ms >= 1_000


def test_ocr2_04_word_boundary_surgeon_dispatches_language_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #4: _cure_local_story_boundaries_word_level uses EN/AR system prompt for en/ar."""
    from hawedit.v8 import story_editor as se_mod
    from hawedit.v8.lang_profile import get_language_profile
    from hawedit.v8.story_editor import MultiCutStoryRecipe, WordSpan

    seen_prompts: list[str] = []

    def _fake_llm(**kw: Any) -> tuple[dict[str, Any], str]:
        seen_prompts.append(str(kw["system_prompt"]))
        return ({"start_word_idx": 0, "end_word_idx": 29, "cold_open_start_idx": -1}, "raw")

    monkeypatch.setattr(se_mod, "_call_structured_llm", _fake_llm)
    words = tuple(Word(f"word{i}", i * 1_000, i * 1_000 + 800, 0.99) for i in range(30))
    recipe = MultiCutStoryRecipe(
        story_id="s-lang",
        hook_title_ckb="English story hook title",
        keep_spans=(WordSpan(0, 29, "payoff"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=8.0,
    )
    se_mod._cure_local_story_boundaries_word_level(
        words,
        recipe,
        min_duration_ms=24_000,
        max_duration_ms=55_000,
        model_id="qwen3:8b",
        base_url="http://127.0.0.1:11434/v1",
        transport=None,
        lang_profile=get_language_profile("en"),
    )
    se_mod._cure_local_story_boundaries_word_level(
        words,
        recipe,
        min_duration_ms=24_000,
        max_duration_ms=55_000,
        model_id="qwen3:8b",
        base_url="http://127.0.0.1:11434/v1",
        transport=None,
        lang_profile=get_language_profile("ckb"),
    )
    assert "Senior English Broadcast Story Surgeon" in seen_prompts[0]
    assert "Sorani" not in seen_prompts[0]
    assert seen_prompts[1] == se_mod._WORD_BOUNDARY_SURGEON_PROMPT


def test_ocr2_05_normalize_critique_word_repairs_split_siblings_and_merge_coerce() -> None:
    """Finding #5: critique edits on prior split siblings emit delete/replace/split cleanly."""
    from hawedit.v8.compiler import _normalize_critique_word_repairs
    from hawedit.v8.schema import DirectorScript, WordRepair

    eff = (Word("لەگەڵ", 0, 400, 0.99), Word("کوردستان", 420, 900, 0.99))
    prior = (
        Word("لە", 0, 200, 0.99),
        Word("گەڵ", 200, 400, 0.99),
        Word("کوردستان", 420, 900, 0.99),
    )
    prior_map = {0: (0, 1), 1: (2,)}

    # Delete 1 of 2 split siblings -> op="replace" with surviving sibling.
    sc_del1 = DirectorScript(
        clip_id="c1",
        hook_title_ckb="سڵاو کوردستان",
        word_repairs=(WordRepair(0, "لە", "", "drop", op="delete"),),
    )
    norm_del1 = _normalize_critique_word_repairs(
        sc_del1, effective_words=eff, prior_repaired_words=prior, prior_repair_idx_map=prior_map
    )
    assert norm_del1.word_repairs[0].op == "replace"
    assert norm_del1.word_repairs[0].repaired == "گەڵ"

    # Merge both split siblings back -> op="replace" (not invalid merge with end_word_index=None).
    sc_mrg = DirectorScript(
        clip_id="c1",
        hook_title_ckb="سڵاو کوردستان",
        word_repairs=(WordRepair(0, "لە گەڵ", "لەگەڵ", "rejoin", op="merge", end_word_index=1),),
    )
    norm_mrg = _normalize_critique_word_repairs(
        sc_mrg, effective_words=eff, prior_repaired_words=prior, prior_repair_idx_map=prior_map
    )
    assert norm_mrg.word_repairs[0].op == "replace"
    assert norm_mrg.word_repairs[0].repaired == "لەگەڵ"

    # Split 1 of 2 siblings into 2 -> 3 total tokens -> op="split".
    sc_spl = DirectorScript(
        clip_id="c1",
        hook_title_ckb="سڵاو کوردستان",
        word_repairs=(WordRepair(0, "لە", "بە د", "split", op="split"),),
    )
    norm_spl = _normalize_critique_word_repairs(
        sc_spl, effective_words=eff, prior_repaired_words=prior, prior_repair_idx_map=prior_map
    )
    assert norm_spl.word_repairs[0].op == "split"
    assert norm_spl.word_repairs[0].repaired == "بە د گەڵ"

    # Merge on 1-token origin (len(sibling_new) <= 1) coerces op="merge" -> op="replace".
    prior_two_same_orig = (
        Word("لە", 0, 180, 0.99),
        Word("گەڵ", 180, 400, 0.99),
        Word("کوردستان", 420, 900, 0.99),
    )
    sc_mrg_coerce = DirectorScript(
        clip_id="c1",
        hook_title_ckb="سڵاو کوردستان",
        word_repairs=(WordRepair(0, "لە گەڵ", "لەگەڵ", "rejoin", op="merge", end_word_index=1),),
    )
    norm_coerce = _normalize_critique_word_repairs(
        sc_mrg_coerce,
        effective_words=eff,
        prior_repaired_words=prior_two_same_orig,
        prior_repair_idx_map={0: (0,), 1: (2,)},
    )
    assert norm_coerce.word_repairs[0].op == "replace"
    assert norm_coerce.word_repairs[0].end_word_index is None
    assert norm_coerce.word_repairs[0].repaired == "لەگەڵ"


def test_ocr2_06_episode_sidecar_cleanup_and_quarantine_with_brackets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding #6: bracketed yt-dlp clip_ids use literal prefix matching instead of Path.glob."""
    from hawedit.v8 import episode as ep_mod
    from hawedit.v8.compiler import ReelQualityError
    from hawedit.v8.episode import V8EpisodeConfig, compile_v8_episode

    src = tmp_path / "Podcast [abc].mp4"
    src.write_bytes(b"mp4")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    # Unrelated file that glob("Podcast [abc].*") would wrongly match if '[' was treated as a class!
    unrelated = out_dir / "Podcast a-clip-01.v8.mp4"
    unrelated.write_bytes(b"keep-me")

    tx_path = tmp_path / "tx.words.json"
    words = [
        Word(f"وشە{i}." if i == 39 else f"وشە{i}", i * 500, i * 500 + 400, 0.99) for i in range(40)
    ]
    tx_path.write_text(
        json.dumps([{"w": w.w, "start_ms": w.start_ms, "end_ms": w.end_ms} for w in words]),
        encoding="utf-8",
    )

    def _failing_compiler(**kw: Any) -> Any:
        cid = kw["clip_id"]
        d: Path = kw["out_dir"]
        (d / f"{cid}.v8.mp4").write_bytes(b"bad")
        (d / f"{cid}.ar.srt").write_text("1\n", encoding="utf-8")
        raise ReelQualityError("grill_fail")

    monkeypatch.setattr(ep_mod, "probe_duration_ms", lambda *_a, **_kw: 20_000)
    ep_wav = _write_silent_wav(tmp_path / "ep.wav", duration_s=20.0)
    with pytest.raises(ReelQualityError, match="grill_fail"):
        compile_v8_episode(
            src,
            out_dir,
            transcript_path=tx_path,
            audio_wav_path=ep_wav,
            sentence_ranges=((0,),),
            config=V8EpisodeConfig(
                director="offline",
                story_mode="legacy",
                max_clips=1,
                overgenerate_candidates=False,
            ),
            clip_compiler=_failing_compiler,
        )
    # Bracketed clip sidecars were cleaned up, while unrelated file was NOT touched!
    assert unrelated.is_file()
    assert not any(p.name.startswith("Podcast [abc]") for p in out_dir.iterdir())


def test_ocr2_07_non_ckb_preserves_editorial_polish_insight_interrupts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding #7: ar/en clips retain V15 editorial polish insight_interrupts."""
    from hawedit.v8 import compiler as compiler_mod
    from hawedit.v8 import editorial_polish as ep_polish_mod
    from hawedit.v8.compiler import V8CompileConfig, compile_v8_clip
    from hawedit.v8.editorial_polish import EditorialPolishResult
    from hawedit.v8.schema import CaptionBeat, DirectorScript, VisualInterrupt

    src = tmp_path / "en_src.mp4"
    src.write_bytes(b"src")
    wav = _write_silent_wav(tmp_path / "en.wav", duration_s=4.0)
    en_words = (
        Word("Today", 0, 500, 0.99),
        Word("we", 550, 900, 0.99),
        Word("measure", 950, 1_500, 0.99),
        Word("real", 1_550, 2_000, 0.99),
        Word("growth", 2_050, 2_600, 0.99),
        Word("fast.", 2_650, 3_500, 0.99),
    )
    en_card = VisualInterrupt(
        start_ms=1_500,
        end_ms=3_000,
        text_ckb="Key Growth | Real numbers matter",
        position="upper_left",
    )

    prep = compiler_mod._PreparedTimeline(
        source_width=1920,
        source_height=1080,
        source_fps=25.0,
        effective_duration_ms=4_000,
        effective_words=en_words,
        raw_shot_cuts_ms=(),
        effective_shot_cuts_ms=(),
        effective_jump_cuts_ms=(),
        silence_plan=None,
        assembly_spans=None,
        clip_wav_path=wav,
        proxy_mp4_path=tmp_path / "missing_proxy.mp4",
        director_proxy_mp4=None,
    )
    monkeypatch.setattr(compiler_mod, "_prepare_real_timeline", lambda **_kw: prep)
    monkeypatch.setattr(
        ep_polish_mod,
        "polish_clip_editorial_ckb",
        lambda *_a, **_kw: EditorialPolishResult(
            hook_title_ckb="Why real growth scales fast!",
            word_repairs=(),
            insight_interrupts=(en_card,),
            visual_cues=(),
        ),
    )
    monkeypatch.setattr(
        compiler_mod.DefaultV8ActiveSpeakerTracker,
        "plan_locked_crops",
        lambda *_a, **_kw: (),
    )
    monkeypatch.setattr(
        "hawedit.v8.director.LocalOmniDirector.direct_clip",
        lambda *_a, **_kw: DirectorScript(
            clip_id="en-cards",
            hook_title_ckb="Why real growth scales fast!",
            caption_beats=(
                CaptionBeat(word_indices=(0, 1)),
                CaptionBeat(word_indices=(2, 3)),
                CaptionBeat(word_indices=(4, 5)),
            ),
        ),
    )
    monkeypatch.setattr(
        compiler_mod.DefaultV8ClipRenderer,
        "render_clip_media",
        lambda _self, **kw: (kw["output_mp4"].write_bytes(b"mp4"), kw["output_mp4"])[1],
    )
    monkeypatch.setattr(
        compiler_mod.DefaultV8SubtitleRenderer,
        "render_subtitles",
        lambda _self, **kw: compiler_mod.SubtitleArtifact(
            engine="libass", ass_path=tmp_path / "s.ass", chunk_count=2
        ),
    )
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_kw: types.SimpleNamespace(
            protected_regions=(),
            reaction_spans=(),
            to_dict=lambda: {"protected_regions": [], "reaction_spans": [], "backends_used": []},
        ),
    )

    res = compile_v8_clip(
        source_mp4=src,
        clip_id="en-cards",
        clip_in_ms=0,
        clip_out_ms=4_000,
        words=en_words,
        out_dir=tmp_path / "out",
        config=V8CompileConfig(
            director_backend="local-omni",
            language="en",
            show_cards=True,
            enable_broll=False,
            enable_audio_proofread=False,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
            enable_asd=False,
            sub_engine="libass",
        ),
    )
    assert any(vi.text_ckb == en_card.text_ckb for vi in res.script.visual_interrupts)


def test_ocr2_08_stutter_dedup_exact_index_map_with_shared_start_ms() -> None:
    """Finding #8: dedup_proclitic_stutter_words_with_index_map handles shared start_ms exactly."""
    from hawedit.v8.tiktok_subs import dedup_proclitic_stutter_words_with_index_map

    # Words 0 and 1 share start_ms=100 (e.g. 1 ms op="split" tokens), followed by proclitic stutter.
    words = (
        Word("ئەو", 100, 101, 0.99),
        Word("کاتە", 100, 102, 0.99),
        Word("لە", 120, 200, 0.99),
        Word("لە", 220, 310, 0.99),
        Word("هەولێر", 340, 600, 0.99),
    )
    deduped, idx_map = dedup_proclitic_stutter_words_with_index_map(words)
    assert [w.w for w in deduped] == ["ئەو", "کاتە", "لە", "هەولێر"]
    assert idx_map == {0: (0,), 1: (1,), 2: (2,), 3: (2,), 4: (3,)}


def test_ocr2_09_render_eof_cap_assembly_silence_single_and_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding #9: render EOF cap branches on assembly/silence/single and bounds <= max(3*f,150)."""
    import hawedit.ingest as ingest_mod
    import hawedit.render as render_mod
    from hawedit.assembly import AssemblySpan
    from hawedit.render import Encoder, RenderError, render_clip
    from hawedit.sentences import Sentence
    from hawedit.silence import SilencePlan

    src_mp4 = tmp_path / "src.mp4"
    src_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    ass_path = tmp_path / "s.ass"
    ass_path.write_text("[Script Info]\n", encoding="utf-8")
    ov_mov = tmp_path / "ov.mov"
    ov_mov.write_bytes(b"ov")
    src_sha = hashlib.sha256(src_mp4.read_bytes()).hexdigest()
    clip = _make_stub_clip(
        "eof-sil",
        src_sha,
        (Word("سڵاو", 0, 2_000, 0.99), Word("کوردستان.", 2_500, 4_162, 0.99)),
    )

    def _fake_encode(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[Any]:
        if "-version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="ffmpeg version 8.1.1\n", stderr="")
        if "-buildconf" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="--enable-libass --enable-libharfbuzz\n", stderr=""
            )
        Path(cmd[-1]).write_bytes(b"\x00\x00\x00\x18ftypmp42out")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    state = {"fmt": "3.662000", "src_v": "4.120000", "out_v": "3.620000"}

    def _fake_probe(
        path: Path, entry: str, _ffmpeg: Path | None = None, *, video_only: bool = False
    ) -> str:
        if entry == "format=duration":
            return "4.162000" if path == src_mp4 else state["fmt"]
        if entry == "stream=duration" and video_only:
            return state["src_v"] if path == src_mp4 else state["out_v"]
        return "25/1"

    monkeypatch.setattr(render_mod, "assert_rtl_stack", lambda *_a, **_kw: None)
    monkeypatch.setattr(render_mod, "linked_libraries", lambda *_a, **_kw: frozenset())
    monkeypatch.setattr(render_mod, "encoder_available", lambda *_a, **_kw: True)
    monkeypatch.setattr(render_mod, "frame_duration_ms", lambda *_a, **_kw: 40)
    monkeypatch.setattr(ingest_mod, "probe_stream", _fake_probe)
    monkeypatch.setattr(render_mod, "probe_stream", _fake_probe)
    monkeypatch.setattr("hawedit.render.subprocess.run", _fake_encode)

    # 1. SilencePlan branch: retained intervals end at 4162 while src video ends at 4120 (-42 ms).
    sil = SilencePlan(
        clip_in_ms=0,
        clip_out_ms=4_162,
        threshold_ms=300,
        target_gap_ms=100,
        retained_intervals_ms=((0, 2_000), (2_500, 4_162)),
        removed_intervals_ms=((2_000, 2_500),),
        total_removed_ms=500,
    )
    render_clip(
        clip,
        src_mp4,
        ass_path,
        FONTS_DIR,
        tmp_path / "sil_out.mp4",
        1920,
        1080,
        encoder=Encoder.X264,
        ffmpeg=Path("ffmpeg"),
        fps=25.0,
        deliverable=False,
        for_review=True,
        subtitle_overlay_path=ov_mov,
        silence_plan=sil,
        hwdecode="off",
    )

    # 2. AssemblySpans branch: bounded 42 ms overhang passes.
    state["fmt"] = "4.162000"
    state["out_v"] = "4.120000"
    spans = (
        AssemblySpan(0, 0, 2_000, 2_000, (Sentence((Word("سڵاو", 0, 1_900, 0.99),), True),)),
        AssemblySpan(
            1, 2_000, 4_162, 2_162, (Sentence((Word("کوردستان.", 2_100, 4_100, 0.99),), True),)
        ),
    )
    render_clip(
        clip,
        src_mp4,
        ass_path,
        FONTS_DIR,
        tmp_path / "asm_out.mp4",
        1920,
        1080,
        encoder=Encoder.X264,
        ffmpeg=Path("ffmpeg"),
        fps=25.0,
        deliverable=False,
        for_review=True,
        subtitle_overlay_path=ov_mov,
        assembly_spans=spans,
        hwdecode="off",
    )

    # 3. Excessive source-EOF shortfall (> max(3*frame_ms, 150) = 150 ms) is NOT excused!
    state["src_v"] = "3.500000"
    state["out_v"] = "3.500000"
    with pytest.raises(RenderError, match="encoded video stream is 3500 ms, shorter than"):
        render_clip(
            clip,
            src_mp4,
            ass_path,
            FONTS_DIR,
            tmp_path / "excess_out.mp4",
            1920,
            1080,
            encoder=Encoder.X264,
            ffmpeg=Path("ffmpeg"),
            fps=25.0,
            deliverable=False,
            for_review=True,
            subtitle_overlay_path=ov_mov,
            hwdecode="off",
        )


def test_ocr2_10_overlay_card_solver_occupied_hazards_and_box_intersection() -> None:
    """Finding #10: occupied hazards run before mirror preference & check box intersection."""
    from hawedit.v8.compiler import LockedCropWindow
    from hawedit.v8.schema import VisualInterrupt
    from hawedit.visual_saliency import solve_overlay_card_placements

    # Face shifted slightly left so prefer_upper_right=True; two overlapping upper_right cards.
    crops = (LockedCropWindow(0, 10_000, 300, 620, 180, active_track_id=1),)
    c1 = VisualInterrupt(3_000, 6_000, "تێبینی | یەکەم", position="upper_right")
    c2 = VisualInterrupt(3_200, 6_200, "تێبینی | دووەم", position="upper_right")
    placed, _ = solve_overlay_card_placements(
        (c1, c2),
        (),
        locked_crops=crops,
        source_width=1920,
        source_height=1080,
        canvas_width=1080,
        canvas_height=1920,
    )
    assert len(placed) == 2
    assert placed[0].position == "upper_right"
    # Second card MUST move to upper_left (not dropped or stacked), because upper_right_hazards
    # was populated BEFORE the `if prefer_upper_right and not upper_right_hazards` check!
    assert placed[1].position == "upper_left"

    # Geometric box intersection: top overlaps upper_left/upper_right horizontally & vertically.
    c_top = VisualInterrupt(3_000, 6_000, "سەرەکی | بابەتی یەکەم", position="top")
    c_ul = VisualInterrupt(3_200, 6_200, "تێبینی | دووەم", position="upper_left")
    placed_geo, _ = solve_overlay_card_placements(
        (c_top, c_ul),
        (),
        canvas_width=1080,
        canvas_height=1920,
    )
    assert placed_geo[0].position == "top"
    assert placed_geo[1].position not in ("top", "upper_left", "upper_right")


def test_ocr2_11_editorial_polish_hook_auto_lang_and_en_from_to_arc() -> None:
    """Finding #11: auto-language hook scoring & English 'from <X> to <Y>' arc exemption."""
    from hawedit.v8.editorial_polish import (
        _hook_strength_score,
        is_echo_or_weak_hook,
        should_keep_semantic_hook,
    )

    assert is_echo_or_weak_hook("From zero to billion dollar AI!", (), language="en") == (
        False,
        "",
    )
    bad_frag, reason = is_echo_or_weak_hook("From the beginning", (), language="en")
    assert bad_frag and reason == "weak_fragment_start:from"
    # Auto language scoring matches explicit language="en" on English hooks.
    en_hook = "Why does AI outperform humans by 10x?"
    assert _hook_strength_score(en_hook, language="auto") == _hook_strength_score(
        en_hook, language="en"
    )
    assert should_keep_semantic_hook(
        "From zero to billion dollar AI!",
        "AI grows fast",
        ("Welcome", "back", "everyone"),
        language="auto",
    )


def test_ocr2_12_http_transport_blocks_trailing_dot_and_subdomain_localhost() -> None:
    """Finding #12: localhost. and *.localhost are blocked from SSRF bypass."""
    from hawedit.http_transport import _is_disallowed_ip_host, validate_local_endpoint_url

    assert _is_disallowed_ip_host("localhost.") is True
    assert _is_disallowed_ip_host("evil.localhost") is True
    assert validate_local_endpoint_url("http://localhost:8000") == "http://localhost:8000"
    for bad in ("https://localhost.:8000", "https://api.localhost:8000", "http://localhost.:8000"):
        with pytest.raises(ValueError):
            validate_local_endpoint_url(bad)


def test_ocr2_13_broll_wikimedia_toctou_excluded_primary_reroutes_suffixed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding #13: TOCTOU excluded primary slot switches to suffixed key without overwriting."""
    from hawedit.v8 import broll as broll_mod
    from hawedit.v8.broll import (
        BRollAsset,
        _promote_verified_wikimedia_candidate,
        _search_wikimedia_candidates,
    )

    cache = tmp_path / "cache"
    cache.mkdir()
    cand = tmp_path / "cand.jpg"
    cand.write_bytes(b"\xff\xd8\xff\xe0" + b"B" * 5000)

    # Simulate another worker populating primary wm_k1.jpg between pre-check and lock entry.
    primary = cache / "wm_k1.jpg"
    primary_bytes = b"\xff\xd8\xff\xe0" + b"A" * 5000
    orig_find = broll_mod._find_cached_wikimedia
    calls = {"n": 0}

    primary_sha = hashlib.sha256(primary_bytes).hexdigest()

    def _toctou_find(d: Path, k: str) -> Path | None:
        calls["n"] += 1
        if calls["n"] == 1 and k == "k1":
            return None  # pre-lock check sees empty
        if calls["n"] == 2 and k == "k1" and not primary.exists():
            primary.write_bytes(primary_bytes)  # concurrent writer populated primary!
            primary.with_name(f"{primary.name}.provenance.json").write_text(
                json.dumps({"provider": "wikimedia_commons", "sha256": primary_sha}),
                encoding="utf-8",
            )
        return orig_find(d, k)

    excluded_id = primary_sha

    monkeypatch.setattr(broll_mod, "_find_cached_wikimedia", _toctou_find)
    promoted = _promote_verified_wikimedia_candidate(
        BRollAsset(cand, "wikimedia_commons", "CC-BY", "city", 0.8, False),
        cache_dir=cache,
        key="k1",
        exclude_asset_ids={excluded_id},
    )
    assert promoted.path != primary
    assert promoted.path.name.startswith("wm_k1_")
    assert primary.read_bytes() == primary_bytes  # untouched!

    # Same TOCTOU check in _search_wikimedia_candidates(promote_first=True).
    cache2 = tmp_path / "cache2"
    cache2.mkdir()
    key2 = broll_mod._cache_key("wikimedia", "modern skyline", "broll_pip")
    primary2 = cache2 / f"wm_{key2}.jpg"
    calls2 = {"n": 0}

    def _toctou_find2(d: Path, k: str) -> Path | None:
        calls2["n"] += 1
        if calls2["n"] == 1 and k == key2:
            return None
        if calls2["n"] == 2 and k == key2 and not primary2.exists():
            primary2.write_bytes(primary_bytes)
            primary2.with_name(f"{primary2.name}.provenance.json").write_text(
                json.dumps({"provider": "wikimedia_commons", "sha256": primary_sha}),
                encoding="utf-8",
            )
        return orig_find(d, k)

    monkeypatch.setattr(broll_mod, "_find_cached_wikimedia", _toctou_find2)
    img_bytes = b"\xff\xd8\xff\xe0" + b"C" * 5000

    def _fake_tx(url: str, _body: Any, _hdrs: Any) -> tuple[int, bytes]:
        if "api.php" in url:
            payload = {
                "query": {
                    "pages": {
                        "1": {
                            "title": "File:Modern_Skyline.jpg",
                            "imageinfo": [
                                {
                                    "mime": "image/jpeg",
                                    "width": 1280,
                                    "height": 720,
                                    "url": "https://upload.wikimedia.org/wikipedia/commons/a/ab/Modern_Skyline.jpg",
                                    "extmetadata": {"LicenseShortName": {"value": "CC-BY-4.0"}},
                                }
                            ],
                        }
                    }
                }
            }
            return 200, json.dumps(payload).encode("utf-8")
        return 200, img_bytes

    found = _search_wikimedia_candidates(
        "modern skyline",
        cache2,
        promote_first=True,
        transport=_fake_tx,
        exclude_asset_ids={excluded_id},
    )
    assert len(found) == 1
    assert found[0].path != primary2
    assert found[0].path.name.startswith(f"wm_{key2}_")
    assert primary2.read_bytes() == primary_bytes


def test_ocr2_14_nle_export_caller_jl_override_ignores_metadata_splits(tmp_path: Path) -> None:
    """Finding #14: caller jl_cut_offsets_ms splits from seam_cuts_ms without stale cuts."""
    from hawedit.v8.nle_export import NLEJLCutOffset, export_nle_project

    mp4 = tmp_path / "c1.v8.mp4"
    mp4.write_bytes(b"mp4")
    (tmp_path / "c1.words.json").write_text(
        json.dumps(
            {
                "clip_id": "c1",
                "duration_ms": 10_000,
                "fps": 25.0,
                "width": 1080,
                "height": 1920,
                "seam_cuts_ms": [],
                "nle_jl_cut_offsets_ms": [{"cut_ms": 3_000, "offset_ms": -300}],
                "words": [{"idx": 0, "w": "سڵاو", "start_ms": 0, "end_ms": 9_000}],
            }
        ),
        encoding="utf-8",
    )
    res = export_nle_project(
        mp4,
        fmt="capcut",
        out_dir=tmp_path / "out",
        jl_cut_offsets_ms=(NLEJLCutOffset(cut_ms=7_000, offset_ms=400),),
    )
    with zipfile.ZipFile(res.output_path, "r") as zf:
        draft = json.loads(zf.read("draft_content.json").decode("utf-8"))
    vid_track = next(t for t in draft["tracks"] if t["type"] == "video")
    starts = [int(seg["target_timerange"]["start"]) // 1_000 for seg in vid_track["segments"]]
    # Must split ONLY at caller's 7000 ms, NOT at metadata's stale 3000 ms!
    assert starts == [0, 7_000]


def test_ocr2_15_qwen_multilingual_asr_rejects_negative_and_reversed_timestamps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding #15: Qwen3MultilingualAsrBackend fails-stop on negative/reversed timestamps."""
    import hawedit.asr as asr_mod

    wav = tmp_path / "seg.wav"
    wav.write_bytes(b"wav")
    qwen_dir = tmp_path / "qwen_model"
    qwen_dir.mkdir()
    backend = asr_mod.Qwen3MultilingualAsrBackend(qwen_dir, language="eng_Latn")
    monkeypatch.setattr(asr_mod, "resolve_non_kurdish_asr", lambda *_a, **_kw: None)
    monkeypatch.setattr(asr_mod, "assert_qwen_runtime", lambda: None)
    monkeypatch.setattr(backend, "_load", lambda: object())

    for bad_words in (
        [{"word": "hi", "start": -0.1, "end": 0.3}],
        [{"word": "hi", "start": 0.5, "end": 0.2}],
    ):
        monkeypatch.setattr(
            asr_mod,
            "transcribe_qwen_completed",
            lambda _m, _a, _bw=bad_words: [types.SimpleNamespace(text="hi", words=_bw)],
        )
        monkeypatch.setattr(asr_mod, "_qwen_audio_input", lambda _p: "audio")
        with pytest.raises(RuntimeError, match="negative/reversed"):
            backend.transcribe_segment(wav, duration_s=1.0)


def test_ocr2_16_asr_worker_catches_stock_ckb_backend_language_mismatch(tmp_path: Path) -> None:
    """Finding #16: omitted language (stock ckb_Arab) still catches backend language mismatch."""
    from hawedit.asr_worker import _infer_request

    audio = tmp_path / "a.wav"
    audio.write_bytes(b"wav")
    req = tmp_path / "req.json"
    req.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "media_id": "stock-ckb",
                "validate_hard_segments": False,
                "segments": [{"path": "a.wav", "start_ms": 0, "end_ms": 1_000, "duration_s": 1.0}],
            }
        ),
        encoding="utf-8",
    )

    class _WrongLangBackend:
        language = "eng_Latn"
        adapter_name = None

    with pytest.raises(ValueError, match="differs from supplied backend language"):
        _infer_request(req, backend=_WrongLangBackend(), validator=None)  # type: ignore[arg-type]


def test_ocr2_17_workflow_recovery_rejects_nan_json_and_step_name_mismatch(
    tmp_path: Path,
) -> None:
    """Finding #17: workflow_recovery rejects NaN/Infinity JSON & step_name mismatches."""
    from hawedit.workflow_recovery import (
        VisualWorkflowRecoveryManager,
        WorkflowRecoveryError,
        migrate_checkpoint_schema,
    )

    cp_file = tmp_path / "checkpoints_run1.json"
    cp_file.write_text('{"schema_version": 2, "checkpoints": {"s": NaN}}', encoding="utf-8")
    with pytest.raises(WorkflowRecoveryError, match="Corrupt checkpoint JSON"):
        VisualWorkflowRecoveryManager(tmp_path, "run1")

    rb_dir = tmp_path / "rb"
    rb_dir.mkdir()
    (rb_dir / "retry_budgets_run2.json").write_text('{"b": Infinity}', encoding="utf-8")
    with pytest.raises(WorkflowRecoveryError, match="Corrupt retry budget JSON"):
        VisualWorkflowRecoveryManager(rb_dir, "run2")

    with pytest.raises(WorkflowRecoveryError, match="does not match embedded step_name"):
        migrate_checkpoint_schema(
            {"stage_a": {"step_name": "stage_b", "status": "completed"}}, target_version=2
        )


def test_ocr2_18_durable_cli_rejects_whitespace_run_id_both_forms(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Finding #18: durable CLI rejects empty/whitespace --run-id in both forms with rc=2."""
    from hawedit.durable import main as durable_main

    assert durable_main(["--run-id", "   ", "video.mp4"]) == 2
    assert "--run-id requires a value" in capsys.readouterr().err
    assert durable_main(["--run-id=   ", "video.mp4"]) == 2
    assert "--run-id requires a value" in capsys.readouterr().err


def test_ocr2_19_and_20_and_21_and_27_compiler_beats_clean_base_broll_and_ar_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Findings #19, #20, #21, #27: beat remap, clean-base guard, B-roll release, ar hook."""
    from hawedit.render import BRollItem
    from hawedit.v8 import compiler as compiler_mod
    from hawedit.v8.broll import broll_asset_id
    from hawedit.v8.compiler import (
        V8CompileConfig,
        V8CompileError,
        compile_v8_clip,
    )
    from hawedit.v8.director import DirectorUnavailable
    from hawedit.v8.schema import (
        CaptionBeat,
        CritiqueVerdict,
        DirectorScript,
        VisualInterrupt,
        WordRepair,
    )
    from hawedit.v8.story_editor import VisualCue

    # Finding #19: Critique patches BOTH word_repairs (delete) and caption_beats in prior coords.
    words4 = (
        Word("سڵاو", 0, 400, 0.99),
        Word("لەگەڵ", 450, 900, 0.99),
        Word("هەولێر", 950, 1_400, 0.99),
        Word("کوردستان", 1_450, 2_000, 0.99),
    )

    class _Dir19:
        def __init__(self) -> None:
            self.calls = 0

        def direct_clip(self, **_kw: Any) -> DirectorScript:
            return DirectorScript(
                clip_id="c19",
                hook_title_ckb="سڵاو کوردستان",
                word_repairs=(WordRepair(1, "لەگەڵ", "لە گەڵ", "split", op="split"),),
                caption_beats=(
                    CaptionBeat(word_indices=(0, 1)),
                    CaptionBeat(word_indices=(2, 3)),
                ),
            )

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            self.calls += 1
            if self.calls == 1:
                # Prior repaired words are 5 tokens: 0:سڵاو, 1:لە, 2:گەڵ, 3:هەولێر, 4:کوردستان.
                # Delete index 3 ('هەولێر') AND patch caption_beats in prior coords (0..4)!
                return CritiqueVerdict(
                    approved=False,
                    score=0.5,
                    issues=("drop filler",),
                    patch={
                        "word_repairs": [
                            {
                                "word_index": 1,
                                "original": "لەگەڵ",
                                "repaired": "لە گەڵ",
                                "reason": "split",
                                "op": "split",
                            },
                            {
                                "word_index": 3,
                                "original": "هەولێر",
                                "repaired": "",
                                "reason": "drop",
                                "op": "delete",
                            },
                        ],
                        "caption_beats": [
                            {"word_indices": [0, 1, 2]},
                            {"word_indices": [3, 4]},
                        ],
                    },
                )
            return CritiqueVerdict(approved=True, score=0.95, issues=(), patch={})

    class _Sub19:
        def render_subtitles(self, **kw: Any) -> compiler_mod.SubtitleArtifact:
            return compiler_mod.SubtitleArtifact(
                engine="libass", ass_path=tmp_path / "c19.ass", chunk_count=len(kw["words"])
            )

    class _Rnd19:
        def render_clip_media(self, **kw: Any) -> Path:
            out_p: Path = kw["output_mp4"]
            out_p.write_bytes(b"mp4")
            return out_p

    src19 = tmp_path / "src19.mp4"
    src19.write_bytes(b"src19")
    res19 = compile_v8_clip(
        source_mp4=src19,
        clip_id="c19",
        clip_in_ms=0,
        clip_out_ms=2_500,
        words=words4,
        out_dir=tmp_path / "out19",
        config=V8CompileConfig(
            director_backend="offline",
            enable_critique=True,
            enable_grill=False,
            enable_broll=False,
            sub_engine="libass",
        ),
        director=_Dir19(),
        subtitle_renderer=_Sub19(),
        clip_renderer=_Rnd19(),
    )
    # New repaired has 4 tokens (0:سڵاو, 1:لە, 2:گەڵ, 3:کوردستان); beat [3, 4] remapped to [3]!
    assert [w.w for w in res19.repaired_words] == ["سڵاو", "لە", "گەڵ", "کوردستان"]
    assert res19.script.caption_beats == (
        CaptionBeat(word_indices=(0, 1, 2)),
        CaptionBeat(word_indices=(3,)),
    )

    # Finding #20: Critique changing card start_ms invalidates clean-base reuse.
    clean_base = tmp_path / "out20" / "c20.v8.clean.mp4"
    (tmp_path / "out20").mkdir()
    clean_base.write_bytes(b"clean-base")
    ov_mov = tmp_path / "out20" / "c20.v8.overlay.mov"
    ov_mov.write_bytes(b"ov")
    composite_calls = {"n": 0}
    full_render_calls = {"n": 0}

    prep20 = compiler_mod._PreparedTimeline(
        source_width=1920,
        source_height=1080,
        source_fps=25.0,
        effective_duration_ms=4_000,
        effective_words=words4,
        raw_shot_cuts_ms=(),
        effective_shot_cuts_ms=(),
        effective_jump_cuts_ms=(),
        silence_plan=None,
        assembly_spans=None,
        clip_wav_path=_write_silent_wav(tmp_path / "c20.wav", duration_s=4.0),
        proxy_mp4_path=tmp_path / "missing20.mp4",
        director_proxy_mp4=None,
    )
    monkeypatch.setattr(compiler_mod, "_prepare_real_timeline", lambda **_kw: prep20)
    monkeypatch.setattr(
        compiler_mod.DefaultV8ActiveSpeakerTracker, "plan_locked_crops", lambda *_a, **_kw: ()
    )
    monkeypatch.setattr(
        compiler_mod.DefaultV8SubtitleRenderer,
        "render_subtitles",
        lambda _self, **kw: compiler_mod.SubtitleArtifact(
            engine="skia", ass_path=tmp_path / "c20.ass", overlay_path=ov_mov, chunk_count=2
        ),
    )

    def _fake_render_media(_self: Any, **kw: Any) -> Path:
        full_render_calls["n"] += 1
        out_p: Path = kw["output_mp4"]
        out_p.write_bytes(b"rendered")
        clean_base.write_bytes(b"clean-base")
        return out_p

    clean_base_renders = {"n": 0}

    def _fake_render_clean_base(_self: Any, **kw: Any) -> Path:
        clean_base_renders["n"] += 1
        base_p: Path = kw["clean_base_mp4"]
        base_p.write_bytes(b"clean-base")
        return base_p

    def _fake_composite(_base: Path, _ov: Path, out_mp4: Path, **_kw: Any) -> Path:
        composite_calls["n"] += 1
        out_mp4.write_bytes(b"composited")
        return out_mp4

    monkeypatch.setattr(
        compiler_mod.DefaultV8ClipRenderer, "render_clean_base_media", _fake_render_clean_base
    )
    monkeypatch.setattr(compiler_mod.DefaultV8ClipRenderer, "render_clip_media", _fake_render_media)
    monkeypatch.setattr(compiler_mod, "composite_subtitle_overlay_onto_clean_base", _fake_composite)
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_kw: types.SimpleNamespace(
            protected_regions=(),
            reaction_spans=(),
            to_dict=lambda: {"protected_regions": [], "reaction_spans": [], "backends_used": []},
        ),
    )

    class _Dir20:
        def __init__(self) -> None:
            self.n = 0

        def direct_clip(self, **_kw: Any) -> DirectorScript:
            return DirectorScript(
                clip_id="c20",
                hook_title_ckb="سڵاو کوردستان",
                visual_interrupts=(
                    VisualInterrupt(1_000, 2_000, "تێبینی | سڵاو", position="upper_left"),
                ),
            )

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            self.n += 1
            if self.n == 1:
                return CritiqueVerdict(
                    approved=False,
                    score=0.6,
                    issues=("shift card",),
                    patch={
                        "visual_interrupts": [
                            {
                                "start_ms": 1_500,
                                "end_ms": 2_500,
                                "text_ckb": "تێبینی | سڵاو",
                                "position": "upper_left",
                            }
                        ]
                    },
                )
            return CritiqueVerdict(approved=True, score=0.95, issues=(), patch={})

    src20 = tmp_path / "src20.mp4"
    src20.write_bytes(b"src")
    compile_v8_clip(
        source_mp4=src20,
        clip_id="c20",
        clip_in_ms=0,
        clip_out_ms=4_000,
        words=words4,
        out_dir=tmp_path / "out20",
        config=V8CompileConfig(
            director_backend="offline",
            show_cards=True,
            keep_clean_base=True,
            enable_critique=True,
            enable_grill=False,
            enable_broll=False,
            enable_audio_proofread=False,
            enable_local_vlm=False,
            enable_asd=False,
            sub_engine="skia",
        ),
        director=_Dir20(),
    )
    assert clean_base_renders["n"] == 2
    assert composite_calls["n"] == 2

    # Finding #21: failed compile releases claimed IDs from _shared_used_broll_ids!
    broll_img = tmp_path / "clip_broll.jpg"
    broll_img.write_bytes(b"\xff\xd8\xff\xe0" + b"Z" * 100)
    broll_id = broll_asset_id(broll_img)
    shared_ids: set[str] = set()
    shared_lock = threading.Lock()
    monkeypatch.setattr(
        compiler_mod,
        "resolve_visual_cues_to_broll",
        lambda *_a, **_kw: (
            (BRollItem(path=broll_img, start_ms=1_500, duration_ms=1_500, position="fullscreen"),),
            (),
        ),
    )

    class _FailDir:
        def direct_clip(self, **_kw: Any) -> DirectorScript:
            raise DirectorUnavailable("boom")

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            raise AssertionError("unused")

    with pytest.raises(V8CompileError, match="V8 director failed"):
        compile_v8_clip(
            source_mp4=src20,
            clip_id="c21",
            clip_in_ms=0,
            clip_out_ms=4_000,
            words=words4,
            out_dir=tmp_path / "out21",
            config=V8CompileConfig(
                director_backend="offline",
                enable_broll=True,
                enable_critique=False,
                enable_grill=False,
                enable_audio_proofread=False,
                enable_local_vlm=False,
                enable_asd=False,
                auto_match_broll_lut=False,
                sub_engine="libass",
                _shared_used_broll_ids=shared_ids,
                _shared_used_broll_lock=shared_lock,
            ),
            director=_FailDir(),
            semantic_visual_cues=(
                VisualCue(
                    anchor_word_idx=1,
                    duration_ms=1_500,
                    query_en="city",
                    layout="broll_fullscreen",
                ),
            ),
            semantic_word_idx_to_ms={1: 1_500},
        )
    assert broll_id not in shared_ids

    # Finding #27: Arabic clip with English-only wrong-script hook falls back to Arabic words!
    ar_words = (
        Word("اليوم", 0, 500, 0.99),
        Word("نتحدث", 550, 1_000, 0.99),
        Word("عن", 1_050, 1_400, 0.99),
        Word("الذكاء", 1_450, 2_000, 0.99),
        Word("الاصطناعي", 2_050, 2_700, 0.99),
    )
    prep_ar = compiler_mod._PreparedTimeline(
        source_width=1920,
        source_height=1080,
        source_fps=25.0,
        effective_duration_ms=3_000,
        effective_words=ar_words,
        raw_shot_cuts_ms=(),
        effective_shot_cuts_ms=(),
        effective_jump_cuts_ms=(),
        silence_plan=None,
        assembly_spans=None,
        clip_wav_path=_write_silent_wav(tmp_path / "ar.wav", duration_s=3.0),
        proxy_mp4_path=tmp_path / "missing_ar.mp4",
        director_proxy_mp4=None,
    )
    monkeypatch.setattr(compiler_mod, "_prepare_real_timeline", lambda **_kw: prep_ar)
    monkeypatch.setattr(
        "hawedit.v8.director.OfflineRestrainedDirector.direct_clip",
        lambda *_a, **_kw: DirectorScript(
            clip_id="ar27",
            hook_title_ckb="Wrong English Script Hook",
            caption_beats=(CaptionBeat(word_indices=(0, 1, 2)), CaptionBeat(word_indices=(3, 4))),
        ),
    )
    res_ar = compile_v8_clip(
        source_mp4=src20,
        clip_id="ar27",
        clip_in_ms=0,
        clip_out_ms=3_000,
        words=ar_words,
        out_dir=tmp_path / "out27",
        config=V8CompileConfig(
            director_backend="offline",
            language="ar",
            show_hook_banner=True,
            show_cards=False,
            enable_broll=False,
            enable_audio_proofread=False,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
            enable_asd=False,
            sub_engine="libass",
        ),
    )
    assert "الذكاء" in res_ar.script.hook_title_ckb
    assert "English" not in res_ar.script.hook_title_ckb


def test_ocr2_22_audio_craft_even_downsample_nyquist_amplitude() -> None:
    """Finding #22: even-length downsampling doubles Nyquist real bin to preserve unity gain."""
    from hawedit.audio_craft import _resample_1d_bandlimited

    n_in, n_out = 16, 8
    # Cosine at target Nyquist (n_out/2 = 4 cycles over 16 samples -> exact alternating +1/-1).
    sig = np.cos(2.0 * np.pi * 4.0 * np.arange(n_in) / n_in)
    down = _resample_1d_bandlimited(sig, n_out)
    assert np.allclose(np.abs(down), 1.0, atol=1e-9)


def test_ocr2_23_stress_monitor_bit4_from_to_arc_excludes_trailing_preposition(
    tmp_path: Path,
) -> None:
    """Finding #23: Bit 4 is_from_to_arc requires 'بۆ'/'تا' inside hook_toks[2:-1]."""
    mon_path = (
        REPO_ROOT
        / ".agents"
        / "skills"
        / "hawedit-zarpodcast-stress-test"
        / "scripts"
        / "hawedit_stress_monitor.py"
    )
    spec = importlib.util.spec_from_file_location("ocr2_stress_mon", mon_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ocr2_stress_mon"] = mod
    spec.loader.exec_module(mod)

    srt = tmp_path / "t.srt"
    srt.write_text(
        "1\n00:00:00,000 --> 00:00:03,000\nکوردستان وڵاتێکی دەوڵەمەندە.\n",
        encoding="utf-8",
    )
    w_objs = (
        Word("کوردستان", 0, 800, 0.99),
        Word("وڵاتێکی", 900, 1_800, 0.99),
        Word("دەوڵەمەندە.", 1_900, 3_000, 0.99),
    )
    b_ok_bo = mod._check_bit_4_story_context_closure(
        "c1",
        w_objs,
        words_data={"hook_title_ckb": "لە مەقەسەوە بۆ مۆبایل!"},
        srt_path=srt,
        out_dur_s=3.0,
    )
    b_ok_ta = mod._check_bit_4_story_context_closure(
        "c2",
        w_objs,
        words_data={"hook_title_ckb": "لە سفرەوە تا سەرکەوتن!"},
        srt_path=srt,
        out_dur_s=3.0,
    )
    b_bad_trail = mod._check_bit_4_story_context_closure(
        "c3",
        w_objs,
        words_data={"hook_title_ckb": "لە کوردستان هەمووان بۆ"},
        srt_path=srt,
        out_dur_s=3.0,
    )
    assert b_ok_bo.passed is True
    assert b_ok_ta.passed is True
    assert b_bad_trail.passed is False


def test_ocr2_24_captions_parse_ass_colour_strict_hex_regex() -> None:
    """Finding #24: parse_ass_colour validates strict 6/8-digit hex before slicing."""
    from hawedit.captions import parse_ass_colour

    assert parse_ass_colour("&H112233") == (0x33, 0x22, 0x11)
    assert parse_ass_colour("&H00112233") == (0x33, 0x22, 0x11)
    for bad in ("&H+12345", "&H-12345", "&H 12345", "&HGGGGGG", "&H123", ""):
        assert parse_ass_colour(bad) == (255, 255, 255), bad


def test_ocr2_25_atomic_fs_is_non_symlink_dir_lstat_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding #25: _is_non_symlink_dir uses os.lstat and never follows symlinks/reparse points."""
    import hawedit.atomic_fs as afs

    real_dir = tmp_path / "d"
    real_dir.mkdir()
    real_file = tmp_path / "f.txt"
    real_file.write_text("x", encoding="utf-8")

    assert afs._is_non_symlink_dir(real_dir) is True
    assert afs._is_non_symlink_dir(real_file) is False
    assert afs._is_non_symlink_dir(tmp_path / "missing") is False

    # Symlink / reparse point returns False without following target.
    fake_reparse = types.SimpleNamespace(
        st_mode=stat.S_IFDIR | 0o755,
        st_file_attributes=getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400),
    )
    monkeypatch.setattr("os.lstat", lambda _p: fake_reparse)
    monkeypatch.setattr(afs, "is_reparse_point", lambda _st: True)
    assert afs._is_non_symlink_dir(real_dir) is False


def test_ocr2_26_forced_alignment_rejects_float_blank_id_and_tokens() -> None:
    """Finding #26: forced_alignment rejects float blank_id and float tokens."""
    from hawedit.forced_alignment import greedy_ctc_tokens, viterbi_align

    em = ((-0.1, -2.0), (-2.0, -0.1))
    with pytest.raises(ValueError, match="blank_id"):
        greedy_ctc_tokens(em, 0.0)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="blank_id"):
        viterbi_align(em, [1], 0.5)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="token id"):
        viterbi_align(em, [1.0], 0)  # type: ignore[list-item]
    with pytest.raises(ValueError, match="token id"):
        viterbi_align(em, [1.5], 0)  # type: ignore[list-item]


def test_ocr2_28_cactus_mirage_cur_frame_guard_atexit_and_inproc_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding #28: cur_frame>=0 guard, atexit.unregister on close, pool-free in-process cache."""
    from hawedit.v8 import cactus_mirage as cm

    # (b) atexit.unregister called by both runner close() methods.
    unregistered: list[Any] = []
    orig_unreg = atexit.unregister

    def _spy_unreg(fn: Any) -> None:
        unregistered.append(fn)
        orig_unreg(fn)

    monkeypatch.setattr(atexit, "unregister", _spy_unreg)
    monkeypatch.setattr(cm._SubprocessMirageRunner, "_start_proc_locked", lambda _self: None)
    sub_r = cm._SubprocessMirageRunner(Path("python"), tmp_path / "w", None, register_atexit=True)
    sub_r.close()
    assert sub_r.close in unregistered

    pool_r = cm._PooledSubprocessMirageRunner(Path("python"), tmp_path / "w", None, pool_size=1)
    pool_r.close()
    assert pool_r.close in unregistered

    # (c) in-process _LockedMirageRunner shares one cache entry regardless of pool_size.
    cm.close_cached_mirage_runners()
    w_dir = tmp_path / "weights"
    w_dir.mkdir()
    created = {"n": 0}

    class _FakeMirage:
        def __init__(self, weights: str) -> None:
            created["n"] += 1
            self.weights = weights

    monkeypatch.setattr(cm, "preflight_cactus_mirage", lambda **_kw: (w_dir, None, "d" * 64))
    monkeypatch.setattr(
        cm, "_load_cactus_module", lambda **_kw: types.SimpleNamespace(Mirage=_FakeMirage)
    )
    r1 = cm._get_mirage_runner(pool_size=1)
    r3 = cm._get_mirage_runner(pool_size=3)
    assert r1 is r3 and created["n"] == 1
    assert all("|pool=" not in k for k in cm._CACHED_MIRAGE)
    cm.close_cached_mirage_runners()

    # (a) Sequential grab only runs when cur_frame >= 0 (never when cur_frame == -1).
    vid = tmp_path / "strip.mp4"
    vid.write_bytes(b"mp4")
    events: list[tuple[str, Any]] = []

    class _FakeCap:
        def isOpened(self) -> bool:
            return True

        def get(self, prop: int) -> float:
            import cv2

            if prop == cv2.CAP_PROP_FRAME_COUNT:
                return 200.0
            if prop == cv2.CAP_PROP_FPS:
                return 10.0
            return 0.0

        def grab(self) -> bool:
            events.append(("grab", None))
            return True

        def set(self, prop: int, val: float) -> bool:
            events.append(("set", int(val)))
            return True

        def read(self) -> tuple[bool, Any]:
            events.append(("read", None))
            return True, np.zeros((32, 32, 3), dtype=np.uint8)

        def release(self) -> None:
            pass

    class _FakeRunner:
        def describe(self, image: Any, **settings: Any) -> dict[str, Any]:
            return {"description": "studio speaker", "elements": []}

        def extract(self, image: Any, form: Any, **settings: Any) -> dict[str, Any]:
            return {}

    monkeypatch.setattr("cv2.VideoCapture", lambda _p: _FakeCap())
    monkeypatch.setattr(cm, "resolve_mirage_pool_size", lambda _p=None: 1)
    cm.scan_episode_strip_with_mirage(
        vid,
        duration_ms=4_000,
        step_ms=2_000,
        max_samples=2,
        runner=_FakeRunner(),
        pool_size=1,
    )
    # First sample (frame_no=10 <= 30) starts from cur_frame=-1, so MUST call set(10) not grab.
    assert events[0] == ("set", 10)
