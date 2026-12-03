"""Focused unit tests for Track C quality, stability, preflight, and resilience upgrades (D-405)."""

from __future__ import annotations

import array
import importlib
import io
import json
import math
import os
import types
import urllib.error
import wave
from collections.abc import Mapping, Sequence
from email.message import Message
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from hawedit.audio_signals import (
    detect_laughter_and_reaction_spans,
    detect_voiced_hesitation_spans,
)
from hawedit.http_transport import (
    TRANSIENT_HTTP_STATUSES,
    call_with_transient_retry,
    is_transient_transport_error,
)
from hawedit.render import ProvenanceViolation
from hawedit.silence import plan_silence_tightening
from hawedit.transcripts import Word
from hawedit.v8 import asd as asd_mod
from hawedit.v8 import compiler as compiler_mod
from hawedit.v8 import editorial_polish as polish_mod
from hawedit.v8 import story_editor as story_mod
from hawedit.v8.asd import (
    ActiveSpeakerError,
    ActiveSpeakerScore,
    FaceDetectionFrame,
    _plan_shot_speaker_runs,
    preflight_asd_onnx,
)
from hawedit.v8.compiler import (
    DefaultV8ActiveSpeakerTracker,
    V8CompileConfig,
    V8CompileError,
    _prepare_real_timeline,
    compile_v8_clip,
)
from hawedit.v8.director import (
    DirectorUnavailable,
    GeminiVideoDirector,
    _parse_director_script_json,
)
from hawedit.v8.editorial_polish import EditorialPolishError, _call_polish_llm
from hawedit.v8.episode import V8EpisodeConfig, V8EpisodeError, compile_v8_episode
from hawedit.v8.story_editor import (
    MultiCutStoryRecipe,
    StoryEditorError,
    WordSpan,
    _call_structured_llm,
    compile_story_to_assembly_spans,
)
from hawedit.v8.tiktok_subs import chunk_viral_kurdish_words, pace_viral_captions


def _write_pcm16_wav(path: Path, samples: Sequence[float], sr: int = 16_000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = array.array("h", (int(max(-1.0, min(1.0, s)) * 32767.0) for s in samples))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return path


def _make_word(text: str, start_ms: int, end_ms: int, conf: float = 0.95) -> Word:
    return Word(w=text, start_ms=start_ms, end_ms=end_ms, conf=conf)


def _director_words() -> tuple[Word, ...]:
    return (
        _make_word("سڵاو", 0, 500),
        _make_word("ئەمڕۆ", 600, 1_100),
        _make_word("باسی", 1_200, 1_700),
        _make_word("ژیری", 1_800, 2_400),
        _make_word("دەستکرد", 2_500, 3_200),
        _make_word("دەکەین", 3_300, 4_000),
    )


def _minimal_director_payload(*, accent_color: str = "#B8FF2E") -> dict[str, Any]:
    return {
        "hook_title_ckb": "ژیری دەستکرد هەموو شتێک دەگۆڕێت",
        "word_repairs": [],
        "cuts": [],
        "camera_moves": [],
        "caption_beats": [
            {"word_indices": [0, 1], "power_word_index": 1, "accent_color": accent_color},
            {"word_indices": [2, 3], "power_word_index": None, "accent_color": "#FFE500"},
        ],
        "visual_interrupts": [],
        "cold_open_span_ms": None,
    }


def _wrap_gemini_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [{"text": json.dumps(payload, ensure_ascii=False)}],
                    }
                }
            ]
        },
        ensure_ascii=False,
    )


# ---------------------------------------------------------------------------
# C1: Reaction / laughter 60 ms inset, active-cluster isolation, voiced gate
# ---------------------------------------------------------------------------


def test_c1_reaction_rejects_word_edge_bleed_bracketing_dead_silence(tmp_path: Path) -> None:
    sr = 16_000
    samples = [0.0] * (sr * 4)
    # Gap 1 [400..1500]: loud tails inside 60 ms word-edge insets only, dead silence inside.
    for i in range(int(0.40 * sr), int(0.455 * sr)):
        samples[i] = 0.45 * math.sin(2.0 * math.pi * 200.0 * (i / sr))
    for i in range(int(1.445 * sr), int(1.50 * sr)):
        samples[i] = 0.45 * math.sin(2.0 * math.pi * 200.0 * (i / sr))
    # Gap 2 [1800..3200]: two short interior bleed bursts separated by a 750 ms dead hole (>200 ms).
    for i in range(int(1.88 * sr), int(2.00 * sr)):
        samples[i] = 0.35 * math.sin(2.0 * math.pi * 190.0 * (i / sr))
    for i in range(int(2.75 * sr), int(2.87 * sr)):
        samples[i] = 0.35 * math.sin(2.0 * math.pi * 190.0 * (i / sr))
    wav = _write_pcm16_wav(tmp_path / "edge_bleed.wav", samples, sr=sr)
    words = (
        _make_word("سڵاو", 0, 400),
        _make_word("کە", 1_500, 1_800),
        _make_word("باگراوندێکی", 3_200, 3_600),
    )
    assert detect_laughter_and_reaction_spans(wav, words) == ()


def test_c1_reaction_rejects_unvoiced_high_zcr_intake_breath(tmp_path: Path) -> None:
    sr = 16_000
    rng = np.random.default_rng(42)
    # Gap [400..1400]: sharp-attack burst [600..900] (peak >= -20 dB, mod_ratio >= 2.2, >= 6 active
    # frames > -34 dB) so unvoiced and voiced inputs both reach the spectral low_hi_db >= 2.0 gate.
    b0, b1 = int(0.60 * sr), int(0.90 * sr)
    t_b = np.arange(b1 - b0, dtype=np.float64) / sr
    # Sharp attack (first 60 ms loud peak) + lower sustained tail above -34 dB -> mod_ratio > 3.5.
    env = 0.045 + 0.45 * np.exp(-(((t_b - 0.06) / 0.025) ** 2))

    samples = np.full(sr * 3, 0.0002, dtype=np.float64)
    # High-frequency / high-ZCR unvoiced intake breath -> low_hi_db << 2.0 dB -> rejected.
    hiss = 0.70 * np.sin(2.0 * math.pi * 4500.0 * t_b) + 0.30 * rng.uniform(-1.0, 1.0, size=b1 - b0)
    hiss[1::2] *= -1.0
    samples[b0:b1] = env * hiss

    wav_breath = _write_pcm16_wav(tmp_path / "breath.wav", samples.tolist(), sr=sr)
    words = (_make_word("ئەمە", 100, 400), _make_word("باشە", 1_400, 1_800))
    assert detect_laughter_and_reaction_spans(wav_breath, words) == ()

    # Identical envelope with voiced 240 Hz fundamental passes low_hi_db >= 2.0 -> reaction_burst.
    voiced = np.full(sr * 3, 0.0002, dtype=np.float64)
    voiced[b0:b1] = env * np.sin(2.0 * math.pi * 240.0 * t_b)
    wav_voiced = _write_pcm16_wav(tmp_path / "voiced_burst.wav", voiced.tolist(), sr=sr)
    spans = detect_laughter_and_reaction_spans(wav_voiced, words)
    assert len(spans) == 1
    assert spans[0].kind == "reaction_burst"
    assert spans[0].start_ms >= 460
    assert spans[0].end_ms <= 1_340


def test_c1_reaction_protects_genuine_interior_rhythmic_laughter(tmp_path: Path) -> None:
    sr = 16_000
    samples = [0.0002] * (sr * 3)
    # Four voiced chuckle syllables inside [550..1250] ms with clear inter-peak valleys.
    for pulse_start_ms in (550, 725, 900, 1_075):
        p0 = int(pulse_start_ms * sr / 1000)
        p1 = int((pulse_start_ms + 100) * sr / 1000)
        for i in range(p0, p1):
            phase = (i - p0) / float(max(1, p1 - p0))
            env = math.sin(math.pi * phase)
            t = i / sr
            samples[i] = (
                0.28
                * env
                * (
                    0.75 * math.sin(2.0 * math.pi * 220.0 * t)
                    + 0.25 * math.sin(4.0 * math.pi * 220.0 * t)
                )
            )
    wav = _write_pcm16_wav(tmp_path / "laugh.wav", samples, sr=sr)
    words = (_make_word("بەڕاستی", 100, 400), _make_word("سەیرە", 1_500, 1_900))
    spans = detect_laughter_and_reaction_spans(wav, words)
    assert len(spans) == 1
    assert spans[0].kind == "laughter"
    assert spans[0].start_ms >= 460
    assert spans[0].end_ms <= 1_440
    assert spans[0].score >= 0.5


# ---------------------------------------------------------------------------
# C2: Voiced hesitation detection + silence tightening + compiler & story_editor
# ---------------------------------------------------------------------------


def test_c2_detects_monotone_voiced_hesitation_and_skips_protected(tmp_path: Path) -> None:
    sr = 16_000
    samples = [0.0003] * (sr * 4)
    # Gap 1 [400..950] (550 ms, interior 460 ms >= 320 ms): steady 150 Hz periodic vowel drone.
    for i in range(int(0.40 * sr), int(0.95 * sr)):
        samples[i] = 0.14 * math.sin(2.0 * math.pi * 150.0 * (i / sr))
    # Gap 2 [1300..1560] (260 ms, interior 170 ms < 320 ms): 145 Hz drone after context word "ئێ".
    for i in range(int(1.30 * sr), int(1.56 * sr)):
        samples[i] = 0.14 * math.sin(2.0 * math.pi * 145.0 * (i / sr))
    # Gap 3 [2000..2600] (600 ms): unvoiced high-ZCR hiss (must not trigger voiced hesitation).
    for i in range(int(2.00 * sr), int(2.60 * sr)):
        samples[i] = 0.14 * math.sin(2.0 * math.pi * 4_200.0 * (i / sr))

    wav = _write_pcm16_wav(tmp_path / "hesitation.wav", samples, sr=sr)
    words_ctx = (
        _make_word("خەڵک", 100, 400),
        _make_word("ئێ", 950, 1_300),
        _make_word("باشە", 1_560, 2_000),
        _make_word("تەواو", 2_600, 2_900),
    )
    found = detect_voiced_hesitation_spans(wav, words_ctx)
    assert [(h.start_ms, h.end_ms) for h in found] == [(445, 905), (1_345, 1_515)]
    assert all(0.65 <= h.score <= 1.0 for h in found)

    # Without filler/connector context around short 260 ms Gap 2, only long Gap 1 fires.
    words_no_ctx = (
        _make_word("خەڵک", 100, 400),
        _make_word("دەست", 950, 1_300),
        _make_word("باشە", 1_560, 2_000),
        _make_word("تەواو", 2_600, 2_900),
    )
    found_no_ctx = detect_voiced_hesitation_spans(wav, words_no_ctx)
    assert [(h.start_ms, h.end_ms) for h in found_no_ctx] == [(445, 905)]

    # Protected span overlapping Gap 1 strictly skips Gap 1 while leaving Gap 2 intact.
    found_prot = detect_voiced_hesitation_spans(wav, words_ctx, protected_spans=((420, 920),))
    assert [(h.start_ms, h.end_ms) for h in found_prot] == [(1_345, 1_515)]


def test_c2_plan_silence_tightening_extra_remove_and_protected_override() -> None:
    words = (_make_word("یەکەم", 100, 400), _make_word("دووەم", 950, 1_300))
    # Gap is 550 ms (< threshold_ms=800), so only extra_remove_intervals removes it.
    cut_plan = plan_silence_tightening(
        words,
        clip_in_ms=100,
        clip_out_ms=1_400,
        threshold_ms=800,
        target_gap_ms=150,
        extra_remove_intervals=((445, 905),),
    )
    assert cut_plan.removed_intervals_ms == ((345, 805),)
    assert cut_plan.total_removed_ms == 460

    # Full protection completely overrides extra_remove_intervals.
    full_prot = plan_silence_tightening(
        words,
        clip_in_ms=100,
        clip_out_ms=1_400,
        threshold_ms=800,
        target_gap_ms=150,
        protected_intervals=((445, 905),),
        extra_remove_intervals=((445, 905),),
    )
    assert full_prot.removed_intervals_ms == ()
    assert full_prot.total_removed_ms == 0

    # Partial protection keeps the protected sub-interval intact.
    part_prot = plan_silence_tightening(
        words,
        clip_in_ms=100,
        clip_out_ms=1_400,
        threshold_ms=800,
        target_gap_ms=150,
        protected_intervals=((600, 750),),
        extra_remove_intervals=((445, 905),),
    )
    # Clip-relative protected window is [500, 650]; nothing overlapping [500, 650] is removed.
    assert part_prot.removed_intervals_ms == ((345, 500), (650, 805))
    assert part_prot.total_removed_ms == 310


def test_c2_compiler_prepare_real_timeline_wires_hesitation_excision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sr = 16_000
    samples = [0.0003] * (sr * 3)
    for i in range(int(0.40 * sr), int(0.95 * sr)):
        samples[i] = 0.14 * math.sin(2.0 * math.pi * 150.0 * (i / sr))
    source_mp4 = tmp_path / "src.mp4"
    source_mp4.write_bytes(b"fake-mp4")

    def fake_extract_wav(
        _src: Path, _in_ms: int, _out_ms: int, out_wav: Path, **_kwargs: Any
    ) -> Path:
        return _write_pcm16_wav(out_wav, samples, sr=sr)

    def fake_extract_proxy(
        _src: Path, _in_ms: int, _out_ms: int, out_mp4: Path, **_kwargs: Any
    ) -> Path:
        out_mp4.write_bytes(b"fake-proxy")
        return out_mp4

    def fake_build_spliced(_src: Path, *, out_mp4: Path, **_kwargs: Any) -> Path:
        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        out_mp4.write_bytes(b"fake-spliced-proxy")
        return out_mp4

    monkeypatch.setattr(compiler_mod, "_resolve_ffmpeg", lambda _f: Path("ffmpeg"))
    monkeypatch.setattr(compiler_mod, "_probe_video_dims", lambda _p, **_k: (1920, 1080))
    monkeypatch.setattr(compiler_mod, "frame_rate", lambda _p, _f: 25.0)
    monkeypatch.setattr(compiler_mod, "probe_duration_ms", lambda _p, _f: 5_000)
    monkeypatch.setattr(compiler_mod, "_extract_clip_wav", fake_extract_wav)
    monkeypatch.setattr(compiler_mod, "_extract_clip_proxy", fake_extract_proxy)
    monkeypatch.setattr(compiler_mod, "_build_spliced_director_proxy", fake_build_spliced)
    monkeypatch.setattr(compiler_mod, "tighten_ctc_word_onsets", lambda w, _wav: tuple(w))
    monkeypatch.setattr(compiler_mod, "_tighten_internal_word_silences", lambda w, _wav: tuple(w))

    # Non-filler content words so ONLY acoustic voiced-hesitation detection drives excision.
    words = (_make_word("خەڵک", 100, 400), _make_word("باشە", 950, 1_400))

    prep_excise = _prepare_real_timeline(
        source_mp4=source_mp4,
        clip_in_ms=0,
        clip_out_ms=2_000,
        clip_words=words,
        work_dir=tmp_path / "work_on",
        config=V8CompileConfig(
            excise_fillers=True,
            silence_threshold_ms=800,
            silence_target_gap_ms=150,
            enable_asd=False,
        ),
        explicit_shot_cuts_ms=(1_500,),
        explicit_jump_cuts_ms=(),
    )
    assert prep_excise.silence_plan is not None
    assert prep_excise.silence_plan.excised_word_count == 0
    assert prep_excise.silence_plan.removed_intervals_ms == ((445, 905),)
    assert prep_excise.silence_plan.total_removed_ms == 460

    prep_off = _prepare_real_timeline(
        source_mp4=source_mp4,
        clip_in_ms=0,
        clip_out_ms=2_000,
        clip_words=words,
        work_dir=tmp_path / "work_off",
        config=V8CompileConfig(
            excise_fillers=False,
            silence_threshold_ms=800,
            silence_target_gap_ms=150,
            enable_asd=False,
        ),
        explicit_shot_cuts_ms=(1_500,),
        explicit_jump_cuts_ms=(),
    )
    assert prep_off.silence_plan is None


def test_c2_story_editor_splits_hesitation_gap_and_respects_protected(tmp_path: Path) -> None:
    sr = 16_000
    samples = [0.0002] * (sr * 3)
    # Speech energy in words [100..400], [450..700], [1250..1600], [1650..2000].
    for s_ms, e_ms in ((100, 400), (450, 700), (1_250, 1_600), (1_650, 2_000)):
        for i in range(int(s_ms * sr / 1000), int(e_ms * sr / 1000)):
            samples[i] = 0.25 * math.sin(2.0 * math.pi * 260.0 * (i / sr))
    # Steady 150 Hz voiced hesitation drone inside 550 ms gap [700..1250].
    for i in range(int(0.70 * sr), int(1.25 * sr)):
        samples[i] = 0.14 * math.sin(2.0 * math.pi * 150.0 * (i / sr))

    wav = _write_pcm16_wav(tmp_path / "story_hes.wav", samples, sr=sr)
    words = (
        _make_word("ئەمڕۆ", 100, 400),
        _make_word("باسی", 450, 700),
        _make_word("زانست", 1_250, 1_600),
        _make_word("دەکەین.", 1_650, 2_000),
    )
    recipe = MultiCutStoryRecipe(
        story_id="s1",
        hook_title_ckb="باسی زانست",
        keep_spans=(WordSpan(0, 3, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="تاقیکردنەوە",
        viral_score=0.9,
    )

    # Gap is 550 ms (< max_internal_pause_ms=700), yet hesitation splits & clamps [745..1205].
    compiled = compile_story_to_assembly_spans(
        words,
        recipe,
        audio_wav=wav,
        source_duration_ms=2_500,
        auto_prune_fillers=True,
        max_internal_pause_ms=700,
    )
    assert len(compiled.assembly_spans) == 2
    assert compiled.assembly_spans[0].source_out_ms <= 745
    assert compiled.assembly_spans[1].source_in_ms >= 1_205

    # Explicit protected interval covering the gap keeps the hesitation intact (no split).
    compiled_prot = compile_story_to_assembly_spans(
        words,
        recipe,
        audio_wav=wav,
        source_duration_ms=2_500,
        auto_prune_fillers=True,
        max_internal_pause_ms=700,
        protected_intervals_ms=((700, 1_250),),
    )
    assert len(compiled_prot.assembly_spans) == 1


def test_c2_story_editor_clamps_hesitation_before_dropped_filler_and_final_run(
    tmp_path: Path,
) -> None:
    sr = 16_000
    samples = [0.0002] * (sr * 5)
    # Speech energy in all 7 words (words 0..5 kept, word 2 auto-pruned "ئێ", word 6 unspoken).
    word_bounds = (
        (100, 400),
        (450, 700),
        (1_050, 1_350),
        (1_400, 1_900),
        (1_950, 2_400),
        (2_450, 3_200),
        (3_600, 3_900),
    )
    for s_ms, e_ms in word_bounds:
        for i in range(int(s_ms * sr / 1000), int(e_ms * sr / 1000)):
            samples[i] = 0.25 * math.sin(2.0 * math.pi * 260.0 * (i / sr))
    # 350 ms voiced hesitation drone [700..1050] before auto-pruned filler "ئێ" -> (745, 1005).
    for i in range(int(0.70 * sr), int(1.05 * sr)):
        samples[i] = 0.14 * math.sin(2.0 * math.pi * 150.0 * (i / sr))
    # 400 ms trailing voiced hesitation drone [3200..3600] after final kept word -> (3245, 3555).
    for i in range(int(3.20 * sr), int(3.60 * sr)):
        samples[i] = 0.14 * math.sin(2.0 * math.pi * 150.0 * (i / sr))

    wav = _write_pcm16_wav(tmp_path / "story_dropped_and_final_hes.wav", samples, sr=sr)
    words = (
        _make_word("ئەمڕۆ", 100, 400),
        _make_word("باسی", 450, 700),
        _make_word("ئێ", 1_050, 1_350),
        _make_word("زانست", 1_400, 1_900),
        _make_word("لە", 1_950, 2_400),
        _make_word("دونیا.", 2_450, 3_200),
        _make_word("ئێ", 3_600, 3_900),
    )
    detected = detect_voiced_hesitation_spans(wav, words)
    assert [(h.start_ms, h.end_ms) for h in detected] == [(745, 1_005), (3_245, 3_555)]

    recipe = MultiCutStoryRecipe(
        story_id="s-dropped-final",
        hook_title_ckb="باسی زانست",
        keep_spans=(WordSpan(0, 5, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="تاقیکردنەوە",
        viral_score=0.9,
    )
    compiled = compile_story_to_assembly_spans(
        words,
        recipe,
        audio_wav=wav,
        source_duration_ms=4_500,
        auto_prune_fillers=True,
        max_internal_pause_ms=700,
    )
    assert all(w.w != "ئێ" for w in compiled.remapped_words)
    assert len(compiled.assembly_spans) == 2
    assert compiled.assembly_spans[0].source_out_ms <= 745
    assert compiled.assembly_spans[-1].source_out_ms <= 3_245


# ---------------------------------------------------------------------------
# C3a: ASD minimum shot-occupancy guard & temporal rolling-mean smoothing
# ---------------------------------------------------------------------------


def test_c3a_minimum_shot_occupancy_blocks_boundary_leak_hijack() -> None:
    timestamps = [i * 100 for i in range(10)]
    dets: list[FaceDetectionFrame] = []
    scores: list[ActiveSpeakerScore] = []
    for ts in timestamps:
        dets.append(FaceDetectionFrame(at_ms=ts, track_id=1, cx=160.0, cy=180.0, w=80.0, h=90.0))
        dets.append(FaceDetectionFrame(at_ms=ts, track_id=2, cx=480.0, cy=180.0, w=80.0, h=90.0))
        scores.append(
            ActiveSpeakerScore(
                at_ms=ts, track_id=1, score=-1.0, is_speaking=False, backend="light_asd_onnx"
            )
        )
        scores.append(
            ActiveSpeakerScore(
                at_ms=ts, track_id=2, score=1.5, is_speaking=True, backend="light_asd_onnx"
            )
        )

    # Inject a 2-frame boundary-leak track (2/10 = 20%, still < 3 frames!) with huge positive logit.
    for leak_ts in (0, 100):
        dets.append(
            FaceDetectionFrame(at_ms=leak_ts, track_id=3, cx=320.0, cy=180.0, w=70.0, h=80.0)
        )
        scores.append(
            ActiveSpeakerScore(
                at_ms=leak_ts, track_id=3, score=9.0, is_speaking=True, backend="light_asd_onnx"
            )
        )

    runs = _plan_shot_speaker_runs(0, 1_000, dets, scores, min_switch_hold_ms=100)
    assert runs == [(0, 1_000, 2)]

    # Even in a completely silent shot, the boundary-leak track cannot hijack via highest raw score.
    silent_scores = [
        ActiveSpeakerScore(
            at_ms=s.at_ms,
            track_id=s.track_id,
            score=9.0 if s.track_id == 3 else (-0.2 if s.track_id == 2 else -1.0),
            is_speaking=False,
            backend="light_asd_onnx",
        )
        for s in scores
    ]
    silent_runs = _plan_shot_speaker_runs(0, 1_000, dets, silent_scores, min_switch_hold_ms=100)
    assert silent_runs == [(0, 1_000, 2)]


def test_c3a_temporal_rolling_mean_eliminates_one_frame_listener_nod_flicker() -> None:
    # Both 25 fps (step=40 ms, radius=4) and 10 fps (step=100 ms, radius=2) smooth 1-frame spikes.
    for step_ms in (40, 100):
        timestamps = [i * step_ms for i in range(12)]
        shot_end = timestamps[-1] + step_ms
        dets: list[FaceDetectionFrame] = []
        scores: list[ActiveSpeakerScore] = []
        for idx, ts in enumerate(timestamps):
            dets.append(
                FaceDetectionFrame(at_ms=ts, track_id=1, cx=160.0, cy=180.0, w=80.0, h=90.0)
            )
            dets.append(
                FaceDetectionFrame(at_ms=ts, track_id=2, cx=480.0, cy=180.0, w=80.0, h=90.0)
            )
            # Track 1 speaks steadily; Track 2 is silent except a 1-frame nod spike at idx==5.
            t1_score = 0.4 if idx == 5 else 1.8
            t2_score = 3.0 if idx == 5 else -2.0
            scores.append(
                ActiveSpeakerScore(
                    at_ms=ts, track_id=1, score=t1_score, is_speaking=True, backend="light_asd_onnx"
                )
            )
            scores.append(
                ActiveSpeakerScore(
                    at_ms=ts,
                    track_id=2,
                    score=t2_score,
                    is_speaking=(idx == 5),
                    backend="light_asd_onnx",
                )
            )
        # Tiny min_switch_hold_ms proves smoothing (not hysteresis) suppresses the 1-frame spike.
        runs = _plan_shot_speaker_runs(0, shot_end, dets, scores, min_switch_hold_ms=10)
        assert runs == [(0, shot_end, 1)]


# ---------------------------------------------------------------------------
# C3b: ONNX session cache/preflight, early fail-fast guards, tall-face check
# ---------------------------------------------------------------------------


def test_c3b_onnx_session_cache_reuse_and_mtime_size_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[str] = []

    class _FakeSession:
        def __init__(self, path_str: str, providers: list[Any]) -> None:
            self.path_str = path_str
            self.providers = providers
            created.append(path_str)

        def get_providers(self) -> list[str]:
            return ["CPUExecutionProvider"]

    fake_ort = types.SimpleNamespace(
        InferenceSession=_FakeSession,
        get_available_providers=lambda: ["CPUExecutionProvider"],
    )
    real_import_module = importlib.import_module

    def fake_import(name: str, package: str | None = None) -> Any:
        if name == "onnxruntime":
            return fake_ort
        return real_import_module(name, package)

    monkeypatch.setattr(asd_mod, "_ONNX_SESSION_CACHE", {})
    monkeypatch.setattr(importlib, "import_module", fake_import)

    model = tmp_path / "lr_asd.onnx"
    model.write_bytes(b"v1-onnx-bytes")

    preflight_asd_onnx(model, use_gpu=False)
    preflight_asd_onnx(model, use_gpu=False)
    assert len(created) == 1

    # Changing mtime invalidates cache even when size is unchanged.
    st = model.stat()
    os.utime(model, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
    preflight_asd_onnx(model, use_gpu=False)
    assert len(created) == 2

    # Changing file size invalidates cache even if mtime were unchanged.
    st2 = model.stat()
    model.write_bytes(b"v2-longer-onnx-payload")
    os.utime(model, ns=(st2.st_atime_ns, st2.st_mtime_ns))
    preflight_asd_onnx(model, use_gpu=False)
    assert len(created) == 3


def test_c3b_fail_fast_bad_onnx_and_unvetted_music_stem_before_llm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_mp4 = tmp_path / "podcast.mp4"
    source_mp4.write_bytes(b"fake-mp4")
    transcript = tmp_path / "transcript.json"
    transcript.write_text("{}", encoding="utf-8")
    bad_onnx = tmp_path / "corrupt.onnx"
    bad_onnx.write_bytes(b"not-a-valid-onnx-protobuf")
    unvetted_stem = tmp_path / "unvetted_music.wav"
    _write_pcm16_wav(unvetted_stem, [0.0] * 1_600)

    def _forbid_call(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(
            "Downstream LLM/ASR/timeline stage must not run after preflight failure"
        )

    class _ForbidDirector:
        def direct_clip(self, **_kwargs: Any) -> Any:
            return _forbid_call()

        def critique_clip(self, **_kwargs: Any) -> Any:
            return _forbid_call()

    monkeypatch.setattr(compiler_mod, "_prepare_real_timeline", _forbid_call)
    monkeypatch.setattr(
        "hawedit.v8.episode.load_transcript_words",
        _forbid_call,
    )

    words = _director_words()

    # 0. Direct preflight_asd_onnx fails stop on corrupt ONNX payload.
    with pytest.raises(ActiveSpeakerError, match="Failed to load Light-ASD ONNX"):
        preflight_asd_onnx(bad_onnx, use_gpu=False)

    # 1. compile_v8_clip fails fast on unvetted music stem BEFORE timeline / ONNX / LLM.
    with pytest.raises(ProvenanceViolation):
        compile_v8_clip(
            source_mp4=source_mp4,
            clip_id="clip-bad-stem",
            clip_in_ms=0,
            clip_out_ms=5_000,
            words=words,
            out_dir=tmp_path / "out_clip_stem",
            config=V8CompileConfig(music_stem_path=unvetted_stem, enable_asd=False),
            director=_ForbidDirector(),
        )

    # 2. compile_v8_clip fails fast on corrupt ONNX BEFORE timeline / LLM.
    with pytest.raises(V8CompileError, match="Active speaker ONNX preflight failed"):
        compile_v8_clip(
            source_mp4=source_mp4,
            clip_id="clip-bad-onnx",
            clip_in_ms=0,
            clip_out_ms=5_000,
            words=words,
            out_dir=tmp_path / "out_clip_onnx",
            config=V8CompileConfig(asd_onnx_path=bad_onnx, enable_asd=True),
            director=_ForbidDirector(),
        )

    # 3. compile_v8_episode fails fast on unvetted music stem BEFORE ASR / ONNX / LLM.
    with pytest.raises(ProvenanceViolation):
        compile_v8_episode(
            source_mp4,
            tmp_path / "out_ep_stem",
            transcript_path=transcript,
            config=V8EpisodeConfig(music_stem_path=unvetted_stem, enable_asd=False),
            asr_runner=_forbid_call,
        )

    # 4. compile_v8_episode fails fast on corrupt ONNX BEFORE ASR / transcript load / LLM.
    with pytest.raises(V8EpisodeError, match="Active speaker ONNX preflight failed"):
        compile_v8_episode(
            source_mp4,
            tmp_path / "out_ep_onnx",
            transcript_path=transcript,
            config=V8EpisodeConfig(asd_onnx_path=bad_onnx, enable_asd=True),
            asr_runner=_forbid_call,
        )


def test_c3b_tall_face_top_border_uses_vertical_center_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cv2

    proxy_w, proxy_h = 640, 360
    dummy_mp4 = tmp_path / "proxy.mp4"
    dummy_mp4.write_bytes(b"mp4")
    dummy_wav = _write_pcm16_wav(tmp_path / "clip.wav", [0.0] * 1_600)
    dummy_yunet = tmp_path / "yunet.onnx"
    dummy_yunet.write_bytes(b"yunet")

    class _FakeCap:
        def __init__(self, _path: str) -> None:
            self._reads = 0

        def isOpened(self) -> bool:
            return True

        def get(self, prop: int) -> float:
            if prop == cv2.CAP_PROP_FRAME_WIDTH:
                return float(proxy_w)
            if prop == cv2.CAP_PROP_FRAME_HEIGHT:
                return float(proxy_h)
            if prop == cv2.CAP_PROP_FPS:
                return 5.0
            return 0.0

        def read(self) -> tuple[bool, Any]:
            if self._reads >= 1:
                return False, None
            self._reads += 1
            return True, np.zeros((proxy_h, proxy_w, 3), dtype=np.uint8)

        def release(self) -> None:
            return None

    class _FakeYuNet:
        def detect(self, _frame: Any) -> tuple[int, Any]:
            # Box 1: tall face with by=0 (< proxy_h*0.06=21.6), center_y=70.0 >= 21.6 -> KEEP.
            # Box 2: spurious top-edge sliver with by=0, bh=24 -> center_y=12.0 < 21.6 -> DROP.
            return (
                1,
                np.array(
                    [
                        [200.0, 0.0, 120.0, 140.0, 0.99],
                        [40.0, 0.0, 40.0, 24.0, 0.90],
                    ],
                    dtype=np.float32,
                ),
            )

    class _FakeFaceDetectorYN:
        @staticmethod
        def create(*_args: Any, **_kwargs: Any) -> _FakeYuNet:
            return _FakeYuNet()

    monkeypatch.setattr(compiler_mod, "_resolve_ffmpeg", lambda _f: Path("ffmpeg"))
    monkeypatch.setattr(compiler_mod, "_resolve_default_asd_onnx", lambda _p: None)
    monkeypatch.setattr(cv2, "VideoCapture", _FakeCap)
    monkeypatch.setattr(cv2, "FaceDetectorYN", _FakeFaceDetectorYN, raising=False)
    monkeypatch.setattr(
        compiler_mod,
        "score_active_speakers",
        lambda _p, _w, dets, **_k: tuple(
            ActiveSpeakerScore(d.at_ms, d.track_id, 1.5, True, "mouth_av_corr") for d in dets
        ),
    )

    tracker = DefaultV8ActiveSpeakerTracker(
        onnx_model_path=None,
        yunet_model_path=dummy_yunet,
        sample_fps=5.0,
        precomputed_proxy=dummy_mp4,
        precomputed_wav=dummy_wav,
        source_dims=(1920, 1080),
    )
    crops = tracker.plan_locked_crops(source_mp4=dummy_mp4, clip_in_ms=0, clip_out_ms=1_000)
    assert len(crops) == 1
    assert len(tracker.last_detections) == 1
    kept = tracker.last_detections[0]
    assert (kept.cx, kept.cy, kept.w, kept.h) == (260.0, 70.0, 120.0, 140.0)


# ---------------------------------------------------------------------------
# C4: Transient HTTP retry (http_transport, director, editorial_polish, story_editor)
#     and bare 6-digit hex accent_color normalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", sorted(TRANSIENT_HTTP_STATUSES))
def test_c4_call_with_transient_retry_retries_transient_statuses_and_resets(status: int) -> None:
    sleeps: list[float] = []
    calls = 0

    def _flaky_http_err() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise urllib.error.HTTPError(
                "https://example.invalid",
                status,
                "transient",
                Message(),
                io.BytesIO(b""),
            )
        if calls == 2:
            raise ConnectionResetError("peer reset")
        return "ok"

    assert (
        call_with_transient_retry(
            _flaky_http_err, max_attempts=3, backoff_s=(0.25, 0.5), sleep_fn=sleeps.append
        )
        == "ok"
    )
    assert calls == 3
    assert sleeps == [0.25, 0.5]


@pytest.mark.parametrize("status", (400, 401, 403, 404))
def test_c4_call_with_transient_retry_never_retries_client_errors(status: int) -> None:
    sleeps: list[float] = []
    calls = 0

    def _hard_err() -> str:
        nonlocal calls
        calls += 1
        raise urllib.error.HTTPError(
            "https://example.invalid",
            status,
            "client error",
            Message(),
            io.BytesIO(b""),
        )

    assert not is_transient_transport_error(
        urllib.error.HTTPError("https://example.invalid", status, "err", Message(), io.BytesIO(b""))
    )
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        call_with_transient_retry(_hard_err, max_attempts=3, sleep_fn=sleeps.append)
    assert exc_info.value.code == status
    assert calls == 1
    assert sleeps == []


def test_c4_call_with_transient_retry_exhaustion_and_validation() -> None:
    sleeps: list[float] = []
    calls = 0

    def _always_timeout() -> str:
        nonlocal calls
        calls += 1
        raise TimeoutError("timed out")

    with pytest.raises(TimeoutError, match="timed out"):
        call_with_transient_retry(
            _always_timeout, max_attempts=3, backoff_s=(0.1, 0.2), sleep_fn=sleeps.append
        )
    assert calls == 3
    assert sleeps == [0.1, 0.2]

    for bad_attempts in (0, -1, True):
        with pytest.raises(ValueError, match="max_attempts"):
            call_with_transient_retry(lambda: "ok", max_attempts=bad_attempts)


def test_c4_director_polish_and_story_editor_gemini_retry_and_fail_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    words = _director_words()
    proxy = tmp_path / "proxy.mp4"
    proxy.write_bytes(b"ftypmp42" * 16)
    valid_dir_body = _wrap_gemini_json(_minimal_director_payload())

    # 1. GeminiVideoDirector: retries 503 + reset; never retries 401; fails stop on exhaustion.
    dir_calls = 0

    def _dir_flaky(_u: str, _b: bytes | None, _h: Mapping[str, str]) -> tuple[int, str]:
        nonlocal dir_calls
        dir_calls += 1
        if dir_calls == 1:
            return 503, "service unavailable"
        if dir_calls == 2:
            raise ConnectionResetError("reset by peer")
        return 200, valid_dir_body

    director = GeminiVideoDirector(api_key="test-key", transport=_dir_flaky)
    script = director.direct_clip(
        source_mp4=proxy,
        clip_in_ms=0,
        clip_out_ms=4_500,
        clip_id="c4-dir",
        words=words,
        video_proxy=proxy,
    )
    assert dir_calls == 3
    assert script.clip_id == "c4-dir"

    dir_401_calls = 0

    def _dir_401(_u: str, _b: bytes | None, _h: Mapping[str, str]) -> tuple[int, str]:
        nonlocal dir_401_calls
        dir_401_calls += 1
        return 401, "unauthorized"

    with pytest.raises(DirectorUnavailable, match="HTTP 401"):
        GeminiVideoDirector(api_key="test-key", transport=_dir_401).direct_clip(
            source_mp4=proxy,
            clip_in_ms=0,
            clip_out_ms=4_500,
            clip_id="c4-dir-401",
            words=words,
            video_proxy=proxy,
        )
    assert dir_401_calls == 1

    dir_exhaust_calls = 0

    def _dir_504(_u: str, _b: bytes | None, _h: Mapping[str, str]) -> tuple[int, str]:
        nonlocal dir_exhaust_calls
        dir_exhaust_calls += 1
        return 504, "gateway timeout"

    with pytest.raises(DirectorUnavailable, match="HTTP 504"):
        GeminiVideoDirector(api_key="test-key", transport=_dir_504).direct_clip(
            source_mp4=proxy,
            clip_in_ms=0,
            clip_out_ms=4_500,
            clip_id="c4-dir-504",
            words=words,
            video_proxy=proxy,
        )
    assert dir_exhaust_calls == 3

    # 2. editorial_polish._call_polish_llm: retries 429 & wrapped reset; never 403; fails stop.
    monkeypatch.setattr(polish_mod, "read_credential", lambda _name: "test-key")
    valid_polish_bytes = _wrap_gemini_json({"hook_title_ckb": "ناونیشان"}).encode("utf-8")
    pol_calls = 0

    def _pol_flaky(_u: str, _b: bytes | None, _h: Mapping[str, str]) -> tuple[int, bytes]:
        nonlocal pol_calls
        pol_calls += 1
        if pol_calls == 1:
            return 429, b"rate limited"
        if pol_calls == 2:
            raise EditorialPolishError("wrapped reset") from ConnectionResetError("reset")
        return 200, valid_polish_bytes

    polished = _call_polish_llm(
        "prompt", backend="gemini", model_id=None, base_url=None, transport=_pol_flaky
    )
    assert pol_calls == 3
    assert polished == {"hook_title_ckb": "ناونیشان"}

    pol_403_calls = 0

    def _pol_403(_u: str, _b: bytes | None, _h: Mapping[str, str]) -> tuple[int, bytes]:
        nonlocal pol_403_calls
        pol_403_calls += 1
        return 403, b"forbidden"

    with pytest.raises(EditorialPolishError, match="HTTP 403"):
        _call_polish_llm(
            "prompt", backend="gemini", model_id=None, base_url=None, transport=_pol_403
        )
    assert pol_403_calls == 1

    pol_exhaust_calls = 0

    def _pol_timeout(_u: str, _b: bytes | None, _h: Mapping[str, str]) -> tuple[int, bytes]:
        nonlocal pol_exhaust_calls
        pol_exhaust_calls += 1
        raise TimeoutError("socket timeout")

    with pytest.raises(EditorialPolishError, match="Transport error"):
        _call_polish_llm(
            "prompt", backend="gemini", model_id=None, base_url=None, transport=_pol_timeout
        )
    assert pol_exhaust_calls == 3

    # 3. story_editor._call_structured_llm: retries 502 + reset; never 400; fails stop.
    valid_story_body = _wrap_gemini_json({"stories": []})
    st_calls = 0

    def _st_flaky(_u: str, _b: bytes | None, _h: Mapping[str, str]) -> tuple[int, str]:
        nonlocal st_calls
        st_calls += 1
        if st_calls == 1:
            return 502, "bad gateway"
        if st_calls == 2:
            raise ConnectionResetError("reset")
        return 200, valid_story_body

    parsed_story, _model = _call_structured_llm(
        backend="gemini",
        system_prompt="sys",
        user_prompt="usr",
        schema={"type": "object"},
        schema_name="stories",
        model_id="gemini-test",
        default_gemini_model="gemini-test",
        api_key="test-key",
        base_url=None,
        transport=_st_flaky,
    )
    assert st_calls == 3
    assert parsed_story == {"stories": []}

    st_400_calls = 0

    def _st_400(_u: str, _b: bytes | None, _h: Mapping[str, str]) -> tuple[int, str]:
        nonlocal st_400_calls
        st_400_calls += 1
        return 400, "bad request"

    with pytest.raises(StoryEditorError, match="HTTP 400"):
        _call_structured_llm(
            backend="gemini",
            system_prompt="sys",
            user_prompt="usr",
            schema={"type": "object"},
            schema_name="stories",
            model_id="gemini-test",
            default_gemini_model="gemini-test",
            api_key="test-key",
            base_url=None,
            transport=_st_400,
        )
    assert st_400_calls == 1

    st_exhaust_calls = 0

    def _st_503(_u: str, _b: bytes | None, _h: Mapping[str, str]) -> tuple[int, str]:
        nonlocal st_exhaust_calls
        st_exhaust_calls += 1
        return 503, "unavailable"

    with pytest.raises(StoryEditorError, match="HTTP 503"):
        _call_structured_llm(
            backend="gemini",
            system_prompt="sys",
            user_prompt="usr",
            schema={"type": "object"},
            schema_name="stories",
            model_id="gemini-test",
            default_gemini_model="gemini-test",
            api_key="test-key",
            base_url=None,
            transport=_st_503,
        )
    assert st_exhaust_calls == 3
    assert story_mod._RETRYABLE_GEMINI_STATUSES >= TRANSIENT_HTTP_STATUSES


def test_c4_parse_director_script_json_normalizes_bare_hex6_and_rejects_invalid() -> None:
    words = _director_words()

    bare = _parse_director_script_json(
        json.dumps(_minimal_director_payload(accent_color="B8FF2E"), ensure_ascii=False),
        clip_id="bare-hex",
        duration_ms=4_500,
        words=words,
    )
    assert bare.caption_beats[0].accent_color == "#B8FF2E"

    padded = _parse_director_script_json(
        json.dumps(_minimal_director_payload(accent_color="  00e5ff "), ensure_ascii=False),
        clip_id="padded-hex",
        duration_ms=4_500,
        words=words,
    )
    assert padded.caption_beats[0].accent_color == "#00e5ff"

    for sym_color, expected_hex in (
        ("gold", "#FFE500"),
        ("#123", "#FFE500"),
        ("12345", "#FFE500"),
        ("GGGGGG", "#FFE500"),
        ("#1234567", "#FFE500"),
    ):
        coerced = _parse_director_script_json(
            json.dumps(_minimal_director_payload(accent_color=sym_color), ensure_ascii=False),
            clip_id="coerced-hex",
            duration_ms=4_500,
            words=words,
        )
        assert coerced.caption_beats[0].accent_color == expected_hex

    for bad_non_str in (123, ["#FFE500"]):
        bad_payload = _minimal_director_payload()
        bad_payload["caption_beats"][0]["accent_color"] = bad_non_str
        with pytest.raises(DirectorUnavailable, match="strict validation"):
            _parse_director_script_json(
                json.dumps(bad_payload, ensure_ascii=False),
                clip_id="bad-non-str",
                duration_ms=4_500,
                words=words,
            )


# ---------------------------------------------------------------------------
# C5: Kurdish proclitic forward attachment across 270-450 ms emphasis pauses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("proclitic", ("کە", "بۆ", "لە"))
@pytest.mark.parametrize("pause_ms", (270, 360, 450))
def test_c5_kurdish_proclitics_attach_forward_across_emphasis_pauses(
    proclitic: str, pause_ms: int
) -> None:
    words = [
        _make_word("هەیە", 0, 300),
        _make_word(proclitic, 320, 500),
        _make_word("باگراوندێکی", 500 + pause_ms, 1_100 + pause_ms),
    ]
    chunks = chunk_viral_kurdish_words(words)
    assert chunks[0].text == "هەیە"
    assert chunks[0].words[-1].text != proclitic
    assert chunks[1].words[0].text == proclitic

    paced = pace_viral_captions(words, duration_ms=1_500 + pause_ms)
    assert paced[0].text == "هەیە"
    assert paced[1].text.startswith(f"{proclitic} ")
    assert all(c.words[-1].text != proclitic for c in paced)


def test_c5_kurdish_proclitic_still_respects_long_pause_and_hard_breaks() -> None:
    words_long = [
        _make_word("هەیە", 0, 300),
        _make_word("بۆ", 320, 500),
        _make_word("زانست", 1_000, 1_400),  # 500 ms > 450 ms lookahead ceiling
    ]
    assert chunk_viral_kurdish_words(words_long)[0].text == "هەیە بۆ"

    words_hard = [
        _make_word("هەیە", 0, 300),
        _make_word("لە", 320, 500),
        _make_word("کوردستان", 850, 1_300),  # 350 ms pause, but hard break sits at 650 ms
    ]
    assert chunk_viral_kurdish_words(words_hard, hard_breaks_ms=[650])[0].text == "هەیە لە"


def test_web_load_persisted_jobs_retries_transient_windows_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from hawedit import web as web_mod

    jobs_dir = tmp_path / "jobs"
    job_dir = jobs_dir / "job-win-race"
    job_dir.mkdir(parents=True)
    job_file = job_dir / "job.json"
    job_info = web_mod.JobInfo(
        job_id="job-win-race",
        source=str(tmp_path / "video.mp4"),
        status="running",
        stage="stage1_asr",
        stage_index=1,
        progress_percent=25,
        created_at=100.0,
        updated_at=100.0,
        headline="test",
    )
    job_file.write_text(json.dumps(job_info.to_dict()), encoding="utf-8")

    real_read_text = Path.read_text
    calls = 0
    sleeps: list[float] = []

    def flaky_read_text(self: Path, encoding: str | None = None, errors: str | None = None) -> str:
        nonlocal calls
        if self == job_file:
            calls += 1
            if calls <= 2:
                raise PermissionError(13, "sharing violation")
        return real_read_text(self, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", flaky_read_text)
    monkeypatch.setattr(time, "sleep", sleeps.append)

    jm = web_mod.JobManager(jobs_dir=jobs_dir)
    recovered = jm.get_job("job-win-race")
    assert recovered is not None
    assert recovered["job_id"] == "job-win-race"
    assert recovered["status"] == "interrupted"
    assert calls == 3
    assert sleeps == [0.01, 0.02]

    # Persistent PermissionError stops cleanly after 5 attempts without crashing JobManager init.
    calls = 0
    sleeps.clear()

    def always_locked(self: Path, encoding: str | None = None, errors: str | None = None) -> str:
        nonlocal calls
        if self == job_file:
            calls += 1
            raise PermissionError(13, "still locked")
        return real_read_text(self, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", always_locked)
    jm_exhausted = web_mod.JobManager(jobs_dir=jobs_dir)
    assert jm_exhausted.get_job("job-win-race") is None
    assert calls == 5
    assert sleeps == [0.01, 0.02, 0.04, 0.08]
