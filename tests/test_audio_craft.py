"""Tests for HawEdit vNext Section 3E Audio Craft & Ballium Guarded Cut Picker."""

from __future__ import annotations

import itertools
import math
import struct
import wave
from array import array
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from numpy.typing import NDArray

from hawedit.audio_craft import (
    AudioCraftError,
    NarrativeBeat,
    blend_audio_splice,
    extract_local_room_tone,
    measure_true_peak_dbfs,
    plan_stem_beat_breakpoints,
    snap_cut_guarded,
    solve_audio_splice,
    wpe_dereverb_numpy,
)
from hawedit.transcripts import Word
from hawedit.v8.story_editor import (
    MultiCutStoryRecipe,
    WordSpan,
    compile_story_to_assembly_spans,
    snap_cut_to_rms_valley,
)


def _write_mono_wav(path: Path, samples: list[int], *, sr: int = 16_000) -> Path:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return path


def _make_family_waveform(
    family: str, seed: int, *, sr: int = 16_000, dur_s: float = 1.0
) -> list[int]:
    """Generate deterministic int16 synthetic waveforms across four acoustic families."""
    rng = np.random.default_rng(seed)
    n = int(round(sr * dur_s))
    t = np.arange(n, dtype=np.float64) / float(sr)
    phase0 = float(rng.uniform(0.0, 2.0 * math.pi))

    if family == "sine":
        freq = float(rng.choice([211.0, 317.0, 440.0, 523.0, 659.0]))
        sig = 12_000.0 * np.sin(2.0 * math.pi * freq * t + phase0)
    elif family == "speech_am":
        f0 = float(rng.uniform(115.0, 175.0))
        carrier = (
            0.50 * np.sin(2.0 * math.pi * f0 * t + phase0)
            + 0.30 * np.sin(2.0 * math.pi * 2.0 * f0 * t + 0.7 * phase0)
            + 0.15 * np.sin(2.0 * math.pi * 5.0 * f0 * t + 1.3 * phase0)
            + 0.05 * np.sin(2.0 * math.pi * 11.0 * f0 * t)
        )
        # Syllabic envelope with a natural dip near 0.5 s.
        env = 0.25 + 0.75 * (1.0 - 0.65 * np.exp(-(((t - 0.5) / 0.045) ** 2)))
        sig = 11_000.0 * env * carrier
    elif family == "transient":
        freq = float(rng.uniform(280.0, 580.0))
        burst = np.where(t >= 0.42, np.exp(-(t - 0.42) / 0.055), 0.12)
        carrier = np.sin(2.0 * math.pi * freq * t + phase0) + 0.4 * np.sin(
            2.0 * math.pi * 2.31 * freq * t + 0.5
        )
        sig = 13_000.0 * burst * carrier
    elif family == "multi_tone":
        freqs = (173.0, 419.0, 887.0, 1433.0)
        amps = (0.40, 0.30, 0.20, 0.10)
        sig = np.zeros(n, dtype=np.float64)
        for idx, (f, a) in enumerate(zip(freqs, amps, strict=True)):
            sig += a * np.sin(2.0 * math.pi * f * t + phase0 * (idx + 1) * 0.63)
        sig *= 12_000.0
    else:
        raise ValueError(f"Unknown family {family}")

    clipped = np.clip(np.rint(sig), -32_767, 32_767).astype(np.int16)
    return [int(v) for v in clipped]


class TestGuardedCutPicker:
    """Ballium's frozen Guarded Cut Picker + story_editor integration tests."""

    def test_stock_mode_matches_legacy_snap_cut_to_rms_valley_bit_for_bit(self) -> None:
        sr = 16_000
        for family_idx, family in enumerate(("sine", "speech_am", "transient", "multi_tone")):
            samples = _make_family_waveform(family, seed=100 + family_idx, sr=sr)
            pcm_arr = array("h", samples)
            for target_ms in (240, 480, 500, 515, 760):
                legacy = snap_cut_to_rms_valley(
                    pcm_arr,
                    sr,
                    target_ms,
                    min_ms=100,
                    max_ms=900,
                    search_radius_ms=40,
                    window_ms=10,
                    step_ms=5,
                )
                stock_via_editor = snap_cut_to_rms_valley(
                    pcm_arr,
                    sr,
                    target_ms,
                    min_ms=100,
                    max_ms=900,
                    search_radius_ms=40,
                    window_ms=10,
                    step_ms=5,
                    cut_picker_mode="stock",
                )
                stock_direct = snap_cut_guarded(
                    pcm_arr,
                    sr,
                    target_ms,
                    min_ms=100,
                    max_ms=900,
                    search_radius_ms=40,
                    rms_window_ms=10,
                    step_ms=5,
                    mode="stock",
                )
                assert legacy == stock_via_editor == stock_direct.snapped_ms
                assert stock_direct.mode == "stock"

    def test_guarded_reduces_splice_jump_ge_40pct_and_caps_rms_at_1_10x(self) -> None:
        sr = 16_000
        families = ("sine", "speech_am", "transient", "multi_tone")
        stock_jumps: list[float] = []
        guarded_jumps: list[float] = []
        max_rms_increase_ratio = 0.0

        for pair_idx in range(32):
            fam_a = families[pair_idx % len(families)]
            fam_b = families[(pair_idx + 1) % len(families)]
            wav_a = _make_family_waveform(fam_a, seed=1_000 + pair_idx * 2, sr=sr)
            wav_b = _make_family_waveform(fam_b, seed=1_001 + pair_idx * 2, sr=sr)
            target_a = 480 + (pair_idx % 5) * 7
            target_b = 490 + (pair_idx % 4) * 9

            stock_a = snap_cut_guarded(
                wav_a,
                sr,
                target_a,
                min_ms=200,
                max_ms=800,
                window_ms=40,
                rms_window_ms=10,
                mode="stock",
            )
            stock_b = snap_cut_guarded(
                wav_b,
                sr,
                target_b,
                min_ms=200,
                max_ms=800,
                window_ms=40,
                rms_window_ms=10,
                mode="stock",
            )
            guard_a = snap_cut_guarded(
                wav_a,
                sr,
                target_a,
                min_ms=200,
                max_ms=800,
                window_ms=40,
                rms_window_ms=10,
                mode="guarded",
                rms_cap_ratio=1.10,
            )
            guard_b = snap_cut_guarded(
                wav_b,
                sr,
                target_b,
                min_ms=200,
                max_ms=800,
                window_ms=40,
                rms_window_ms=10,
                mode="guarded",
                rms_cap_ratio=1.10,
            )

            # Hard invariant: guarded NEVER exceeds 1.10x quietest local RMS on any endpoint.
            for res, stock_res in ((guard_a, stock_a), (guard_b, stock_b)):
                assert res.mode == "guarded"
                assert res.local_rms <= 1.10 * res.min_local_rms + 1e-9
                assert res.rms_ratio <= 1.10 + 1e-9
                if stock_res.local_rms > 0.0:
                    max_rms_increase_ratio = max(
                        max_rms_increase_ratio, res.local_rms / stock_res.local_rms
                    )

            idx_sa = (stock_a.snapped_ms * sr) // 1000
            idx_sb = (stock_b.snapped_ms * sr) // 1000
            idx_ga = (guard_a.snapped_ms * sr) // 1000
            idx_gb = (guard_b.snapped_ms * sr) // 1000

            stock_jumps.append(abs(wav_a[idx_sa - 1] - wav_b[idx_sb]))
            guarded_jumps.append(abs(wav_a[idx_ga - 1] - wav_b[idx_gb]))

        mean_stock_jump = sum(stock_jumps) / len(stock_jumps)
        mean_guarded_jump = sum(guarded_jumps) / len(guarded_jumps)
        reduction = 1.0 - (mean_guarded_jump / mean_stock_jump)

        assert reduction >= 0.40, (
            f"Expected >= 40% mean one-sample splice jump reduction, got {reduction:.1%} "
            f"(stock={mean_stock_jump:.1f}, guarded={mean_guarded_jump:.1f})"
        )
        assert max_rms_increase_ratio <= 1.10 + 1e-6

    def test_guarded_blocks_unrestricted_loud_zero_crossing_escape(self) -> None:
        sr = 16_000
        # Build a 1.0 s signal:
        # - Quiet DC-offset valley near 500 ms: amp 100 (RMS=100, pre_cut_abs=100 -> score=200)
        # - Louder plateau around 520 ms: amplitude 160 (RMS=160 = 1.6x valley), EXCEPT
        #   exact zero at the pre-cut sample for 520 ms (score=160 < 200!).
        samples = [500] * sr
        for i in range(int(0.490 * sr), int(0.510 * sr)):
            samples[i] = 100
        for i in range(int(0.510 * sr), int(0.535 * sr)):
            samples[i] = 160
        samples[(520 * sr) // 1000 - 1] = 0

        unrestricted = snap_cut_guarded(
            samples,
            sr,
            505,
            min_ms=460,
            max_ms=550,
            window_ms=40,
            rms_window_ms=10,
            mode="unrestricted",
        )
        guarded = snap_cut_guarded(
            samples,
            sr,
            505,
            min_ms=460,
            max_ms=550,
            window_ms=40,
            rms_window_ms=10,
            mode="guarded",
            rms_cap_ratio=1.10,
        )
        assert unrestricted.snapped_ms == 520
        assert unrestricted.rms_ratio > 1.10
        assert guarded.snapped_ms != 520
        assert guarded.rms_ratio <= 1.10 + 1e-9

    def test_guarded_handles_zero_min_rms_and_invalid_inputs(self) -> None:
        sr = 16_000
        # Complete digital silence in [480..520] ms -> min_local_rms == 0.0.
        samples = [5_000] * sr
        for i in range(int(0.480 * sr), int(0.520 * sr)):
            samples[i] = 0

        res = snap_cut_guarded(samples, sr, 500, min_ms=450, max_ms=550, mode="guarded")
        assert res.min_local_rms == 0.0
        assert res.local_rms == 0.0
        assert res.rms_ratio == 1.0
        assert res.pre_cut_abs == 0.0

        with pytest.raises(AudioCraftError):
            snap_cut_guarded([], sr, 100)
        with pytest.raises(AudioCraftError):
            snap_cut_guarded(samples, 0, 100)
        with pytest.raises(AudioCraftError):
            snap_cut_guarded(samples, sr, 100, rms_cap_ratio=0.95)
        with pytest.raises(AudioCraftError):
            snap_cut_guarded(samples, sr, 100, mode="invalid")  # type: ignore[arg-type]
        with pytest.raises(AudioCraftError):
            snap_cut_guarded(np.zeros((100, 2)), sr, 50)
        with pytest.raises(AudioCraftError):
            snap_cut_guarded([0.0, float("nan"), 0.0], sr, 0)

    def test_guarded_accepts_numpy_int16_without_overflow_and_float32(self) -> None:
        sr = 16_000
        # High-amplitude int16 (near +/-30,000) would overflow naive int16*int16 squaring!
        t = np.arange(sr, dtype=np.float64) / float(sr)
        sig_i16 = np.rint(30_000.0 * np.sin(2.0 * math.pi * 317.0 * t + 0.7)).astype(np.int16)
        sig_f32 = (sig_i16.astype(np.float64) / 32_768.0).astype(np.float32)

        res_i16 = snap_cut_guarded(sig_i16, sr, 500, min_ms=400, max_ms=600, mode="guarded")
        res_f32 = snap_cut_guarded(sig_f32, sr, 500, min_ms=400, max_ms=600, mode="guarded")

        assert res_i16.snapped_ms == res_f32.snapped_ms
        assert res_i16.rms_ratio <= 1.10 + 1e-9
        assert res_i16.local_rms > 15_000.0  # proves no int16 wraparound

    def test_story_editor_out_of_buffer_parity_between_stock_and_guarded(self) -> None:
        sr = 16_000
        samples = [500] * sr  # 1000 ms buffer
        # Search grid [1100, 1300] lies strictly beyond buffer end: stock, guarded, and
        # unrestricted must all preserve the same boundary-clamped timestamp without crashing.
        stock = snap_cut_to_rms_valley(
            samples, sr, target_ms=1200, min_ms=1100, max_ms=1300, cut_picker_mode="stock"
        )
        guarded = snap_cut_to_rms_valley(
            samples, sr, target_ms=1200, min_ms=1100, max_ms=1300, cut_picker_mode="guarded"
        )
        unrestricted = snap_cut_to_rms_valley(
            samples, sr, target_ms=1200, min_ms=1100, max_ms=1300, cut_picker_mode="unrestricted"
        )
        assert stock == guarded == unrestricted == 1200

    def test_story_editor_compile_wires_cut_picker_mode(self, tmp_path: Path) -> None:
        sr = 16_000
        # 2.5 s audio with two spoken bursts and non-trivial sine phase across pause.
        t = np.arange(int(2.5 * sr), dtype=np.float64) / float(sr)
        wave_f = 600.0 * np.sin(2.0 * math.pi * 317.0 * t + 0.9)
        wave_f[int(0.30 * sr) : int(0.80 * sr)] += 9_000.0 * np.sin(
            2.0 * math.pi * 220.0 * t[int(0.30 * sr) : int(0.80 * sr)]
        )
        wave_f[int(1.40 * sr) : int(1.90 * sr)] += 9_000.0 * np.sin(
            2.0 * math.pi * 260.0 * t[int(1.40 * sr) : int(1.90 * sr)]
        )
        samples = [int(v) for v in np.clip(np.rint(wave_f), -32_767, 32_767)]
        wav_path = _write_mono_wav(tmp_path / "story.wav", samples, sr=sr)

        words = [
            Word(w="ئەمە", start_ms=300, end_ms=520, conf=0.99),
            Word(w="چیرۆکە.", start_ms=540, end_ms=800, conf=0.99),
            Word(w="دوایی", start_ms=1400, end_ms=1630, conf=0.99),
            Word(w="تەواو.", start_ms=1650, end_ms=1900, conf=0.99),
        ]
        recipe = MultiCutStoryRecipe(
            story_id="test_story_1",
            hook_title_ckb="تاقیکردنەوەی چیرۆکەکە",
            keep_spans=(
                WordSpan(start_word_idx=0, end_word_idx=1, role="hook"),
                WordSpan(start_word_idx=2, end_word_idx=3, role="payoff"),
            ),
            drop_ranges=(),
            visual_cues=(),
            rationale_ckb="تاقیکردنەوەی بڕین",
            viral_score=8.5,
        )

        tl_default = compile_story_to_assembly_spans(words, recipe, audio_wav=wav_path)
        tl_stock = compile_story_to_assembly_spans(
            words, recipe, audio_wav=wav_path, cut_picker_mode="stock"
        )
        tl_guarded = compile_story_to_assembly_spans(
            words, recipe, audio_wav=wav_path, cut_picker_mode="guarded"
        )
        assert tl_default.assembly_spans == tl_stock.assembly_spans
        assert len(tl_guarded.assembly_spans) == len(tl_stock.assembly_spans)

        # Verify guarded kept valid assembly spans covering all words.
        for sp in tl_guarded.assembly_spans:
            assert sp.source_out_ms > sp.source_in_ms

        with pytest.raises(AudioCraftError):
            compile_story_to_assembly_spans(
                words,
                recipe,
                audio_wav=wav_path,
                cut_picker_mode="bogus",  # type: ignore[arg-type]
            )
        with pytest.raises(AudioCraftError):
            snap_cut_to_rms_valley(
                samples,
                sr,
                500,
                min_ms=400,
                max_ms=600,
                cut_picker_mode="bogus",  # type: ignore[arg-type]
            )


class TestMultichannelSpliceSolver:
    """Section 3E multichannel stereo splice solver & protected-span refusal tests."""

    def test_stereo_common_delay_and_phase_alignment(self) -> None:
        sr = 16_000
        n = sr  # 1.0 s stereo
        t = np.arange(n, dtype=np.float64) / float(sr)
        # Stereo signal with distinct L/R ITD (0.4 ms delay on R) + room floor.
        left_ch = 0.25 * np.sin(2.0 * math.pi * 250.0 * t) + 0.08 * np.sin(
            2.0 * math.pi * 625.0 * t
        )
        right_ch = 0.25 * np.sin(2.0 * math.pi * 250.0 * (t - 0.0004)) + 0.08 * np.sin(
            2.0 * math.pi * 625.0 * (t - 0.0004)
        )
        stereo_a = np.stack((left_ch, right_ch), axis=1)
        # Shift stereo_b by 11 samples so naive cut at 500 ms has phase mismatch,
        # while a single common delay aligns BOTH L and R simultaneously.
        shift_samples = 11
        stereo_b = np.roll(stereo_a, shift_samples, axis=0)

        sol = solve_audio_splice(
            stereo_a,
            stereo_b,
            sr,
            left_cut_ms=500.0,
            right_cut_ms=500.0,
            min_handle_ms=10.0,
            max_handle_ms=80.0,
        )
        assert not sol.refused
        assert sol.channels == 2
        assert 10.0 <= sol.handle_ms <= 80.0
        # Zero stereo phase skew: every channel shares the exact same common delay.
        assert sol.per_channel_delays == (sol.common_delay_samples, sol.common_delay_samples)
        assert sol.boundary_jump_energy < 1e-4

        # Blending the solved stereo splice stays clean and preserves stereo shape.
        blended = blend_audio_splice(stereo_a, stereo_b, sr, solution=sol)
        assert blended.channels == 2
        assert blended.pcm.ndim == 2
        assert blended.pcm.shape[1] == 2
        assert blended.final_true_peak_dbfs <= -1.0

    def test_protected_breath_and_phoneme_avoidance_and_strict_refusal(self) -> None:
        sr = 16_000
        rng = np.random.default_rng(42)
        mono_a = rng.normal(0.0, 0.02, size=sr)
        mono_b = rng.normal(0.0, 0.02, size=sr)

        # Narrow protected breath span [485, 515] ms: solver must shift clear of it.
        sol_avoid = solve_audio_splice(
            mono_a,
            mono_b,
            sr,
            left_cut_ms=500.0,
            right_cut_ms=500.0,
            min_handle_ms=10.0,
            max_handle_ms=80.0,
            protected_spans_ms=((485.0, 515.0),),
        )
        assert not sol_avoid.refused
        assert sol_avoid.candidates_rejected_protected > 0
        half_h = sol_avoid.handle_ms / 2.0
        assert (sol_avoid.left_cut_ms + half_h <= 485.0 + 0.1) or (
            sol_avoid.left_cut_ms - half_h >= 515.0 - 0.1
        )
        assert (sol_avoid.right_cut_ms + half_h <= 485.0 + 0.1) or (
            sol_avoid.right_cut_ms - half_h >= 515.0 - 0.1
        )

        # Wide protected speech phoneme span covering entire search region -> strict refusal.
        sol_refused = solve_audio_splice(
            mono_a,
            mono_b,
            sr,
            left_cut_ms=500.0,
            right_cut_ms=500.0,
            min_handle_ms=10.0,
            max_handle_ms=80.0,
            protected_spans_ms=((380.0, 620.0),),
        )
        assert sol_refused.refused is True
        assert sol_refused.refusal_reason is not None
        assert sol_refused.recommended_handle_ms is not None
        assert sol_refused.recommended_handle_ms > 80.0

        # raise_on_refusal=True raises AudioCraftError; blend_audio_splice also refuses it.
        with pytest.raises(AudioCraftError, match="protected spans"):
            solve_audio_splice(
                mono_a,
                mono_b,
                sr,
                left_cut_ms=500.0,
                right_cut_ms=500.0,
                protected_spans_ms=((380.0, 620.0),),
                raise_on_refusal=True,
            )
        with pytest.raises(AudioCraftError, match="refused"):
            blend_audio_splice(mono_a, mono_b, sr, solution=sol_refused)

    def test_solver_prefers_matching_noise_floor_and_spectrum(self) -> None:
        sr = 16_000
        rng = np.random.default_rng(7)
        n = sr
        t = np.arange(n, dtype=np.float64) / float(sr)
        # Outgoing buffer is quiet room tone everywhere around 500 ms.
        left = rng.normal(0.0, 0.005, size=n)
        # Incoming buffer has a loud high-frequency hiss burst in [440..515] ms and
        # matching quiet room tone in [525..620] ms.
        right = rng.normal(0.0, 0.005, size=n)
        burst_s, burst_e = int(0.440 * sr), int(0.515 * sr)
        right[burst_s:burst_e] += 0.25 * np.sin(2.0 * math.pi * 3_500.0 * t[burst_s:burst_e])

        sol = solve_audio_splice(
            left,
            right,
            sr,
            left_cut_ms=500.0,
            right_cut_ms=500.0,
            min_handle_ms=10.0,
            max_handle_ms=60.0,
        )
        assert not sol.refused
        assert sol.right_cut_ms >= 520.0

    def test_solver_int16_per_side_protected_spans_and_validation_errors(self) -> None:
        sr = 16_000
        t = np.arange(sr, dtype=np.float64) / float(sr)
        stereo_i16 = np.rint(
            8_000.0
            * np.stack(
                (np.sin(2.0 * math.pi * 220.0 * t), np.sin(2.0 * math.pi * 220.0 * (t - 0.0005))),
                axis=1,
            )
        ).astype(np.int16)

        sol = solve_audio_splice(
            stereo_i16,
            stereo_i16,
            sr,
            left_cut_ms=500.0,
            right_cut_ms=500.0,
            protected_left_ms=((485.0, 515.0),),
            protected_right_ms=((440.0, 470.0),),
        )
        assert not sol.refused
        assert sol.channels == 2
        assert sol.per_channel_delays == (sol.common_delay_samples, sol.common_delay_samples)

        with pytest.raises(AudioCraftError, match="Channel mismatch"):
            solve_audio_splice(stereo_i16, stereo_i16[:, 0], sr, 500.0, 500.0)
        with pytest.raises(AudioCraftError, match="Invalid handle range"):
            solve_audio_splice(
                stereo_i16, stereo_i16, sr, 500.0, 500.0, min_handle_ms=50.0, max_handle_ms=20.0
            )
        with pytest.raises(AudioCraftError, match="outside left_pcm duration"):
            solve_audio_splice(stereo_i16, stereo_i16, sr, 1_500.0, 500.0)
        # Buffer shorter than min_handle_ms (6.25 ms < 10.0 ms) must raise buffer-too-short,
        # NOT a misleading protected-span clipping refusal.
        short_buf = np.zeros(100, dtype=np.float64)  # 6.25 ms at 16 kHz
        with pytest.raises(AudioCraftError, match="too short"):
            solve_audio_splice(
                short_buf, short_buf, sr, 3.0, 3.0, min_handle_ms=10.0, max_handle_ms=80.0
            )


class TestRoomToneAndTruePeakGuard:
    """Local room-tone extraction, equal-power crossfade, and BS.1770-5 true-peak guard."""

    def test_measure_true_peak_catches_intersample_peaks_above_0_dbtp(self) -> None:
        sr = 48_000
        # Classic ITU-R BS.1770 Fs/4 45-degree inter-sample peak test (smoothly tapered
        # ends avoid start-of-file step Gibbs ringing while preserving interior samples):
        # [+1, -1, -1, +1, ...] has 0.0 dBFS sample peak but +3.01 dBTP continuous true peak.
        n = 512
        idx = np.arange(n, dtype=np.float64)
        taper = np.ones(n, dtype=np.float64)
        ramp = 0.5 * (1.0 - np.cos(math.pi * np.arange(32, dtype=np.float64) / 32.0))
        taper[:32] = ramp
        taper[-32:] = ramp[::-1]

        isp_hot = np.cos(0.5 * math.pi * idx + 0.25 * math.pi) * math.sqrt(2.0) * taper
        assert float(np.max(np.abs(isp_hot))) == pytest.approx(1.0, abs=1e-9)
        tp_hot = measure_true_peak_dbfs(isp_hot, sr)
        assert 2.95 < tp_hot < 3.06, f"Expected ~+3.01 dBTP on Fs/4 ISP test, got {tp_hot:.3f}"

        # Half-scale version: sample peak -3.01 dBFS, true peak ~0.00 dBTP.
        isp_unit = np.cos(0.5 * math.pi * idx + 0.25 * math.pi) * taper
        tp_unit = measure_true_peak_dbfs(isp_unit, sr)
        assert -0.05 < tp_unit < 0.05

        # Exact digital silence returns -inf.
        assert measure_true_peak_dbfs(np.zeros(256, dtype=np.float64), sr) == -math.inf

    def test_equal_power_correlated_sine_overshoot_is_guarded_or_refused(self) -> None:
        sr = 48_000
        n = int(0.2 * sr)
        t = np.arange(n, dtype=np.float64) / float(sr)
        # Amplitude -2.0 dBFS (~0.794): safe individually (< -1.0 dBTP),
        # but equal-power midpoint cos(pi/4)+sin(pi/4)=sqrt(2) (+3.01 dB) overshoots to +1.0 dBTP!
        amp = 10.0 ** (-2.0 / 20.0)
        sig = amp * np.sin(2.0 * math.pi * 1_000.0 * t)
        assert measure_true_peak_dbfs(sig, sr) < -1.5

        with pytest.raises(AudioCraftError, match="exceeds ceiling"):
            blend_audio_splice(
                sig,
                sig,
                sr,
                handle_ms=40.0,
                true_peak_ceiling_dbfs=-1.0,
                on_true_peak_exceed="refuse",
            )

        res = blend_audio_splice(
            sig,
            sig,
            sr,
            handle_ms=40.0,
            true_peak_ceiling_dbfs=-1.0,
            on_true_peak_exceed="gain_guard",
        )
        assert res.raw_true_peak_dbfs > 0.5
        assert res.gain_guard_applied is True
        assert res.applied_gain_db < -1.5
        assert res.final_true_peak_dbfs <= -1.0
        assert measure_true_peak_dbfs(res.pcm, sr) <= -1.0

    def test_room_tone_never_fabricates_silence_and_bridges_cleanly(self) -> None:
        sr = 16_000
        rng = np.random.default_rng(123)
        n = sr
        pcm = rng.normal(0.0, 0.20, size=(n, 2))  # loud speech everywhere
        # Insert a real quiet room-tone interval in [700..760] ms (-46 dBFS stereo floor).
        pcm[int(0.700 * sr) : int(0.760 * sr)] = rng.normal(0.0, 0.005, size=(int(0.060 * sr), 2))
        # Insert pure digital zero in [800..860] ms (unmeasured mute, NOT room tone).
        pcm[int(0.800 * sr) : int(0.860 * sr)] = 0.0

        # Empty quiet intervals -> refuse.
        with pytest.raises(AudioCraftError, match="refusing to fabricate"):
            extract_local_room_tone(pcm, sr, (), duration_ms=100.0)
        # Only loud speech -> refuse.
        with pytest.raises(AudioCraftError, match="refusing to fabricate"):
            extract_local_room_tone(pcm, sr, ((100.0, 300.0),), duration_ms=100.0)
        # Only pure digital zero -> refuse.
        with pytest.raises(AudioCraftError, match="refusing to fabricate"):
            extract_local_room_tone(pcm, sr, ((800.0, 860.0),), duration_ms=100.0)

        # Real quiet interval extracted and tiled cleanly to 120 ms.
        rt = extract_local_room_tone(
            pcm, sr, ((100.0, 300.0), (700.0, 760.0), (800.0, 860.0)), duration_ms=120.0
        )
        assert rt.channels == 2
        assert rt.source_interval_ms == (700.0, 760.0)
        assert rt.was_tiled is True
        assert rt.pcm.shape == (int(0.120 * sr), 2)
        assert -60.0 < rt.rms_dbfs < -35.0

        # Bridging a gap without measured room tone must raise AudioCraftError.
        clip_a = pcm[: int(0.2 * sr)] * 0.5
        clip_b = pcm[int(0.2 * sr) : int(0.4 * sr)] * 0.5
        with pytest.raises(AudioCraftError, match="refusing to fabricate"):
            blend_audio_splice(clip_a, clip_b, sr, handle_ms=20.0, bridge_gap_ms=40.0)

        bridged = blend_audio_splice(
            clip_a, clip_b, sr, handle_ms=20.0, bridge_gap_ms=40.0, room_tone=rt
        )
        assert bridged.room_tone_used is True
        assert bridged.bridge_gap_ms == 40.0
        assert bridged.final_true_peak_dbfs <= -1.0

        # Direct equal-power blend WITH room-tone arch fill (bridge_gap_ms=0.0) + mismatch checks.
        filled = blend_audio_splice(
            clip_a, clip_b, sr, handle_ms=20.0, bridge_gap_ms=0.0, room_tone=rt, room_tone_mix=0.5
        )
        assert filled.room_tone_used is True
        assert filled.final_true_peak_dbfs <= -1.0
        with pytest.raises(AudioCraftError, match="channel count"):
            blend_audio_splice(clip_a[:, 0], clip_b[:, 0], sr, handle_ms=20.0, room_tone=rt)
        with pytest.raises(AudioCraftError, match="sample_rate"):
            blend_audio_splice(clip_a, clip_b, 48_000, handle_ms=20.0, room_tone=rt)

        # Non-finite cut timestamps and SpliceSolution channel mismatch must raise AudioCraftError.
        with pytest.raises(AudioCraftError, match="left_cut_ms"):
            blend_audio_splice(clip_a, clip_b, sr, handle_ms=20.0, left_cut_ms=float("nan"))
        with pytest.raises(AudioCraftError, match="right_cut_ms"):
            blend_audio_splice(clip_a, clip_b, sr, handle_ms=20.0, right_cut_ms=float("inf"))

        stereo_sol = solve_audio_splice(clip_a, clip_b, sr, left_cut_ms=100.0, right_cut_ms=100.0)
        assert not stereo_sol.refused and stereo_sol.channels == 2
        with pytest.raises(AudioCraftError, match="SpliceSolution channel count"):
            blend_audio_splice(clip_a[:, 0], clip_b[:, 0], sr, solution=stereo_sol)


class TestWpeDereverb:
    """Weight-free pure-NumPy multichannel NARA-WPE dereverberation tests."""

    def test_wpe_reduces_synthetic_late_echo_energy_and_reports_rtf(self) -> None:
        sr = 16_000
        dur_s = 2.0
        n = int(sr * dur_s)
        t = np.arange(n, dtype=np.float64) / float(sr)

        # Clean speech-like bursts separated by silent intervals where late echoes stand out.
        clean = np.zeros(n, dtype=np.float64)
        burst_starts_s = (0.10, 0.50, 0.90, 1.30, 1.65)
        burst_len_s = 0.12
        for idx, bs in enumerate(burst_starts_s):
            i0 = int(bs * sr)
            i1 = int((bs + burst_len_s) * sr)
            tb = t[i0:i1] - bs
            env = np.sin(math.pi * tb / burst_len_s)
            f0 = 150.0 + 25.0 * idx
            clean[i0:i1] = env * (
                0.55 * np.sin(2.0 * math.pi * f0 * tb)
                + 0.30 * np.sin(2.0 * math.pi * 2.1 * f0 * tb + 0.4)
                + 0.15 * np.sin(2.0 * math.pi * 4.3 * f0 * tb + 0.9)
            )

        # Synthetic RIR with strong late echoes past delay*hop = 3*128/16000 = 24 ms.
        rir_len = int(0.18 * sr)
        rir = np.zeros(rir_len, dtype=np.float64)
        rir[0] = 1.0
        for echo_ms, gain in ((40, 0.55), (65, -0.45), (95, 0.35), (125, -0.25), (155, 0.18)):
            rir[int(echo_ms * sr / 1000)] = gain

        reverb_mono = np.convolve(clean, rir, mode="full")[:n]

        res_mono = wpe_dereverb_numpy(
            reverb_mono, sr, taps=12, delay=3, iterations=3, fft_size=512, hop_size=128
        )
        assert res_mono.pcm.shape == (n,)
        assert res_mono.channels == 1
        assert bool(np.all(np.isfinite(res_mono.pcm)))
        assert res_mono.wall_s > 0.0
        assert res_mono.audio_s == pytest.approx(dur_s, abs=1e-9)
        assert res_mono.rtf == pytest.approx(res_mono.wall_s / res_mono.audio_s, rel=1e-9)

        # Measure Direct-to-Late-Echo ratio across direct burst windows vs late-tail windows.
        direct_mask = np.zeros(n, dtype=bool)
        tail_mask = np.zeros(n, dtype=bool)
        for bs in burst_starts_s:
            direct_mask[int(bs * sr) : int((bs + burst_len_s) * sr)] = True
            tail_mask[int((bs + burst_len_s + 0.03) * sr) : int((bs + burst_len_s + 0.16) * sr)] = (
                True
            )

        def _drr_db(sig: NDArray[np.floating[Any]]) -> float:
            e_dir = float(np.mean(sig[direct_mask] ** 2))
            e_tail = float(np.mean(sig[tail_mask] ** 2))
            return 10.0 * math.log10(max(e_dir, 1e-12) / max(e_tail, 1e-12))

        drr_before = _drr_db(reverb_mono)
        drr_after = _drr_db(res_mono.pcm)
        assert drr_after - drr_before >= 3.0, (
            f"Expected >= 3.0 dB DRR improvement from WPE, got {drr_after - drr_before:.2f} dB "
            f"(before={drr_before:.2f}, after={drr_after:.2f})"
        )

        # Also verify 2-channel multichannel mode preserves shape & suppresses late echo.
        rir_r = rir.copy()
        rir_r[int(48 * sr / 1000)] = 0.42
        reverb_stereo = np.stack((reverb_mono, np.convolve(clean, rir_r, mode="full")[:n]), axis=1)
        res_stereo = wpe_dereverb_numpy(
            reverb_stereo, sr, taps=10, delay=3, iterations=3, fft_size=512, hop_size=128
        )
        assert res_stereo.pcm.shape == (n, 2)
        assert res_stereo.channels == 2
        assert bool(np.all(np.isfinite(res_stereo.pcm)))
        assert _drr_db(res_stereo.pcm[:, 0]) > drr_before + 3.0

        # Also verify psd_context > 0 temporal smoothing and int16 input normalization.
        res_ctx = wpe_dereverb_numpy(
            np.rint(np.clip(reverb_mono * 16_000.0, -32_767, 32_767)).astype(np.int16),
            sr,
            taps=12,
            delay=3,
            iterations=3,
            psd_context=1,
        )
        assert res_ctx.pcm.shape == (n,)
        assert bool(np.all(np.isfinite(res_ctx.pcm)))
        assert _drr_db(res_ctx.pcm) > drr_before + 3.0

    def test_wpe_validation_fail_stop(self) -> None:
        with pytest.raises(AudioCraftError):
            wpe_dereverb_numpy(np.zeros(200), 16_000, delay=5, hop_size=128)
        with pytest.raises(AudioCraftError):
            wpe_dereverb_numpy(np.zeros(4_096), 16_000, taps=0)
        with pytest.raises(AudioCraftError):
            wpe_dereverb_numpy(np.zeros(4_096), 16_000, fft_size=101)
        bad = np.zeros(4_096)
        bad[10] = float("nan")
        with pytest.raises(AudioCraftError):
            wpe_dereverb_numpy(bad, 16_000)

        # Linearly dependent identical stereo channels with vanishing reg_eps must raise
        # AudioCraftError (never leak raw numpy.linalg.LinAlgError).
        rng = np.random.default_rng(9)
        ch = rng.normal(0.0, 0.2, size=8_192)
        dup_stereo = np.stack((ch, ch), axis=1)
        with pytest.raises(AudioCraftError, match="singular"):
            wpe_dereverb_numpy(dup_stereo, 16_000, taps=10, delay=3, iterations=2, reg_eps=1e-30)


class TestStemBeatBreakpoints:
    """Beat-aligned music-stem automation & speech-intelligibility floor tests."""

    def test_breakpoints_monotonic_deterministic_and_respect_speech_floor(self) -> None:
        beats = (
            NarrativeBeat(kind="hook", start_ms=0, end_ms=3_000, intensity=1.0, speech_active=True),
            NarrativeBeat(
                kind="setup", start_ms=3_500, end_ms=12_000, intensity=0.8, speech_active=True
            ),
            NarrativeBeat(
                kind="escalation", start_ms=12_500, end_ms=22_000, intensity=0.9, speech_active=True
            ),
            NarrativeBeat(
                kind="payoff", start_ms=22_500, end_ms=28_000, intensity=1.0, speech_active=True
            ),
            NarrativeBeat(
                kind="laugh", start_ms=28_500, end_ms=30_000, intensity=1.0, speech_active=False
            ),
        )
        speech_intervals = ((0, 3_000), (3_500, 12_000), (12_500, 22_000), (22_500, 28_000))

        plan1 = plan_stem_beat_breakpoints(
            beats,
            duration_ms=32_000,
            speech_bed_ceiling_db=-18.0,
            speech_intelligibility_margin_db=18.0,
            speech_intervals_ms=speech_intervals,
        )
        plan2 = plan_stem_beat_breakpoints(
            list(reversed(beats)),
            duration_ms=32_000,
            speech_bed_ceiling_db=-18.0,
            speech_intelligibility_margin_db=18.0,
            speech_intervals_ms=speech_intervals,
        )
        assert plan1 == plan2
        assert plan1.breakpoints[0].at_ms == 0
        assert plan1.breakpoints[-1].at_ms == 32_000
        assert len(plan1.pairs) == len(plan1.breakpoints)

        # Strictly monotonic timestamps and global gain bounds.
        times = [bp.at_ms for bp in plan1.breakpoints]
        assert all(a < b for a, b in itertools.pairwise(times))
        for bp in plan1.breakpoints:
            assert plan1.min_gain_db <= bp.gain_db <= plan1.max_gain_db
            in_speech = any(s <= bp.at_ms <= e for s, e in speech_intervals)
            if in_speech:
                assert bp.gain_db <= -18.0

        # Non-speech laugh breathes above setup's tucked speech bed while staying <= max_gain_db.
        setup_gain = next(bp.gain_db for bp in plan1.breakpoints if bp.beat_kind == "setup")
        laugh_gain = next(bp.gain_db for bp in plan1.breakpoints if bp.beat_kind == "laugh")
        assert laugh_gain > setup_gain
        assert laugh_gain <= plan1.max_gain_db

        # Empty beats and adjacent zero-gap beats stay strictly monotonic & speech-safe.
        empty_plan = plan_stem_beat_breakpoints((), duration_ms=5_000)
        assert empty_plan.pairs == ((0, -26.0), (5_000, -26.0))

        touching = (
            NarrativeBeat(kind="hook", start_ms=0, end_ms=3_000, speech_active=True),
            NarrativeBeat(kind="laugh", start_ms=3_000, end_ms=5_000, speech_active=False),
            NarrativeBeat(kind="payoff", start_ms=5_000, end_ms=8_000, speech_active=True),
        )
        touch_plan = plan_stem_beat_breakpoints(
            touching, duration_ms=8_000, speech_intervals_ms=((0, 3_000), (5_000, 8_000))
        )
        touch_times = [bp.at_ms for bp in touch_plan.breakpoints]
        assert all(a < b for a, b in itertools.pairwise(touch_times))
        for bp in touch_plan.breakpoints:
            if bp.at_ms <= 3_000 or bp.at_ms >= 5_000:
                assert bp.gain_db <= -18.0

    def test_stem_plan_enforces_interpolated_speech_ceiling_on_ramps_and_tight_gaps(self) -> None:
        def _interp_at(pairs: tuple[tuple[int, float], ...], t_ms: float) -> float:
            for (t0, g0), (t1, g1) in itertools.pairwise(pairs):
                if t0 <= t_ms <= t1:
                    frac = (t_ms - t0) / float(t1 - t0)
                    return g0 + frac * (g1 - g0)
            raise AssertionError(f"Timestamp {t_ms} outside plan bounds")

        # Case A: release ramp into speech interval starting 50 ms after non-speech payoff.
        plan_a = plan_stem_beat_breakpoints(
            (NarrativeBeat(kind="payoff", start_ms=2_000, end_ms=4_000, speech_active=False),),
            duration_ms=8_000,
            ramp_ms=150,
            speech_intervals_ms=((4_050, 8_000),),
        )
        times_a = [bp.at_ms for bp in plan_a.breakpoints]
        assert all(a < b for a, b in itertools.pairwise(times_a))
        for t_check in (4_050, 4_075, 4_100, 4_150, 6_000, 8_000):
            assert _interp_at(plan_a.pairs, t_check) <= -18.0 + 1e-6

        # Case B: tight inter-beat gap (< ramp_ms) containing active speech [2010, 2090].
        plan_b = plan_stem_beat_breakpoints(
            (
                NarrativeBeat(kind="payoff", start_ms=1_000, end_ms=2_000, speech_active=False),
                NarrativeBeat(kind="hook", start_ms=2_100, end_ms=3_000, speech_active=False),
            ),
            duration_ms=4_000,
            ramp_ms=150,
            speech_intervals_ms=((2_010, 2_090),),
        )
        times_b = [bp.at_ms for bp in plan_b.breakpoints]
        assert all(a < b for a, b in itertools.pairwise(times_b))
        for t_check in range(2_010, 2_091, 10):
            assert _interp_at(plan_b.pairs, float(t_check)) <= -18.0 + 1e-6

    def test_stem_plan_validation_fail_stop(self) -> None:
        with pytest.raises(AudioCraftError):
            NarrativeBeat(kind="invalid", start_ms=0, end_ms=1000)  # type: ignore[arg-type]
        with pytest.raises(AudioCraftError):
            NarrativeBeat(kind="hook", start_ms=1000, end_ms=500)
        with pytest.raises(AudioCraftError):
            NarrativeBeat(kind="hook", start_ms=0, end_ms=1000, intensity=1.5)

        overlapping = (
            NarrativeBeat(kind="hook", start_ms=0, end_ms=3000),
            NarrativeBeat(kind="setup", start_ms=2500, end_ms=5000),
        )
        with pytest.raises(AudioCraftError, match="Overlapping"):
            plan_stem_beat_breakpoints(overlapping, duration_ms=10_000)

        with pytest.raises(AudioCraftError, match="duration_ms"):
            plan_stem_beat_breakpoints(
                (NarrativeBeat(kind="payoff", start_ms=4000, end_ms=12000),), duration_ms=10_000
            )
        with pytest.raises(AudioCraftError, match="speech_intelligibility_margin_db"):
            plan_stem_beat_breakpoints((), duration_ms=5_000, speech_intelligibility_margin_db=6.0)
        with pytest.raises(AudioCraftError, match="max_gain_db"):
            plan_stem_beat_breakpoints((), duration_ms=5_000, max_gain_db=1.0)

    def test_audit271_audio_craft_numerical_and_validation_regressions(self) -> None:
        """#271 #15, #16, #17, #25 regressions across snap_cut, stem plan, splice floor, WPE."""
        # #271 #15a: stock 5e-7 tie within 1e-6 of 0.0 valley yields finite rms_ratio (never inf).
        sr = 1_000
        samples = [0.0] * sr
        samples[500] = 5e-7 * math.sqrt(10.0)  # window rms ~ 5e-7 <= 1e-6 tie at target_ms=500
        res_stock = snap_cut_guarded(
            samples, sr, 500, min_ms=480, max_ms=520, window_ms=20, rms_window_ms=10, mode="stock"
        )
        assert res_stock.min_local_rms == 0.0
        assert math.isfinite(res_stock.rms_ratio)

        # #271 #15b: unrestricted with win_n=1 silent valley + loud pre-cut yields finite rms_ratio.
        samples_unr = [0.0] * 100
        samples_unr[48] = 10.0  # pre-cut for idx=49 (490ms) -> rms=0, pre_cut_abs=10 -> score=10
        samples_unr[50] = 1.0  # idx=50 (500ms) -> rms=1, pre_cut_abs=0 -> score=1 < 10
        res_unr = snap_cut_guarded(
            samples_unr,
            100,
            500,
            min_ms=480,
            max_ms=520,
            window_ms=20,
            rms_window_ms=10,
            step_ms=10,
            mode="unrestricted",
        )
        assert res_unr.min_local_rms == 0.0
        assert math.isfinite(res_unr.rms_ratio)

        # #271 #15c: 1e200 overflow raises AudioCraftError (never leaks inf/nan).
        with pytest.raises(AudioCraftError, match="overflow"):
            snap_cut_guarded([1e200] * 1_000, 1_000, 500, min_ms=480, max_ms=520)

        # #271 #15d: negative min_ms / max_ms rejected fail-fast with AudioCraftError.
        with pytest.raises(AudioCraftError, match="min_ms"):
            snap_cut_guarded([0.0] * 1_000, 1_000, 0, min_ms=-100, max_ms=-50)
        with pytest.raises(AudioCraftError, match="max_ms"):
            snap_cut_guarded([0.0] * 1_000, 1_000, 0, min_ms=0, max_ms=-10)

        # #271 #16: plan_stem_beat_breakpoints NEVER rounds UP past effective_speech_ceiling!
        ceil_db = -18.6004
        plan = plan_stem_beat_breakpoints(
            (NarrativeBeat(kind="payoff", start_ms=1_000, end_ms=3_000, speech_active=True),),
            duration_ms=5_000,
            speech_bed_ceiling_db=ceil_db,
            speech_intelligibility_margin_db=18.0,
            speech_intervals_ms=((1_000, 3_000),),
        )
        for bp in plan.breakpoints:
            if 1_000 <= bp.at_ms <= 3_000:
                assert bp.gain_db <= ceil_db, f"Breakpoint {bp} exceeded hard ceiling {ceil_db}"

        # #271 #17: solve_audio_splice & blend_audio_splice share unified max(4, round(...)) floor.
        tiny_buf = np.zeros(3, dtype=np.float64)
        with pytest.raises(AudioCraftError, match="shorter than handle"):
            blend_audio_splice(tiny_buf, tiny_buf, 1_000, handle_ms=2.0)
        buf_a = np.linspace(0.0, 0.05, 40, dtype=np.float64)
        buf_b = np.linspace(0.05, 0.0, 40, dtype=np.float64)
        sol_tiny = solve_audio_splice(
            buf_a,
            buf_b,
            1_000,
            left_cut_ms=20.0,
            right_cut_ms=20.0,
            min_handle_ms=2.0,
            max_handle_ms=2.0,
        )
        assert not sol_tiny.refused
        blended_tiny = blend_audio_splice(buf_a, buf_b, 1_000, solution=sol_tiny)
        assert blended_tiny.pcm.shape[0] > 0

        # #271 #25a: NarrativeBeat rejects bool start_ms / end_ms / intensity.
        with pytest.raises(AudioCraftError, match="start_ms"):
            NarrativeBeat(kind="hook", start_ms=False, end_ms=1_000)
        with pytest.raises(AudioCraftError, match="end_ms"):
            NarrativeBeat(kind="hook", start_ms=0, end_ms=True)
        with pytest.raises(AudioCraftError, match="intensity"):
            NarrativeBeat(kind="hook", start_ms=0, end_ms=1_000, intensity=True)

        # #271 #25b: wpe_dereverb_numpy fails loudly on 1e160 obs_power overflow.
        with pytest.raises(AudioCraftError, match="overflow"):
            wpe_dereverb_numpy(np.full(4_096, 1e160, dtype=np.float64), 16_000)
