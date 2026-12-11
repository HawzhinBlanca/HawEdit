"""Regression tests for Bug-Hunt Track 4 (#505): all 14 core state, ASR, Mirage & CLI clusters."""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import struct
import sys
import threading
import time
import wave
import zipfile
from itertools import pairwise
from pathlib import Path
from typing import Any, cast

import numpy as np
import pytest

from hawedit import (
    asr,
    asr_completion,
    asr_resume,
    asr_worker,
    durable,
    forced_alignment,
)
from hawedit import pipeline as v1_pipeline
from hawedit.audio_craft import SpeechRescueReport
from hawedit.ingest import IngestResult, SpeechSegment
from hawedit.render import BRollItem, Encoder
from hawedit.sentences import Sentence, segment_sentences
from hawedit.studio_private import PrivateDirectory
from hawedit.transcripts import TranscriptStore, Word
from hawedit.v8 import __main__ as v8_main
from hawedit.v8 import cactus_mirage, compiler, episode, omni_http_asr
from hawedit.v8.asd import ActiveSpeakerError
from hawedit.v8.cactus_mirage import CactusMirageError
from hawedit.v8.compiler import (
    DefaultV8ClipRenderer,
    DefaultV8SubtitleRenderer,
    ReelQualityError,
    SubtitleArtifact,
    V8CompileConfig,
    V8CompileError,
    VideoGrillReport,
    _normalize_critique_word_repairs,
    apply_word_repairs_with_index_map,
    compile_v8_clip,
)
from hawedit.v8.episode import (
    V8EpisodeConfig,
    V8EpisodeError,
    _call_with_optional_language,
    _discover_arcs_gemini_path_a,
    _run_stage1_omni_asr,
    compile_v8_episode,
    discover_viral_arcs_offline,
)
from hawedit.v8.schema import (
    CaptionBeat,
    CritiqueVerdict,
    DirectorScript,
    DirectorScriptError,
    VisualInterrupt,
    WordRepair,
)
from hawedit.v8.story_editor import MultiCutStoryRecipe, VisualCue, WordSpan
from hawedit.v8.styles import CLIENT_STYLE_PRESETS
from hawedit.workflow_recovery import (
    VisualWorkflowRecoveryManager,
    WorkflowRecoveryError,
    WorkflowStepStatus,
    migrate_checkpoint_schema,
)


def _write_pcm_wav(path: Path, dur_s: float = 10.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16_000)
        n = int(16_000 * dur_s)
        samples = [1000 if (i % 100) < 50 else -1000 for i in range(n)]
        wf.writeframes(struct.pack(f"<{n}h", *samples))


class _StubDirector:
    def __init__(
        self, script: DirectorScript, critique_verdicts: list[CritiqueVerdict] | None = None
    ) -> None:
        self._script = script
        self._verdicts = list(critique_verdicts or [CritiqueVerdict(approved=True, score=0.95)])

    def direct_clip(self, **kw: Any) -> DirectorScript:
        return self._script

    def critique_clip(self, **kw: Any) -> CritiqueVerdict:
        if len(self._verdicts) > 1:
            return self._verdicts.pop(0)
        return self._verdicts[0]


class _StubSubRenderer:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def render_subtitles(
        self,
        *,
        words: Any,
        script: DirectorScript,
        clip_duration_ms: int,
        out_dir: Path,
        engine: str,
    ) -> SubtitleArtifact:
        self.calls.append({"words": words, "script": script})
        ass = out_dir / f"{script.clip_id}.v8.ass"
        ass.write_text("[Script Info]\n", encoding="utf-8")
        ov = out_dir / f"{script.clip_id}.v8.overlay.mov"
        ov.write_bytes(b"fake_ov")
        return SubtitleArtifact(
            engine=engine,  # type: ignore[arg-type]
            ass_path=ass,
            overlay_path=ov,
            chunk_count=max(1, len(words)),
        )


class _StubClipRenderer:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def render_clip_media(self, **kw: Any) -> Path:
        self.calls.append(kw)
        out: Path = kw["output_mp4"]
        out.write_bytes(f"render-{len(self.calls)}".encode())
        return out


# ---------------------------------------------------------------------------
# P0-1: Grill Retry 2 stale subtitle overlay invalidation
# ---------------------------------------------------------------------------


def test_p0_1_grill_retry2_invalidates_stale_subs_when_cards_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hawedit.visual_saliency as vs

    src = tmp_path / "src.mp4"
    src.write_bytes(b"mp4")
    fake_proxy = tmp_path / "proxy_g2.mp4"
    fake_proxy.write_bytes(b"p")
    fake_wav = tmp_path / "clip_g2.wav"
    _write_pcm_wav(fake_wav, dur_s=12.0)
    fake_broll = tmp_path / "br.mp4"
    fake_broll.write_bytes(b"br")

    g2_words = tuple(
        Word(w=tok, start_ms=i * 900, end_ms=i * 900 + 800, conf=0.95)
        for i, tok in enumerate(
            (
                "ئایا",
                "ئەزانی",
                "لە",
                "ساڵی",
                "٢٠٣٠",
                "سەتا",
                "هەشتای",
                "کارەکان",
                "دەگۆڕێن",
                "بە",
                "تەواوی",
                "چونکە",
                "ژیری",
                "دەستکرد",
                "زۆر",
                "خێرا",
                "گەشە",
                "دەکات",
                "لە",
                "هەموو",
                "جیهاندا",
                "ئەمە",
                "ڕاستییەکە",
                "بۆ",
                "هەموو",
                "گەنجان",
                "زۆر",
                "گرنگە",
            )
        )
    )

    monkeypatch.setattr(
        compiler,
        "_prepare_real_timeline",
        lambda **kw: compiler._PreparedTimeline(
            source_width=1920,
            source_height=1080,
            source_fps=25.0,
            effective_duration_ms=26_000,
            effective_words=g2_words,
            effective_shot_cuts_ms=(),
            effective_jump_cuts_ms=(),
            raw_shot_cuts_ms=(),
            silence_plan=None,
            assembly_spans=None,
            proxy_mp4_path=fake_proxy,
            clip_wav_path=fake_wav,
            director_proxy_mp4=None,
        ),
    )
    monkeypatch.setattr(
        vs,
        "analyze_visual_saliency",
        lambda *a, **k: type(
            "ST", (), {"protected_regions": (), "reaction_spans": (), "to_dict": lambda self: {}}
        )(),
    )
    monkeypatch.setattr(
        compiler,
        "resolve_visual_cues_to_broll",
        lambda *a, **k: (
            (
                BRollItem(
                    path=fake_broll,
                    start_ms=3_500,
                    duration_ms=21_000,
                    position="fullscreen",
                    width=1080,
                ),
            ),
            (),
        ),
    )

    sub_cards: list[tuple[VisualInterrupt, ...]] = []
    rnd_cards: list[tuple[VisualInterrupt, ...]] = []

    def _sub_rec(self: Any, **kw: Any) -> SubtitleArtifact:
        sub_cards.append(kw["script"].visual_interrupts)
        ass = kw["out_dir"] / f"{kw['script'].clip_id}.v8.ass"
        ass.write_text("[Script Info]\n", encoding="utf-8")
        return SubtitleArtifact(engine=kw["engine"], ass_path=ass, overlay_path=None, chunk_count=1)

    def _rnd_rec(self: Any, **kw: Any) -> Path:
        rnd_cards.append(kw["script"].visual_interrupts)
        out_p = cast(Path, kw["output_mp4"])
        out_p.write_bytes(b"mp4")
        return out_p

    monkeypatch.setattr(DefaultV8SubtitleRenderer, "render_subtitles", _sub_rec)
    monkeypatch.setattr(DefaultV8ClipRenderer, "render_clip_media", _rnd_rec)

    class _G2Dir:
        def direct_clip(self, **kw: Any) -> DirectorScript:
            return DirectorScript(
                clip_id=kw["clip_id"],
                hook_title_ckb="سەتا هەشتای کارەکان دەگۆڕێن",
                visual_interrupts=(),
            )

        def critique_clip(self, **kw: Any) -> CritiqueVerdict:
            return CritiqueVerdict(approved=True, score=0.95)

    monkeypatch.setattr(compiler, "create_director_brain", lambda *a, **k: _G2Dir())

    grill_calls = [0]

    def _g2_grill(mp4_p: Path) -> VideoGrillReport:
        grill_calls[0] += 1
        if grill_calls[0] == 1:
            return VideoGrillReport(
                mp4_path=mp4_p,
                duration_ms=26_000,
                fps=25.0,
                frame_count=650,
                cut_times_s=(3.5, 3.65),
                double_cuts=((3.5, 3.65),),
                trailing_cuts=(),
                long_silences=(),
                audio_flat_factor=0.0,
                passed=False,
                defects=("double_cuts: 3.50s->3.65s",),
            )
        return VideoGrillReport(
            mp4_path=mp4_p,
            duration_ms=26_000,
            fps=25.0,
            frame_count=650,
            cut_times_s=(),
            double_cuts=(),
            trailing_cuts=(),
            long_silences=(),
            audio_flat_factor=0.0,
            passed=True,
            defects=(),
        )

    res = compile_v8_clip(
        source_mp4=src,
        clip_id="c_g2_broll",
        clip_in_ms=0,
        clip_out_ms=26_000,
        words=g2_words,
        out_dir=tmp_path / "o_g2",
        config=V8CompileConfig(
            director_backend="offline",
            sub_engine="skia",
            language="ckb",
            enable_asd=False,
            enable_local_vlm=False,
            enable_broll=True,
            show_cards=True,
            auto_match_broll_lut=False,
            enable_grill=True,
            enable_critique=False,
        ),
        video_griller=_g2_grill,
        semantic_visual_cues=(
            VisualCue(
                anchor_word_idx=4,
                duration_ms=5_000,
                layout="broll_fullscreen",
                query_en="city skyline",
            ),
        ),
        semantic_word_idx_to_ms={4: 3_500},
    )
    assert len(rnd_cards) == 2
    assert len(sub_cards) == 2
    assert sub_cards[0] == ()
    assert len(sub_cards[1]) >= 1
    assert sub_cards[1] == rnd_cards[1] == res.script.visual_interrupts


# ---------------------------------------------------------------------------
# P0-2: Critique patch after Pass-1 split/merge
# ---------------------------------------------------------------------------


def test_p0_2_critique_patch_split_merge_caption_beats_and_word_repairs(tmp_path: Path) -> None:
    src = tmp_path / "src.mp4"
    src.write_bytes(b"mp4")
    words_sp = (
        Word(w="ئێستا", start_ms=100, end_ms=600, conf=0.9),
        Word(w="باخڵاوەیە", start_ms=650, end_ms=1500, conf=0.9),
        Word(w="خۆشە", start_ms=1550, end_ms=2200, conf=0.9),
    )
    sc_sp = DirectorScript(
        clip_id="c_crit_split",
        hook_title_ckb="سڵاو",
        word_repairs=(
            WordRepair(
                word_index=1,
                original="باخڵاوەیە",
                repaired="باخ لاوەیە",
                reason="split compound",
                op="split",
            ),
        ),
        caption_beats=(CaptionBeat(word_indices=(0, 1), power_word_index=1),),
    )
    crit_v1 = CritiqueVerdict(
        approved=False,
        score=0.6,
        issues=("highlight last word",),
        patch={
            "caption_beats": [
                {"word_indices": [0, 1], "power_word_index": 1, "accent_color": "#FFE600"},
                {"word_indices": [2, 3], "power_word_index": 3, "accent_color": "#FFE600"},
            ]
        },
    )
    crit_v2 = CritiqueVerdict(approved=True, score=0.95)
    res = compile_v8_clip(
        source_mp4=src,
        clip_id="c_crit_split",
        clip_in_ms=0,
        clip_out_ms=3000,
        words=words_sp,
        out_dir=tmp_path / "o_crit_sp",
        config=V8CompileConfig(
            language="ckb", enable_asd=False, enable_grill=False, enable_critique=True
        ),
        director=_StubDirector(sc_sp, [crit_v1, crit_v2]),
        subtitle_renderer=_StubSubRenderer(),
        clip_renderer=_StubClipRenderer(),
    )
    assert len(res.repaired_words) == 4
    assert [b.word_indices for b in res.script.caption_beats] == [(0, 1), (2, 3)]

    # Truly out-of-bounds Critique beat index still fails-stop.
    bad_crit = CritiqueVerdict(
        approved=False,
        score=0.5,
        issues=("oob",),
        patch={"caption_beats": [{"word_indices": [0, 99], "power_word_index": 0}]},
    )
    with pytest.raises(DirectorScriptError, match="out of bounds"):
        compile_v8_clip(
            source_mp4=src,
            clip_id="c_crit_oob",
            clip_in_ms=0,
            clip_out_ms=3000,
            words=words_sp,
            out_dir=tmp_path / "o_crit_oob",
            config=V8CompileConfig(
                language="ckb", enable_asd=False, enable_grill=False, enable_critique=True
            ),
            director=_StubDirector(sc_sp, [bad_crit, crit_v2]),
            subtitle_renderer=_StubSubRenderer(),
            clip_renderer=_StubClipRenderer(),
        )

    # _normalize_critique_word_repairs after Pass-1 merge anchors to index 2 ('هەلە'), not index 1.
    eff_w = (
        Word(w="باخ", start_ms=0, end_ms=300, conf=0.9),
        Word(w="لاوەیە", start_ms=300, end_ms=600, conf=0.9),
        Word(w="هەلە", start_ms=600, end_ms=1000, conf=0.9),
    )
    prior_rep = (
        Word(w="پاقلاوەیە", start_ms=0, end_ms=600, conf=0.9),
        Word(w="هەلە", start_ms=600, end_ms=1000, conf=0.9),
    )
    crit_sc = DirectorScript(
        clip_id="c_norm",
        hook_title_ckb="سڵاو",
        word_repairs=(WordRepair(word_index=1, original="هەلە", repaired="هەڵە", reason="fix"),),
    )
    norm_sc = _normalize_critique_word_repairs(
        crit_sc, effective_words=eff_w, prior_repaired_words=prior_rep
    )
    assert len(norm_sc.word_repairs) == 1
    assert norm_sc.word_repairs[0].word_index == 2
    assert norm_sc.word_repairs[0].original == "هەلە"
    assert norm_sc.word_repairs[0].repaired == "هەڵە"

    # Preserves op='split' instead of silently collapsing to op='replace'.
    eff_w2 = (Word(w="A", start_ms=0, end_ms=500, conf=0.9),)
    prior_rep2 = (Word(w="B", start_ms=0, end_ms=500, conf=0.9),)
    crit_sc2 = DirectorScript(
        clip_id="c_norm2",
        hook_title_ckb="سڵاو",
        word_repairs=(
            WordRepair(word_index=0, original="B", repaired="C D", reason="split it", op="split"),
        ),
    )
    norm_sc2 = _normalize_critique_word_repairs(
        crit_sc2, effective_words=eff_w2, prior_repaired_words=prior_rep2
    )
    assert norm_sc2.word_repairs[0].op == "split"
    assert norm_sc2.word_repairs[0].original == "A"
    assert norm_sc2.word_repairs[0].repaired == "C D"


# ---------------------------------------------------------------------------
# P0-3: --lang ar preserves Arabic orthography & passes hook banner gate
# ---------------------------------------------------------------------------


def test_p0_3_arabic_language_preserves_orthography_and_passes_hook_banner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hawedit.visual_saliency as vs

    src = tmp_path / "src.mp4"
    src.write_bytes(b"mp4")
    ar_words = (
        Word(w="في", start_ms=0, end_ms=400, conf=0.95),
        Word(w="كل", start_ms=400, end_ms=800, conf=0.95),
        Word(w="يوم", start_ms=800, end_ms=1200, conf=0.95),
        Word(w="كبير", start_ms=1200, end_ms=1800, conf=0.95),
        Word(w="العربية", start_ms=1800, end_ms=2400, conf=0.95),
        Word(w="جميلة", start_ms=2400, end_ms=2900, conf=0.95),
    )

    rnd = DefaultV8ClipRenderer(source_width=1920, source_height=1080, work_dir=tmp_path)
    monkeypatch.setattr(compiler, "_resolve_ffmpeg", lambda x=None: Path("ffmpeg"))
    monkeypatch.setattr(compiler, "_resolve_fonts_dir", lambda x=None: tmp_path)
    monkeypatch.setattr(compiler, "resolve_encoder", lambda enc, b: next(iter(Encoder)))
    monkeypatch.setattr(compiler, "cached_file_sha256", lambda p: "b" * 64)
    ctx = rnd._prepare_render_context(
        source_mp4=src,
        clip_in_ms=0,
        clip_out_ms=3000,
        script=DirectorScript(clip_id="c_ar", hook_title_ckb="في كل يوم"),
        words=ar_words,
        camera_jump_cuts_ms=(),
        locked_crops=(),
        out_anchor_mp4=tmp_path / "ar.mp4",
        config=V8CompileConfig(enable_asd=False, language="ar"),
        sub_engine="libass",
    )
    clip_obj = ctx[3]
    assert "\u064a" in clip_obj.transcript.norm_ckb  # Arabic Yeh preserved
    assert "\u0643" in clip_obj.transcript.norm_ckb  # Arabic Kaf preserved
    assert "\u06cc" not in clip_obj.transcript.norm_ckb
    assert "\u06a9" not in clip_obj.transcript.norm_ckb

    fake_proxy = tmp_path / "proxy.mp4"
    fake_proxy.write_bytes(b"p")
    fake_wav = tmp_path / "clip.wav"
    _write_pcm_wav(fake_wav, dur_s=3.0)
    monkeypatch.setattr(
        compiler,
        "_prepare_real_timeline",
        lambda **kw: compiler._PreparedTimeline(
            source_width=1920,
            source_height=1080,
            source_fps=25.0,
            effective_duration_ms=3000,
            effective_words=ar_words,
            effective_shot_cuts_ms=(),
            effective_jump_cuts_ms=(),
            raw_shot_cuts_ms=(),
            silence_plan=None,
            assembly_spans=None,
            proxy_mp4_path=fake_proxy,
            clip_wav_path=fake_wav,
            director_proxy_mp4=None,
        ),
    )
    monkeypatch.setattr(
        vs,
        "analyze_visual_saliency",
        lambda *a, **k: type(
            "ST", (), {"protected_regions": (), "reaction_spans": (), "to_dict": lambda self: {}}
        )(),
    )
    monkeypatch.setattr(
        DefaultV8SubtitleRenderer,
        "render_subtitles",
        lambda self, **kw: SubtitleArtifact(
            engine=kw["engine"],
            ass_path=(kw["out_dir"] / f"{kw['script'].clip_id}.v8.ass"),
            overlay_path=None,
            chunk_count=1,
        ),
    )
    monkeypatch.setattr(
        DefaultV8ClipRenderer,
        "render_clip_media",
        lambda self, **kw: kw["output_mp4"].write_bytes(b"mp4") or kw["output_mp4"],
    )

    res_hook = compile_v8_clip(
        source_mp4=src,
        clip_id="c_ar_hook",
        clip_in_ms=0,
        clip_out_ms=3000,
        words=ar_words,
        out_dir=tmp_path / "o_ar_hook",
        config=V8CompileConfig(
            director_backend="offline",
            sub_engine="libass",
            language="ar",
            enable_asd=False,
            enable_local_vlm=False,
            enable_grill=False,
            enable_critique=False,
            show_hook_banner=True,
        ),
    )
    assert not any("Sorani" in r.reason for r in res_hook.script.word_repairs)
    assert all("\u06cc" not in w.w and "\u06a9" not in w.w for w in res_hook.repaired_words)
    assert res_hook.script.hook_title_ckb.strip()


# ---------------------------------------------------------------------------
# P0-4: VisualWorkflowRecoveryManager path traversal, atomic state & schema
# ---------------------------------------------------------------------------


def test_p0_4_workflow_recovery_traversal_atomic_state_and_schema_validation(
    tmp_path: Path,
) -> None:
    wdir = tmp_path / "work"
    wdir.mkdir()
    (wdir / "checkpoints_x").mkdir()

    # 1. Path traversal in run_id rejected before touching disk.
    with pytest.raises(ValueError):
        VisualWorkflowRecoveryManager(wdir, "x/../../pwned")
    assert not (tmp_path / "pwned.json").exists()

    # 2. Failed serialization does NOT mutate in-memory checkpoints.
    mgr_mem = VisualWorkflowRecoveryManager(wdir, "memleak")
    with pytest.raises(TypeError):
        mgr_mem.save_checkpoint(
            "ingest_and_transcribe",
            WorkflowStepStatus.COMPLETED,
            {"bad": object()},
        )
    assert mgr_mem.plan_resumption().completed_steps == ()
    assert not mgr_mem.checkpoint_path.exists()

    # 3. Future/unknown schema_version fails-stop; v2 wrapper preserved on save.
    cp_v999 = wdir / "checkpoints_v999.json"
    cp_v999.write_text(
        json.dumps({"schema_version": 999, "checkpoints": {}}),
        encoding="utf-8",
    )
    with pytest.raises(WorkflowRecoveryError, match="Unsupported checkpoint schema_version"):
        VisualWorkflowRecoveryManager(wdir, "v999")

    mgr_v2 = VisualWorkflowRecoveryManager(wdir, "v2_keep")
    mgr_v2.save_checkpoint("ingest_and_transcribe", WorkflowStepStatus.COMPLETED, {})
    saved_v2 = json.loads((wdir / "checkpoints_v2_keep.json").read_text(encoding="utf-8"))
    assert saved_v2["schema_version"] == 2
    assert "checkpoints" in saved_v2
    assert "ingest_and_transcribe" in saved_v2["checkpoints"]

    # 4. migrate_checkpoint_schema rejects corrupt checkpoints & bogus status.
    with pytest.raises(WorkflowRecoveryError, match="'checkpoints'"):
        migrate_checkpoint_schema({"schema_version": 1, "checkpoints": "corrupt"})
    with pytest.raises(WorkflowRecoveryError, match="Invalid checkpoint status"):
        migrate_checkpoint_schema({"step1": {"status": "TOTAL_GARBAGE", "evidence_hashes": {}}})


# ---------------------------------------------------------------------------
# P0-5: forced_alignment NaN / +inf / positive logits / blank_id / sub-ms
# ---------------------------------------------------------------------------


def test_p0_5_forced_alignment_rejects_nan_pos_logits_blank_and_handles_subms() -> None:
    for bad_em in (
        [[float("nan"), float("nan")], [float("nan"), float("nan")]],
        [[-0.5, float("nan")], [-0.5, -0.5]],
        [[-0.1, float("nan")], [float("nan"), -0.1]],
        [[1000.0, 1000.0], [1000.0, 1000.0]],
        [[float("inf"), -0.1], [-0.1, -0.1]],
    ):
        with pytest.raises(ValueError):
            forced_alignment.viterbi_align(bad_em, [1], blank_id=0)

    with pytest.raises(ValueError, match="NaN"):
        forced_alignment.greedy_ctc_tokens(
            [[float("nan"), -0.1, -0.2], [-0.1, float("nan"), -0.2]], blank_id=0
        )

    with pytest.raises(ValueError, match="blank_id"):
        forced_alignment.viterbi_align([[-0.1, -5.0], [-0.1, -5.0]], [0], blank_id=0)

    for bad_dur in (float("nan"), float("inf"), float("-inf"), 0.0, -1.0):
        with pytest.raises(ValueError, match="frame_duration_ms"):
            forced_alignment.align_words([[-0.1, -0.2]], [("a", [1])], frame_duration_ms=bad_dur)

    # Sub-1ms frame duration produces valid non-overlapping Word(start_ms < end_ms).
    sub_words = forced_alignment.align_words(
        [[-0.5, -0.1, -5.0], [-0.5, -5.0, -0.1]],
        [("a", [1]), ("b", [2])],
        frame_duration_ms=0.4,
        blank_id=0,
    )
    assert len(sub_words) == 2
    assert sub_words[0].start_ms < sub_words[0].end_ms <= sub_words[1].start_ms
    assert sub_words[1].start_ms < sub_words[1].end_ms


# ---------------------------------------------------------------------------
# P1-1: omni_http_asr timing validation, NaN conf, VAD overlap
# ---------------------------------------------------------------------------


def test_p1_1_omni_http_asr_timing_bounds_nan_conf_and_vad_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for bad_payload in (
        {"words": [{"word": "سلام", "start": -50.0, "end": -40.0}]},
        {"words": [{"word": "سلام", "start": 12.0, "end": 1.0}]},
        {"words": [{"word": "سلام", "start": 9999.0, "end": 10005.0}]},
        {"words": ["not-a-dict", 123, {"word": "سلام", "start": 0.5, "end": 1.0}]},
        {"words": [{"word": "hello\nworld", "start": 0.5, "end": 1.0}]},
    ):
        with pytest.raises(omni_http_asr.OmniHttpAsrError):
            omni_http_asr._parse_segment_words(bad_payload, 1000, 5000)

    with pytest.raises(omni_http_asr.OmniHttpAsrError, match="non-finite confidence"):
        omni_http_asr._parse_aligned_words(
            {"words": [{"start": 0.1, "end": 0.5, "confidence": float("nan")}]},
            ["سڵاو"],
            1000,
            5000,
        )
    with pytest.raises(omni_http_asr.OmniHttpAsrError, match="boolean"):
        omni_http_asr._parse_aligned_words(
            {"words": [{"start": False, "end": True, "confidence": 0.9}]},
            ["سڵاو"],
            1000,
            5000,
        )

    wins = omni_http_asr.group_vad_regions_for_asr(
        [SpeechSegment(0, 20_000), SpeechSegment(1_000, 18_000)]
    )
    assert wins == ((0, 16_000), (16_000, 20_000))
    wins_ext = omni_http_asr.group_vad_regions_for_asr(
        [SpeechSegment(0, 20_000), SpeechSegment(1_000, 25_000)]
    )
    assert all(a[1] <= b[0] for a, b in pairwise(wins_ext))
    assert wins_ext[-1][1] == 25_000

    with pytest.raises(omni_http_asr.OmniHttpAsrError, match="max_segment_ms"):
        omni_http_asr.group_vad_regions_for_asr([SpeechSegment(0, 1000)], max_segment_ms=0)

    # Full HTTP transcribe fails-stop instead of cascading huge timestamps across segment boundary.
    wav_p = tmp_path / "stage0" / "audio.wav"
    _write_pcm_wav(wav_p, dur_s=6.0)
    fake_mp4 = tmp_path / "ep.mp4"
    fake_mp4.write_bytes(b"fake")
    monkeypatch.setattr(omni_http_asr, "extract_audio", lambda src, dst, ffmpeg=None: wav_p)
    monkeypatch.setattr(
        omni_http_asr,
        "detect_speech",
        lambda wav, max_speech_duration_s=16.0: (
            SpeechSegment(0, 2000),
            SpeechSegment(3000, 5000),
        ),
    )

    def _huge_ts_tx(url: str, body: bytes, headers: Any) -> tuple[int, bytes]:
        if b"seg_0000.wav" in body:
            words = [{"word": f"w{i}", "start": 999.0, "end": 1000.0} for i in range(10)]
        else:
            words = [{"word": "next", "start": 0.0, "end": 0.5}]
        return 200, json.dumps({"words": words}).encode()

    with pytest.raises(omni_http_asr.OmniHttpAsrError):
        omni_http_asr.transcribe_episode_via_omni_http(
            fake_mp4,
            tmp_path / "w_bleed",
            endpoints=("http://127.0.0.1:18000",),
            ffmpeg=Path("ffmpeg"),
            transport=_huge_ts_tx,
        )


# ---------------------------------------------------------------------------
# P1-2: .words.json revision_history parity after stutter dedup
# ---------------------------------------------------------------------------


def test_p1_2_words_json_revision_history_exact_parity_after_stutter_dedup(tmp_path: Path) -> None:
    src = tmp_path / "src.mp4"
    src.write_bytes(b"mp4")
    stutter_words = (
        Word(w="لە", start_ms=100, end_ms=250, conf=0.9),
        Word(w="لە", start_ms=260, end_ms=420, conf=0.9),
        Word(w="کوردستان", start_ms=430, end_ms=900, conf=0.9),
        Word(w="هەلە", start_ms=920, end_ms=1400, conf=0.9),
        Word(w="گرنگە", start_ms=1420, end_ms=2000, conf=0.9),
    )
    sc_stut = DirectorScript(
        clip_id="c_stut",
        hook_title_ckb="سڵاو",
        word_repairs=(WordRepair(word_index=3, original="هەلە", repaired="هەڵە", reason="typo"),),
    )
    compile_v8_clip(
        source_mp4=src,
        clip_id="c_stut",
        clip_in_ms=0,
        clip_out_ms=3000,
        words=stutter_words,
        out_dir=tmp_path / "o_stut",
        config=V8CompileConfig(
            language="ckb", enable_asd=False, enable_grill=False, enable_critique=False
        ),
        director=_StubDirector(sc_stut),
        subtitle_renderer=_StubSubRenderer(),
        clip_renderer=_StubClipRenderer(),
    )
    wjson = json.loads((tmp_path / "o_stut" / "c_stut.words.json").read_text(encoding="utf-8"))
    words_list = wjson["words"]
    assert len(words_list) == 4
    rec = wjson["revision_history"][0]["repairs"][0]
    assert rec["word_index"] == 2
    assert rec["original"] == "هەلە"
    assert rec["repaired"] == "هەڵە"
    assert words_list[rec["word_index"]]["w"] == "هەڵە"


# ---------------------------------------------------------------------------
# P1-3: Empty recipes, parallel pool abort, deliverable & sidecar cleanup
# ---------------------------------------------------------------------------


def test_p1_3_episode_empty_recipes_parallel_abort_and_deliverable_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "ep.mp4"
    src.write_bytes(b"fake_mp4")
    wav = tmp_path / "ep.wav"
    _write_pcm_wav(wav, dur_s=35.0)
    en_words = tuple(
        Word(w=f"word{i}", start_ms=i * 500, end_ms=(i + 1) * 500, conf=0.95) for i in range(60)
    )
    tx_en = tmp_path / "tx_en.json"
    tx_en.write_text(
        json.dumps(
            {
                "words": [
                    {"w": w.w, "start_ms": w.start_ms, "end_ms": w.end_ms, "conf": w.conf}
                    for w in en_words
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(episode, "find_ffmpeg", lambda: None)
    monkeypatch.setattr(episode, "probe_duration_ms", lambda p, f: 35_000)
    monkeypatch.setattr(episode, "extract_audio", lambda *a, **k: wav)

    # 1. Empty story_recipes raises V8EpisodeError (not ValueError: max_workers).
    with pytest.raises(V8EpisodeError, match="Zero story recipes"):
        compile_v8_episode(
            source=src,
            out_dir=tmp_path / "out_empty",
            transcript_path=tx_en,
            audio_wav_path=wav,
            story_recipes=(),
            config=V8EpisodeConfig(
                director="offline",
                enable_asd=False,
                enable_local_vlm=False,
                max_clips=2,
                pipeline_workers=3,
                min_duration_ms=5_000,
                max_duration_ms=30_000,
                language="en",
            ),
        )

    # 2. Parallel pool exception aborts immediately without stalling for slow sibling workers.
    recipes = tuple(
        MultiCutStoryRecipe(
            story_id=f"s{i}",
            hook_title_ckb=f"Story {i}",
            keep_spans=(WordSpan(start_word_idx=i * 8, end_word_idx=i * 8 + 7, role="setup"),),
            drop_ranges=(),
            visual_cues=(),
            viral_score=0.9 - i * 0.05,
            rationale_ckb="test",
        )
        for i in range(6)
    )
    worker2_entered = threading.Event()
    release_siblings = threading.Event()

    def _chaos_compile(**kw: Any) -> Any:
        cid = kw["clip_id"]
        if cid.endswith("r01-mc"):
            worker2_entered.wait(timeout=2.0)
            raise RuntimeError("UNEXPECTED WORKER EXPLOSION IN r01")
        worker2_entered.set()
        release_siblings.wait(timeout=3.0)
        raise V8CompileError("sibling cancelled")

    monkeypatch.setattr(episode, "compile_v8_clip", _chaos_compile)
    monkeypatch.setattr(episode, "_REAL_COMPILE_V8_CLIP", _chaos_compile)
    monkeypatch.setattr(episode, "refine_story_pruning", lambda words, rec, **kw: rec)
    monkeypatch.setattr(
        episode,
        "verify_story_meaning_preservation",
        lambda words, rec, **kw: (rec, type("V", (), {"restored_drop_indices": ()})()),
    )
    monkeypatch.setattr(episode, "trim_recipe_to_max_duration", lambda words, rec, max_d, **kw: rec)

    t0 = time.monotonic()
    try:
        with pytest.raises(RuntimeError, match="UNEXPECTED WORKER EXPLOSION"):
            compile_v8_episode(
                source=src,
                out_dir=tmp_path / "out_parallel_crash",
                transcript_path=tx_en,
                audio_wav_path=wav,
                story_recipes=recipes,
                config=V8EpisodeConfig(
                    director="offline",
                    enable_asd=False,
                    enable_local_vlm=False,
                    max_clips=3,
                    pipeline_workers=3,
                    min_duration_ms=2_000,
                    max_duration_ms=30_000,
                    language="en",
                ),
            )
        dt = time.monotonic() - t0
        assert dt < 1.0, f"Pool stalled {dt:.2f}s waiting for sibling workers after crash"
    finally:
        release_siblings.set()

    # 3. Standalone compile_v8_clip unlinks failed-Grill .v8.mp4 deliverable.
    out_fail_clip = tmp_path / "out_fail_clip"
    with pytest.raises(ReelQualityError, match="long_silences"):
        compile_v8_clip(
            source_mp4=src,
            clip_id="c_fail",
            clip_in_ms=0,
            clip_out_ms=3000,
            words=(Word(w="سڵاو", start_ms=100, end_ms=500, conf=0.95),),
            out_dir=out_fail_clip,
            config=V8CompileConfig(enable_asd=False, enable_grill=True, enable_critique=False),
            director=_StubDirector(DirectorScript(clip_id="c_fail", hook_title_ckb="سڵاو")),
            subtitle_renderer=_StubSubRenderer(),
            clip_renderer=_StubClipRenderer(),
            video_griller=lambda p: VideoGrillReport(
                mp4_path=p,
                duration_ms=3000,
                fps=25.0,
                frame_count=75,
                cut_times_s=(),
                double_cuts=(),
                trailing_cuts=(),
                long_silences=((0.0, 2.0),),
                audio_flat_factor=0.0,
                passed=False,
                defects=("long_silences: 0.00s..2.00s",),
            ),
        )
    assert not (out_fail_clip / "c_fail.v8.mp4").exists()
    assert (out_fail_clip / "c_fail.grill.json").is_file()

    # 4. Legacy overgenerate_candidates=False unlinks failed MP4/sidecars.
    out_legacy = tmp_path / "out_legacy_fail"
    out_legacy.mkdir()

    def _legacy_grill_fail(**kw: Any) -> Any:
        (kw["out_dir"] / f"{kw['clip_id']}.v8.mp4").write_bytes(b"bad")
        (kw["out_dir"] / f"{kw['clip_id']}.ar.srt").write_text("1\n", encoding="utf-8")
        raise ReelQualityError("double_cuts")

    with pytest.raises(ReelQualityError):
        compile_v8_episode(
            source=src,
            out_dir=out_legacy,
            transcript_path=tx_en,
            audio_wav_path=wav,
            sentence_ranges=((0,),),
            clip_compiler=_legacy_grill_fail,
            config=V8EpisodeConfig(
                director="offline",
                enable_asd=False,
                enable_local_vlm=False,
                overgenerate_candidates=False,
                min_duration_ms=5_000,
                max_duration_ms=60_000,
                language="en",
            ),
        )
    assert [p.name for p in out_legacy.iterdir() if p.is_file()] == []

    # 5. Semantic quarantine moves localized sidecars (.ar.srt, .en.srt) out of out_dir.
    out_sem_q = tmp_path / "out_sem_q"
    out_sem_q.mkdir()

    def _sem_fail_sidecars(**kw: Any) -> Any:
        cid = kw["clip_id"]
        od = kw["out_dir"]
        (od / f"{cid}.v8.mp4").write_bytes(b"bad_mp4")
        (od / f"{cid}.ar.srt").write_text("1\n", encoding="utf-8")
        (od / f"{cid}.en.srt").write_text("1\n", encoding="utf-8")
        raise ReelQualityError("grill failed")

    with pytest.raises(V8EpisodeError, match="quarantined"):
        compile_v8_episode(
            source=src,
            out_dir=out_sem_q,
            transcript_path=tx_en,
            audio_wav_path=wav,
            story_recipes=(recipes[0],),
            clip_compiler=_sem_fail_sidecars,
            config=V8EpisodeConfig(
                director="offline",
                enable_asd=False,
                enable_local_vlm=False,
                overgenerate_candidates=True,
                max_clips=1,
                min_duration_ms=2_000,
                max_duration_ms=30_000,
                language="en",
            ),
        )
    assert [p.name for p in out_sem_q.iterdir() if p.is_file()] == []
    q_names = {p.name for p in (out_sem_q / "quarantine").iterdir()}
    assert any(n.endswith(".ar.srt") for n in q_names)
    assert any(n.endswith(".en.srt") for n in q_names)


# ---------------------------------------------------------------------------
# P1-4: Zero silent fallbacks (episode, compiler, pipeline, asr_worker, asr_completion)
# ---------------------------------------------------------------------------


def test_p1_4_zero_silent_fallbacks_across_episode_compiler_pipeline_asr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. discover_viral_arcs_offline fails-stop on StoryContextGraphError.
    import hawedit.story_context_graph as scg

    wav = tmp_path / "ep.wav"
    _write_pcm_wav(wav, dur_s=52.0)
    ckb_words = tuple(
        Word(w="کوردستان.", start_ms=i * 2000, end_ms=i * 2000 + 1800, conf=0.95) for i in range(25)
    )
    sents = segment_sentences(ckb_words)
    monkeypatch.setattr(
        scg,
        "StoryContextGraph",
        lambda *a, **k: (_ for _ in ()).throw(scg.StoryContextGraphError("corrupt graph")),
    )
    with pytest.raises(V8EpisodeError, match="StoryContextGraph"):
        discover_viral_arcs_offline(
            sents, wav, max_clips=1, min_duration_ms=10_000, max_duration_ms=30_000
        )

    # 2. _probe_asd_cuda_device_ready fails-stop on corrupt ONNX and never caches False.
    corrupt_onnx = tmp_path / "corrupt_asd.onnx"
    corrupt_onnx.write_bytes(b"CORRUPT_ONNX_BYTES")
    monkeypatch.setattr(compiler, "cuda_onnx_available", lambda: True)
    compiler._ASD_CUDA_PROBE_CACHE.clear()
    try:
        with pytest.raises(ActiveSpeakerError):
            compiler._probe_asd_cuda_device_ready(corrupt_onnx, 0)
        assert (str(corrupt_onnx.resolve()), 0) not in compiler._ASD_CUDA_PROBE_CACHE
    finally:
        compiler._ASD_CUDA_PROBE_CACHE.clear()

    # 3. pipeline WAV analysis fails-stop on corrupt Stage 0 WAV.
    corrupt_wav = tmp_path / "corrupt.wav"
    corrupt_wav.write_bytes(b"NOT_A_WAV_GARBAGE")
    ing = IngestResult(
        media_id="m1",
        source=str(tmp_path / "s.mp4"),
        proxy_path=str(tmp_path / "p.mp4"),
        audio_path=str(corrupt_wav),
        duration_ms=5000,
        shot_cuts_ms=(),
        speech=(),
        source_sha256="a" * 64,
    )
    p_sents = (
        Sentence(
            words=tuple(
                Word(w=f"w{i}", start_ms=i * 300, end_ms=(i + 1) * 300, conf=0.9) for i in range(12)
            ),
            complete=True,
        ),
    )
    with pytest.raises(ValueError, match="Malformed WAV"):
        v1_pipeline._compute_sentence_audio_metrics(ing, p_sents)
    with pytest.raises(ValueError, match="Malformed WAV"):
        v1_pipeline._excited_caption_intervals_ms(
            p_sents,
            None,
            clip_in_ms=0,
            clip_out_ms=3600,
            silence_plan=None,
            selected_sentences=p_sents,
            audio_path=corrupt_wav,
            payoff_at_ms=None,
        )

    # 4. pipeline.run_pipeline rejects non-list JSON B-roll file.
    broll_dict_json = tmp_path / "broll_dict.json"
    broll_dict_json.write_text(json.dumps({"path": "foo.mp4", "start_ms": 1000}), encoding="utf-8")
    src_p = tmp_path / "dummy.mp4"
    src_p.write_bytes(b"x")
    with pytest.raises(ValueError, match="b-roll JSON file"):
        v1_pipeline.run_pipeline(
            src_p,
            tmp_path / "w1",
            b_roll=broll_dict_json,
            media_id="../invalid_id_sentinel",
        )

    # 5. pipeline.main never silently swallows ImportError for MotionSpeakerTracker.
    pipeline_src = Path(v1_pipeline.__file__).read_text(encoding="utf-8")
    assert "except ImportError:\n                speaker_tracker = None" not in pipeline_src

    # 6. asr_worker.assert_gpu_headroom & asr_completion.loop_suspect reject NaN/inf/0.
    for bad_gib in ("nan", "inf", "-inf", "0", "-5"):
        with pytest.raises(ValueError, match="HAWEDIT_ASR_MIN_FREE_GPU_GIB"):
            asr_worker.assert_gpu_headroom(
                ["cuda:0"],
                lambda idx: (0, 24 * 1024**3),
                environ={"HAWEDIT_ASR_MIN_FREE_GPU_GIB": bad_gib},
            )
    for bad_rate in ("inf", "nan", "-inf", "0", "-1"):
        with pytest.raises(ValueError, match="HAWEDIT_LOOP_MAX_CHARS_PER_S"):
            asr_completion.loop_suspect(
                "ا" * 50, 1.0, environ={"HAWEDIT_LOOP_MAX_CHARS_PER_S": bad_rate}
            )
    for bad_dur in (0.0, -1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="duration_s"):
            asr_completion.loop_suspect("سڵاو", bad_dur, environ={})


# ---------------------------------------------------------------------------
# P1-5: cactus_mirage subprocess close/timeout, cache race, box & NaN guards
# ---------------------------------------------------------------------------


def test_p1_5_cactus_mirage_close_timeout_cache_race_and_nan_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. _normalize_box handles malformed x/y/w/h without uncaught ValueError.
    assert cactus_mirage._normalize_box({"x": "bad", "y": 0, "w": 10, "h": 10}, 100, 100) is None
    assert cactus_mirage._normalize_box({"x": True, "y": 0, "w": 10, "h": 10}, 100, 100) is None

    # 2. _parse_mirage_describe never promotes NaN confidence to 1.0.
    parsed = cactus_mirage._parse_mirage_describe(
        {"objects": [{"label": "phone", "bbox": [100, 100, 300, 300], "confidence": float("nan")}]},
        1000,
        1000,
    )
    assert parsed.objects[0].confidence == pytest.approx(0.75)

    # 3. _extract_form_value rejects NaN probability instead of bypassing min_prob.
    fv = cactus_mirage._extract_form_value(
        {
            "framing_quality": {
                "value": "blurry_or_bad",
                "probabilities": {"blurry_or_bad": float("nan")},
            }
        },
        "framing_quality",
        min_prob=0.78,
    )
    assert fv is None

    # 4. MirageClipFrameCache.clear() race: stale pre-clear run-1 never overwrites run-2.
    cache = cactus_mirage.MirageClipFrameCache()
    dummy_mp4 = tmp_path / "clip.mp4"
    dummy_mp4.write_bytes(b"mp4bytes")
    call_count = 0
    call_lock = threading.Lock()
    entered = threading.Event()
    proceed = threading.Event()

    def _fake_analyze(*args: Any, **kwargs: Any) -> cactus_mirage.MirageVideoScanResult:
        nonlocal call_count
        with call_lock:
            call_count += 1
            my_id = call_count
        entered.set()
        if my_id == 1:
            proceed.wait(timeout=3.0)
        return cactus_mirage.MirageVideoScanResult(
            sv6d_lines=(f"run-{my_id}",),
            protected_regions=(),
            tags=(),
            frames_scanned=1,
        )

    monkeypatch.setattr(cactus_mirage, "analyze_video_keyframes_with_mirage", _fake_analyze)
    t_a = threading.Thread(target=lambda: cache.get_or_analyze(dummy_mp4, 5000))
    t_a.start()
    assert entered.wait(timeout=2.0)
    cache.clear()
    t_b = threading.Thread(target=lambda: cache.get_or_analyze(dummy_mp4, 5000))
    t_b.start()
    t_b.join(timeout=2.0)
    proceed.set()
    t_a.join(timeout=2.0)
    assert cache.get_or_analyze(dummy_mp4, 5000).sv6d_lines == ("run-2",)

    # 5. _SubprocessMirageRunner: no respawn after close() & immediate kill on timeout.
    fake_weights = tmp_path / "mirage.cact"
    fake_weights.write_bytes(b"fake")
    pkg = tmp_path / "mock_pkg" / "cactus"
    pkg.mkdir(parents=True)
    (pkg / "_telemetry.py").write_text("def _enabled(): return False\n", encoding="utf-8")
    (pkg / "__init__.py").write_text(
        """
import os, time
class Mirage:
    def __init__(self, weights):
        self.weights = weights
    def describe(self, rgb, width=0, height=0, **kw):
        if kw.get("mode") == "sleep":
            time.sleep(float(kw.get("sec", 10.0)))
        return {"objects": [], "summary": f"ok pid={os.getpid()}"}
    def extract(self, rgb, form, width=0, height=0, **kw):
        return {"form": {}}
""",
        encoding="utf-8",
    )
    old_pp = os.environ.get("PYTHONPATH")
    monkeypatch.setenv(
        "PYTHONPATH", str(tmp_path / "mock_pkg") + (os.pathsep + old_pp if old_pp else "")
    )
    img = np.zeros((16, 16, 3), dtype=np.uint8)
    sub = cactus_mirage._SubprocessMirageRunner(
        Path(sys.executable), fake_weights, None, call_timeout_s=5.0, register_atexit=False
    )
    sub.close()
    with pytest.raises(CactusMirageError, match="closed"):
        sub.describe(img)
    assert sub._proc is None

    sub_t = cactus_mirage._SubprocessMirageRunner(
        Path(sys.executable), fake_weights, None, call_timeout_s=0.3, register_atexit=False
    )
    try:
        t0 = time.monotonic()
        with pytest.raises(CactusMirageError, match="timed out"):
            sub_t.describe(img, mode="sleep", sec=10.0)
        dt = time.monotonic() - t0
        assert dt < 1.8, f"Timeout stalled {dt:.2f}s waiting on _close_locked"
    finally:
        sub_t.close()


# ---------------------------------------------------------------------------
# P1-6: Episode multilingual wiring (EN/AR Stage-1 ASR, Path A, dialect, story_editor)
# ---------------------------------------------------------------------------


def test_p1_6_episode_multilingual_wiring_en_ar_and_stage1_asr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    en_words = (
        Word(w="word0", start_ms=0, end_ms=500, conf=0.95),
        Word(w="word1", start_ms=500, end_ms=1000, conf=0.95),
        Word(w="word2.", start_ms=1000, end_ms=1500, conf=0.95),
    )
    en_sents = segment_sentences(en_words)
    ar_words = (
        Word(w="في", start_ms=0, end_ms=500, conf=0.95),
        Word(w="كل", start_ms=500, end_ms=1000, conf=0.95),
        Word(w="يوم.", start_ms=1000, end_ms=1500, conf=0.95),
    )
    ar_sents = segment_sentences(ar_words)

    # 1. _discover_arcs_gemini_path_a does not crash NotKurdish on EN or corrupt Arabic letters.
    captured_txs: list[str] = []

    def _fake_disc(nt: Any, **kw: Any) -> list[Any]:
        captured_txs.append(nt.text_ckb)
        return [type("C", (), {"in_ms": 0, "out_ms": 1500, "score": 0.9, "reason": "ok"})()]

    _discover_arcs_gemini_path_a(
        media_id="en_ep",
        words=en_words,
        sentences=en_sents,
        audio_wav_path=None,
        cfg=V8EpisodeConfig(language="en", min_duration_ms=500, max_duration_ms=10_000),
        gemini_discoverer=_fake_disc,
        language="en",
    )
    assert captured_txs[-1] == "word0 word1 word2."

    _discover_arcs_gemini_path_a(
        media_id="ar_ep",
        words=ar_words,
        sentences=ar_sents,
        audio_wav_path=None,
        cfg=V8EpisodeConfig(language="ar", min_duration_ms=500, max_duration_ms=10_000),
        gemini_discoverer=_fake_disc,
        language="ar",
    )
    assert "\u064a" in captured_txs[-1] and "\u0643" in captured_txs[-1]

    # 2. _run_stage1_omni_asr passes language tag and disables Kurdish LoRA for EN/AR.
    captured_asr_calls: list[dict[str, Any]] = []
    fake_src = tmp_path / "en_ep.mp4"
    fake_src.write_bytes(b"mp4")
    fake_wav = tmp_path / "stage0.wav"
    _write_pcm_wav(fake_wav, dur_s=2.0)

    monkeypatch.setattr(episode, "find_ffmpeg", lambda: Path("ffmpeg"))
    monkeypatch.setattr(
        episode,
        "ingest",
        lambda src, wd, ffmpeg=None: IngestResult(
            media_id="en_ep",
            source=str(src),
            proxy_path=str(src),
            audio_path=str(fake_wav),
            duration_ms=2000,
            shot_cuts_ms=(),
            speech=(SpeechSegment(0, 2000),),
            source_sha256="a" * 64,
        ),
    )

    class _FakeProducer:
        def transcribe(self, media_id: str, *a: Any, **k: Any) -> Any:
            return type("Raw", (), {"words": en_words[:2], "media_id": media_id})()

    def _cap_create_producer(runtime: str, **kw: Any) -> Any:
        captured_asr_calls.append({"runtime": runtime, **kw})
        return _FakeProducer()

    monkeypatch.setattr(asr, "create_omni_asr_producer", _cap_create_producer)
    monkeypatch.setattr(asr, "resolve_champion_checkpoint", lambda: Path("/fake/ckb.pt"))
    monkeypatch.setattr(asr, "discover_default_champion_checkpoint", lambda: Path("/fake/ckb.pt"))
    monkeypatch.setattr(asr, "resolve_champion_adapter", lambda: Path("/fake/ckb_lora"))
    monkeypatch.setattr(TranscriptStore, "write_raw", lambda self, raw: None)

    _run_stage1_omni_asr(fake_src, tmp_path / "w_en", V8EpisodeConfig(language="en"))
    assert captured_asr_calls[-1]["language"] == "eng_Latn"
    assert captured_asr_calls[-1]["lora_adapter"] is None
    assert captured_asr_calls[-1]["fused_checkpoint"] is None

    _run_stage1_omni_asr(fake_src, tmp_path / "w_ar", V8EpisodeConfig(language="ar"))
    assert captured_asr_calls[-1]["language"] == "arb_Arab"
    assert captured_asr_calls[-1]["lora_adapter"] is None
    assert captured_asr_calls[-1]["fused_checkpoint"] is None

    # 3. discover_viral_arcs_offline threads dialect=language to StoryContextGraph.
    import hawedit.story_context_graph as scg

    seen_dialects: list[str] = []

    class _SpyScg(scg.StoryContextGraph):
        def __init__(self, *a: Any, **kw: Any) -> None:
            seen_dialects.append(str(kw.get("dialect")))
            super().__init__(*a, **kw)

    monkeypatch.setattr(scg, "StoryContextGraph", _SpyScg)
    long_en_wav = tmp_path / "long_en.wav"
    _write_pcm_wav(long_en_wav, dur_s=22.0)
    discover_viral_arcs_offline(
        segment_sentences(
            tuple(
                Word(w="hello.", start_ms=i * 1000, end_ms=i * 1000 + 800, conf=0.95)
                for i in range(20)
            )
        ),
        long_en_wav,
        max_clips=1,
        min_duration_ms=5_000,
        max_duration_ms=15_000,
        language="en",
    )
    assert seen_dialects == ["en"]

    # 4. _call_with_optional_language forwards language when accepted and omits otherwise.
    def _accepts_lang(x: int, *, language: str = "ckb") -> tuple[int, str]:
        return x, language

    def _no_lang(x: int) -> int:
        return x * 2

    assert _call_with_optional_language(_accepts_lang, 5, language="en") == (5, "en")
    assert _call_with_optional_language(_no_lang, 5, language="en") == 10


# ---------------------------------------------------------------------------
# P1-7: DefaultV8SubtitleRenderer(engine='hyperframes') forwards _broll_avoid_boxes_ms
# ---------------------------------------------------------------------------


def test_p1_7_hyperframes_subtitle_renderer_forwards_broll_avoid_boxes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sub_hf = DefaultV8SubtitleRenderer(platform_profile="reels")
    fake_broll = tmp_path / "pip.mp4"
    fake_broll.write_bytes(b"pip")
    sub_hf.set_broll_boxes(
        (
            BRollItem(
                path=fake_broll, start_ms=1000, duration_ms=3000, position="top_pip", width=900
            ),
        )
    )
    (tmp_path / "Vazirmatn.ttf").write_bytes(b"font")
    monkeypatch.setattr(compiler, "_resolve_fonts_dir", lambda x=None: tmp_path)

    hf_captured: dict[str, Any] = {}

    def _cap_hf(*a: Any, **kw: Any) -> Path:
        hf_captured.update(kw)
        out_mov = cast(Path, kw["output_mov_or_webm"])
        out_mov.write_bytes(b"mov")
        return out_mov

    monkeypatch.setattr(compiler, "render_hyperframes_overlay_video", _cap_hf)
    out_hf = tmp_path / "o_hf"
    out_hf.mkdir()
    sub_hf.render_subtitles(
        words=(
            Word(w="سڵاو", start_ms=1200, end_ms=1800, conf=0.95),
            Word(w="کوردستان", start_ms=1800, end_ms=2500, conf=0.95),
        ),
        script=DirectorScript(clip_id="c_hf", hook_title_ckb="سڵاو"),
        clip_duration_ms=4000,
        out_dir=out_hf,
        engine="hyperframes",
    )
    assert sub_hf._broll_avoid_boxes_ms
    for box in sub_hf._broll_avoid_boxes_ms:
        assert box in hf_captured["protected_boxes_ms"]


# ---------------------------------------------------------------------------
# P2-1: v8/__main__.py uncaught errors, --style-pack JSON, contradictory flags
# ---------------------------------------------------------------------------


def test_p2_1_v8_cli_errors_style_pack_json_and_contradictory_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "ep.mp4"
    src.write_bytes(b"fake_mp4")
    tx = tmp_path / "tx.json"
    tx.write_text(
        json.dumps(
            {
                "words": [
                    {"w": "سڵاو", "start_ms": 0, "end_ms": 500, "conf": 0.9},
                    {"w": "کوردستان.", "start_ms": 500, "end_ms": 1200, "conf": 0.9},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    out = tmp_path / "out"

    # 1. bom-audit malformed manifest returns rc=2 (no uncaught KeyError).
    bad_bom = tmp_path / "bad_bom.json"
    bad_bom.write_text(json.dumps({"release_id": "x", "assets": [{}]}), encoding="utf-8")
    assert v8_main.main(["bom-audit", "--manifest", str(bad_bom)]) == 2

    # 2. Bad --style-pack catches StyleClonerError and returns rc=2.
    bad_pack = tmp_path / "bad.stylepack.zip"
    bad_pack.write_bytes(b"not a zip")
    assert (
        v8_main.main(
            [
                "episode",
                str(src),
                "--transcript",
                str(tx),
                "--out-dir",
                str(out),
                "--style-pack",
                str(bad_pack),
            ]
        )
        == 2
    )

    # 3. CactusMirageError caught by _V8_CLI_ERRORS -> rc=2.
    monkeypatch.setattr(
        v8_main,
        "compile_v8_episode",
        lambda *a, **k: (_ for _ in ()).throw(CactusMirageError("mirage boom")),
    )
    assert v8_main.main(["episode", str(src), "--transcript", str(tx), "--out-dir", str(out)]) == 2

    # 4. Contradictory flags fail-stop with rc=2.
    for pair in (
        ["--no-local-vlm", "--vlm-backend", "cuda-4b"],
        ["--show-cards", "--no-cards"],
        ["--show-hook-banner", "--no-hook-banner"],
        ["--mirage-qa", "--no-mirage-qa"],
        ["--audio-proofread", "--no-audio-proofread"],
        ["--allow-web-stock", "--no-web-stock"],
        ["--progress-bar", "--no-progress-bar"],
    ):
        assert (
            v8_main.main(
                ["episode", str(src), "--transcript", str(tx), "--out-dir", str(out), *pair]
            )
            == 2
        )

    # 5. Single-clip CLI with --style-pack emits resolved style name in JSON stdout.
    custom_style = dataclasses.replace(CLIENT_STYLE_PRESETS["viral_gold"], name="custom_cloned_99")
    pack_zip = tmp_path / "custom.stylepack.zip"
    with zipfile.ZipFile(pack_zip, "w") as zf:
        zf.writestr("preset.json", json.dumps(custom_style.to_full_dict()).encode("utf-8"))

    class _FakeResult:
        clip_id = "c1"
        output_mp4 = out / "c1.v8.mp4"
        script_path = out / "c1.director.json"
        director_backend = "offline"
        sub_engine = "skia"
        script = DirectorScript(clip_id="c1", hook_title_ckb="سڵاو")
        subtitles = SubtitleArtifact(
            engine="skia", ass_path=out / "c1.ass", overlay_path=None, chunk_count=1
        )
        locked_crops = ()
        critique_revisions = 0
        critique = None
        grill_report = None

    monkeypatch.setattr(v8_main, "compile_v8_clip", lambda **kw: _FakeResult())
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = v8_main.main(
            [
                str(src),
                "--transcript",
                str(tx),
                "--sentences",
                "0",
                "--out-dir",
                str(out),
                "--style-pack",
                str(pack_zip),
            ]
        )
    assert rc == 0
    assert json.loads(buf.getvalue())["style_preset"] == "custom_cloned_99"


# ---------------------------------------------------------------------------
# P2-2: Validation & state-reset edge cases
# ---------------------------------------------------------------------------


def test_p2_2_validation_and_state_reset_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. V8EpisodeConfig(broll_dir=nonexistent) fails-stop.
    with pytest.raises(V8EpisodeError, match="B-roll directory not found"):
        V8EpisodeConfig(broll_dir=tmp_path / "does_not_exist")

    # 2. DefaultV8ClipRenderer resets stale last_speech_rescue_report when speech_rescue='off'.
    src = tmp_path / "src.mp4"
    src.write_bytes(b"mp4")
    rnd = DefaultV8ClipRenderer(source_width=1920, source_height=1080, work_dir=tmp_path)
    rnd.last_speech_rescue_report = SpeechRescueReport(
        mode_requested="wpe",
        action_taken="wpe",
        estimated_snr_db=10.0,
        reverb_tail_ratio=0.5,
        bypassed=False,
        wpe_applied=True,
        gtcrn_applied=False,
        wall_s=0.1,
        sample_rate=48_000,
        channels=1,
    )
    monkeypatch.setattr(compiler, "_resolve_ffmpeg", lambda x=None: Path("ffmpeg"))
    monkeypatch.setattr(compiler, "_resolve_fonts_dir", lambda x=None: tmp_path)
    monkeypatch.setattr(compiler, "resolve_encoder", lambda enc, b: next(iter(Encoder)))
    monkeypatch.setattr(compiler, "cached_file_sha256", lambda p: "a" * 64)
    rnd._prepare_render_context(
        source_mp4=src,
        clip_in_ms=0,
        clip_out_ms=3000,
        script=DirectorScript(clip_id="c_rnd", hook_title_ckb="Hello world"),
        words=(Word(w="Hello", start_ms=0, end_ms=500, conf=0.9),),
        camera_jump_cuts_ms=(),
        locked_crops=(),
        out_anchor_mp4=tmp_path / "out.mp4",
        config=V8CompileConfig(enable_asd=False, speech_rescue="off", language="en"),
        sub_engine="libass",
    )
    assert rnd.last_speech_rescue_report is None

    # 3. apply_word_repairs_with_index_map(op='split') on 1ms word never overflows orig.end_ms.
    w_tight = (
        Word(w="سڵاو", start_ms=0, end_ms=999, conf=0.9),
        Word(w="باخڵاوەیە", start_ms=999, end_ms=1000, conf=0.9),
    )
    repaired_sp, _ = apply_word_repairs_with_index_map(
        w_tight,
        (
            WordRepair(
                word_index=1,
                original="باخڵاوەیە",
                repaired="باخ لاوەیە",
                reason="split",
                op="split",
            ),
        ),
    )
    assert len(repaired_sp) == 3
    assert repaired_sp[-1].end_ms <= 1000
    assert all(w.start_ms < w.end_ms for w in repaired_sp)

    # 4. FastWhisperEnglishAsrBackend rejects negative, reversed, and bool timestamps.
    fw = asr.FastWhisperEnglishAsrBackend(language="en")
    fake_wav = tmp_path / "en.wav"
    fake_wav.write_bytes(b"wav")

    class _FakeW:
        def __init__(self, w: str, s: Any, e: Any, p: Any = 0.9) -> None:
            self.word, self.start, self.end, self.probability = w, s, e, p

    class _FakeSeg:
        def __init__(self, text: str, words: list[Any]) -> None:
            self.text, self.words, self.avg_logprob = text, words, -0.2

    class _FakeModel:
        def __init__(self, segs: list[Any]) -> None:
            self._segs = segs

        def transcribe(self, *a: Any, **k: Any) -> Any:
            return self._segs, None

    for bad_w in (
        _FakeW("hello", -10.0, -20.0),
        _FakeW("world", 5.0, 1.0),
        _FakeW("bool", False, True),
    ):
        fw._model = _FakeModel([_FakeSeg("hello", [bad_w])])
        with pytest.raises(RuntimeError):
            fw._decode_words(fake_wav, effective_lang="en")

    # 5. OperationJournal raises RuntimeError on NaN binding.json; _segment rejects corrupt types.
    j_root = tmp_path / "journal_nan"
    j_dir = PrivateDirectory(j_root)
    with j_dir.open_new_file("binding.json") as fh:
        fh.write(b'{"schema": 1, "inputs": {"x": NaN}}\n')
    with (
        pytest.raises(RuntimeError, match="malformed"),
        asr_resume.OperationJournal(j_root, {"x": 1}),
    ):
        pass

    with pytest.raises(RuntimeError, match="invalid"):
        asr_resume._segment(
            {
                "text_raw": 12345,
                "ctc_text": None,
                "words": [],
                "mean_logprob": "not_a_float",
                "decode_mode": 999,
                "retry_reason": ["list"],
            }
        )

    # 6. durable.main accepts --run-id=VALUE and rejects empty --run-id=.
    with pytest.raises(SystemExit) as se:
        durable.main(["--run-id=abc", "--help"])
    assert se.value.code == 0
    assert durable.main(["--run-id=", "source.mp4"]) == 2
