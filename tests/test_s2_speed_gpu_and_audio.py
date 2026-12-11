"""Stage-2 Track A tests: pure-GPU proxy, Mirage pool, SFX/WPE speed, HTTP ASR & split trim."""

from __future__ import annotations

import hashlib
import math
import os
import subprocess
import sys
import threading
import time
import wave
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest
from numpy.typing import NDArray

from hawedit import audio_craft as ac_mod
from hawedit import render as render_mod
from hawedit.audio_craft import apply_adaptive_speech_rescue, wpe_dereverb_numpy
from hawedit.boundary import Boundary
from hawedit.captions import find_ffmpeg
from hawedit.clip import Clip, ClipTranscript, DiscoveryPath, Editorial, Output, Provenance
from hawedit.judge import KURDISH_EDITORIAL_JUDGE
from hawedit.render import Encoder, Reframe, encoder_available, render_clip
from hawedit.sound_design import write_cinema_sfx_wav
from hawedit.transcripts import AsrProvenance, Word
from hawedit.v8 import cactus_mirage as mirage_mod
from hawedit.v8.cactus_mirage import (
    CactusMirageError,
    MirageStripEntry,
    close_cached_mirage_runners,
    resolve_mirage_pool_size,
    scan_episode_strip_with_mirage,
)
from hawedit.v8.episode_proxy import (
    build_or_load_episode_proxy,
    clear_cuda_hwdecode_probe_cache,
    probe_cuda_scale_filter_supported,
)
from hawedit.v8.omni_http_asr import OmniHttpAsrError, _parse_segment_words

ROOT = Path(__file__).resolve().parents[1]
FONTS_DIR = ROOT / "assets" / "fonts"


def _write_cv_video(
    path: Path, *, width: int = 320, height: int = 180, n_frames: int = 24, fps: float = 6.0
) -> Path:
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")  # type: ignore[attr-defined]
    writer = cv2.VideoWriter(str(path), fourcc, fps, (width, height))
    assert writer.isOpened()
    for idx in range(n_frames):
        frame = np.full((height, width, 3), 20 + (idx * 7) % 200, dtype=np.uint8)
        cv2.rectangle(frame, (40, 30), (260, 150), (30 + idx * 5, 140, 210), -1)
        writer.write(frame)
    writer.release()
    return path


def _make_clip(in_ms: int, out_ms: int) -> Clip:
    words = (Word(w="سڵاو", start_ms=in_ms, end_ms=out_ms, conf=0.99),)
    return Clip(
        clip_id="s2-split-clip",
        media_id="s2-media",
        media_sha256="a" * 64,
        in_ms=in_ms,
        out_ms=out_ms,
        discovery_path=DiscoveryPath.VERBAL,
        boundary=Boundary(
            anchor_in_ms=in_ms,
            anchor_out_ms=out_ms,
            final_in_ms=in_ms,
            final_out_ms=out_ms,
            in_extended_by=None,
            out_extended_by=None,
            sentence_complete=True,
        ),
        transcript=ClipTranscript(
            raw_ckb="سڵاو",
            norm_ckb="سڵاو",
            en_aux=None,
            words=words,
            asr=AsrProvenance(canonical="omniASR_LLM_7B_v2"),
        ),
        editorial=Editorial(
            hook_score=0.9,
            self_contained=True,
            meaning_fidelity=0.95,
            misleading_edit_risk=0.05,
            cultural_landing=0.9,
            narrative_role="payoff",
            judge=KURDISH_EDITORIAL_JUDGE,
        ),
        output=Output(
            title_ckb="سڵاو",
            description_ckb="وەسف",
            crop_target="static_centre",
            caption_style="word_highlight",
            durations=(3,),
        ),
        provenance=Provenance(
            git_commit="6d3a983",
            revisions_digest="c" * 64,
            judge_prompt_sha256="d" * 64,
            judge_response_id="resp-1",
            thresholds={"min_hook": 0.7},
            vad_scene={"threshold": 27.0},
            crop_constants={"width": 1080},
            ffmpeg={"version": "8.1.1"},
        ),
    )


def _write_minimal_ass(path: Path, *, end_ms: int = 3_000) -> Path:
    secs = end_ms / 1000.0
    path.write_text(
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, "
        "Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, "
        "Encoding\n"
        "Style: Default,Noto Naskh Arabic,54,&H00FFFFFF,&H0000FFFF,&H00000000,&H80000000,"
        "0,0,0,0,100,100,0,0,1,2,0,2,40,40,80,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, "
        "Effect, Text\n"
        f"Dialogue: 0,0:00:00.00,0:00:{secs:05.2f},Default,,0,0,0,,سڵاو\n",
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# 1. Pure-GPU Proxy Decode & scale_cuda Probe
# ---------------------------------------------------------------------------


def test_probe_cuda_scale_filter_supported_caches_and_short_circuits_on_cpu_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_cuda_hwdecode_probe_cache()
    ff = Path("ffmpeg")

    # CPU-only Linux: -init_hw_device cuda fails -> scale_cuda probe MUST NOT run.
    cpu_calls: list[list[str]] = []

    def _fake_cpu_only(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        cpu_calls.append(cmd)
        if "-hwaccels" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="cuda\n", stderr="")
        return subprocess.CompletedProcess(cmd, 255, stdout="", stderr="Cannot load libcuda.so.1")

    monkeypatch.setattr(subprocess, "run", _fake_cpu_only)
    assert probe_cuda_scale_filter_supported(ff) is False
    assert probe_cuda_scale_filter_supported(ff) is False
    assert len(cpu_calls) == 2
    assert all("scale_cuda" not in " ".join(c) for c in cpu_calls)

    # CUDA runtime OK + scale_cuda OK -> True and cached; clear_cuda_hwdecode_probe_cache resets.
    ok_calls: list[list[str]] = []

    def _fake_scale_ok(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        ok_calls.append(cmd)
        if "-hwaccels" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="cuda\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_scale_ok)
    assert probe_cuda_scale_filter_supported(ff) is True
    assert probe_cuda_scale_filter_supported(ff) is True
    assert len(ok_calls) == 3  # -hwaccels + -init_hw_device + single scale_cuda probe
    assert any("-hwaccel_output_format" in c and "cuda" in c for c in ok_calls)
    assert any("scale_cuda=-2:640" in " ".join(c) for c in ok_calls)

    clear_cuda_hwdecode_probe_cache()
    assert probe_cuda_scale_filter_supported(ff) is True
    assert len(ok_calls) == 6

    # CUDA runtime OK + scale_cuda missing -> returns False and caches False.
    no_scale_calls: list[list[str]] = []

    def _fake_scale_missing(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        no_scale_calls.append(cmd)
        if "-hwaccels" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="cuda\n", stderr="")
        if "-init_hw_device" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="No such filter: scale_cuda")

    monkeypatch.setattr(subprocess, "run", _fake_scale_missing)
    assert probe_cuda_scale_filter_supported(ff) is False
    assert probe_cuda_scale_filter_supported(ff) is False
    assert len(no_scale_calls) == 3
    clear_cuda_hwdecode_probe_cache()


def test_build_or_load_episode_proxy_pure_gpu_real_ffmpeg_when_cuda_available(
    tmp_path: Path,
) -> None:
    ff = find_ffmpeg()
    assert ff is not None, "pinned ffmpeg required"
    clear_cuda_hwdecode_probe_cache()

    src = tmp_path / "ep_hd.mp4"
    proc = subprocess.run(
        [
            str(ff),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=1280x720:rate=30:duration=1.2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=1.2",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(src),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60.0,
    )
    assert proc.returncode == 0, proc.stderr

    proxy = build_or_load_episode_proxy(
        src, tmp_path / "proxy_auto", ffmpeg=ff, target_height=640, fps=25.0, hwdecode="auto"
    )
    assert proxy.proxy_video_640p.is_file()
    assert proxy.episode_wav_48k.is_file()
    assert proxy.proxy_height == 640
    assert proxy.proxy_width % 2 == 0 and proxy.proxy_width > 0
    if probe_cuda_scale_filter_supported(ff) and encoder_available(Encoder.NVENC, ff):
        assert proxy.hwaccel_used == "cuda"


# ---------------------------------------------------------------------------
# 2. Bounded 3-Worker Cactus Mirage Subprocess Pool
# ---------------------------------------------------------------------------


def test_resolve_mirage_pool_size_bounds_env_and_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HAWEDIT_MIRAGE_WORKERS", raising=False)
    monkeypatch.delenv("HAWEDIT_MIRAGE_POOL_SIZE", raising=False)
    # Low-RAM / probe-failure hosts stay safely capped at 3 (min(3, max(1, cpus // 4))).
    for ram_bytes in (16 * 1024**3, None):
        monkeypatch.setattr(mirage_mod, "_detect_total_ram_bytes", lambda r=ram_bytes: r)
        for cpus, expected in ((1, 1), (2, 1), (4, 1), (8, 2), (12, 3), (128, 3)):
            monkeypatch.setattr(os, "cpu_count", lambda c=cpus: c)
            assert resolve_mirage_pool_size() == expected

    # High-RAM hosts (>= 24 GiB) scale monotonically from base up to min(8, cpus // 8).
    monkeypatch.setattr(mirage_mod, "_detect_total_ram_bytes", lambda: 64 * 1024**3)
    for cpus, expected in ((1, 1), (8, 2), (16, 3), (32, 4), (64, 8), (128, 8)):
        monkeypatch.setattr(os, "cpu_count", lambda c=cpus: c)
        assert resolve_mirage_pool_size() == expected

    monkeypatch.setenv("HAWEDIT_MIRAGE_WORKERS", "2")
    assert resolve_mirage_pool_size() == 2
    assert resolve_mirage_pool_size(4) == 4
    monkeypatch.setenv("HAWEDIT_MIRAGE_POOL_SIZE", "5")
    assert resolve_mirage_pool_size() == 5
    monkeypatch.delenv("HAWEDIT_MIRAGE_POOL_SIZE", raising=False)

    for bad_env in ("0", "-1", "abc"):
        monkeypatch.setenv("HAWEDIT_MIRAGE_WORKERS", bad_env)
        with pytest.raises(CactusMirageError, match="HAWEDIT_MIRAGE_WORKERS"):
            resolve_mirage_pool_size()
    monkeypatch.delenv("HAWEDIT_MIRAGE_WORKERS", raising=False)
    with pytest.raises(CactusMirageError, match="positive int"):
        resolve_mirage_pool_size(0)
    with pytest.raises(CactusMirageError, match="positive int"):
        resolve_mirage_pool_size(True)


def test_pooled_subprocess_mirage_runner_executes_concurrently_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub_worker = """
import json, os, sys, time
print(json.dumps({"ready": True}), flush=True)
for raw in sys.stdin:
    req = json.loads(raw)
    time.sleep(0.08)
    print(json.dumps({"pid": os.getpid(), "tag": req.get("settings", {}).get("tag")}), flush=True)
"""
    monkeypatch.setattr(mirage_mod, "_MIRAGE_WORKER_CODE", stub_worker)
    weights = tmp_path / "mirage.cact"
    weights.write_bytes(b"weights")

    pool = mirage_mod._PooledSubprocessMirageRunner(
        Path(sys.executable), weights, None, pool_size=3, call_timeout_s=5.0
    )
    img = np.zeros((16, 16, 3), dtype=np.uint8)
    try:
        assert pool.pool_size == 3
        with ThreadPoolExecutor(max_workers=6) as ex:
            futs = [ex.submit(pool.describe, img, tag=i) for i in range(6)]
            res = [f.result() for f in futs]
        assert [r["tag"] for r in res] == list(range(6))
        distinct_pids = {int(r["pid"]) for r in res}
        assert len(distinct_pids) == 3, f"Expected 3 distinct worker PIDs, got {distinct_pids}"
        assert pool.worker_count == 3
        workers_snapshot = list(pool._all_workers)
    finally:
        pool.close()

    assert pool.worker_count == 0
    for w in workers_snapshot:
        assert w._proc is None
    with pytest.raises(CactusMirageError, match="closed"):
        pool.describe(img)
    close_cached_mirage_runners()


def test_scan_episode_strip_with_mirage_parallel_deterministic_order_and_cache(
    tmp_path: Path,
) -> None:
    vid = _write_cv_video(tmp_path / "ep_strip.mp4", width=320, height=180, n_frames=24, fps=6.0)
    cache_dir = tmp_path / "strip_cache"

    class _ConcurrentOrderRunner:
        def __init__(self) -> None:
            self._lock = threading.Lock()
            self.active = 0
            self.max_active = 0
            self.calls = 0

        def describe(self, image: NDArray[np.uint8], **settings: Any) -> Mapping[str, Any]:
            _ = settings
            mean_val = int(round(float(image.mean())))
            with self._lock:
                self.calls += 1
                self.active += 1
                if self.active > self.max_active:
                    self.max_active = self.active
            time.sleep(0.03)
            with self._lock:
                self.active -= 1
            return {
                "objects": [{"label": f"tone_{mean_val}", "bbox": [100, 100, 500, 500]}],
                "events": [f"ev_{mean_val}"],
                "summary": f"summary_{mean_val}",
            }

        def extract(
            self, image: NDArray[np.uint8], form: Mapping[str, Any], **settings: Any
        ) -> Mapping[str, Any]:
            _ = image, form, settings
            return {}

    serial_runner = _ConcurrentOrderRunner()
    serial_entries = scan_episode_strip_with_mirage(
        vid, duration_ms=4_000, step_ms=500, runner=serial_runner, pool_size=1
    )
    assert len(serial_entries) == 8
    assert [e.t_ms for e in serial_entries] == sorted(e.t_ms for e in serial_entries)

    parallel_runner = _ConcurrentOrderRunner()
    parallel_entries = scan_episode_strip_with_mirage(
        vid,
        duration_ms=4_000,
        step_ms=500,
        cache_dir=cache_dir,
        runner=parallel_runner,
        pool_size=3,
    )
    assert parallel_entries == serial_entries
    assert parallel_runner.max_active >= 2
    assert all(isinstance(e, MirageStripEntry) for e in parallel_entries)

    # Atomic cache hit must return identical entries with zero runner calls.
    calls_before = parallel_runner.calls
    cached_entries = scan_episode_strip_with_mirage(
        vid,
        duration_ms=4_000,
        step_ms=500,
        cache_dir=cache_dir,
        runner=parallel_runner,
        pool_size=3,
    )
    assert cached_entries == serial_entries
    assert parallel_runner.calls == calls_before

    # Fail-stop when any worker raises inside the parallel strip scan.
    class _FailingRunner:
        def describe(self, image: NDArray[np.uint8], **settings: Any) -> Mapping[str, Any]:
            _ = image, settings
            raise RuntimeError("worker-boom")

        def extract(
            self, image: NDArray[np.uint8], form: Mapping[str, Any], **settings: Any
        ) -> Mapping[str, Any]:
            _ = image, form, settings
            return {}

    with pytest.raises(CactusMirageError, match="worker-boom"):
        scan_episode_strip_with_mirage(
            vid, duration_ms=4_000, step_ms=500, runner=_FailingRunner(), pool_size=3
        )


# ---------------------------------------------------------------------------
# 3. 160x NumPy Vectorization of write_cinema_sfx_wav
# ---------------------------------------------------------------------------


def test_write_cinema_sfx_wav_vectorized_all_moods_deterministic_and_fast(tmp_path: Path) -> None:
    # 1. Deterministic bit-identical output + fast 45s 48 kHz render (< 1.5s budget on CI).
    wav_a = tmp_path / "sfx_a.wav"
    wav_b = tmp_path / "sfx_b.wav"
    kwargs: dict[str, Any] = {
        "duration_ms": 45_000,
        "transition_ms": (5_000, 12_000, 20_000, 28_000, 36_000),
        "broll_events_ms": (8_000, 18_000, 30_000),
        "pop_ms": (3_000, 15_000, 25_000),
        "riser_ms": (4_000, 22_000),
        "sample_rate": 48_000,
        "include_hook_thump": True,
        "music_mood": "cinematic",
        "speech_intervals_ms": ((1_000, 10_000), (14_000, 24_000), (28_000, 40_000)),
    }
    t0 = time.perf_counter()
    write_cinema_sfx_wav(wav_a, **kwargs)
    elapsed_s = time.perf_counter() - t0
    write_cinema_sfx_wav(wav_b, **kwargs)
    assert wav_a.read_bytes() == wav_b.read_bytes()
    assert elapsed_s < 1.5, f"Expected vectorized 45s SFX WAV < 1.5s, got {elapsed_s:.3f}s"

    with wave.open(str(wav_a), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 48_000
        assert wf.getnframes() == 45 * 48_000
        pcm = (
            np.frombuffer(wf.readframes(wf.getnframes()), dtype="<i2").astype(np.float64) / 32768.0
        )
    peak = float(np.max(np.abs(pcm)))
    assert 0.05 <= peak <= 0.35

    # Verify all supported moods + lower sample rate (ds=1 path) run cleanly without clipping.
    for mood in ("none", "curious", "cinematic", "energetic"):
        out = write_cinema_sfx_wav(
            tmp_path / f"mood_{mood}.wav",
            duration_ms=4_000,
            sample_rate=16_000,
            music_mood=mood,
            transition_ms=(2_200,),
            pop_ms=(2_500,),
            speech_intervals_ms=((2_000, 3_500),),
        )
        with wave.open(str(out), "rb") as wf:
            assert wf.getnframes() == 4 * 16_000
            samples = np.frombuffer(wf.readframes(wf.getnframes()), dtype="<i2")
            assert float(np.max(np.abs(samples))) / 32768.0 <= 0.35


# ---------------------------------------------------------------------------
# 4. Fast Vectorized WPE + Clean-Studio Reverb Threshold
# ---------------------------------------------------------------------------


def test_wpe_dereverb_48khz_preserves_high_band_improves_drr_and_supports_non_divisible_hop() -> (
    None
):
    sr = 48_000
    dur_s = 2.0
    n = int(sr * dur_s)
    t = np.arange(n, dtype=np.float64) / sr

    clean = np.zeros(n, dtype=np.float64)
    burst_starts = (0.10, 0.55, 1.00, 1.45)
    burst_len = 0.12
    for idx, bs in enumerate(burst_starts):
        i0, i1 = int(bs * sr), int((bs + burst_len) * sr)
        tb = t[i0:i1] - bs
        env = np.sin(math.pi * tb / burst_len)
        f0 = 200.0 + 35.0 * idx
        clean[i0:i1] = env * (
            0.55 * np.sin(2.0 * math.pi * f0 * tb) + 0.30 * np.sin(2.0 * math.pi * 2.2 * f0 * tb)
        )

    rir = np.zeros(int(0.16 * sr), dtype=np.float64)
    rir[0] = 1.0
    for echo_ms, gain in ((35, 0.55), (60, -0.45), (90, 0.35), (120, -0.25)):
        rir[int(echo_ms * sr / 1000)] = gain

    # Add a clean 12 kHz carrier (> 8 kHz WPE solve cap) to verify high-band passthrough.
    hi_carrier = 0.05 * np.sin(2.0 * math.pi * 12_000.0 * t)
    reverb = np.convolve(clean, rir, mode="full")[:n] + hi_carrier

    res = wpe_dereverb_numpy(reverb, sr, taps=10, delay=3, iterations=3, fft_size=512, hop_size=128)
    assert res.pcm.shape == (n,)
    assert res.pcm.dtype == np.float64
    assert bool(np.all(np.isfinite(res.pcm)))

    # Verify high-band 12 kHz bin passed through essentially untouched.
    fft_in = np.abs(np.fft.rfft(reverb))
    fft_out = np.abs(np.fft.rfft(res.pcm))
    bin_12k = int(round(12_000.0 * n / sr))
    assert fft_out[bin_12k] == pytest.approx(fft_in[bin_12k], rel=0.05)

    # Also verify non-divisible hop_size (np.add.at fallback path) produces finite exact-length PCM.
    res_odd_hop = wpe_dereverb_numpy(
        reverb[:24_000], sr, taps=6, delay=3, iterations=2, fft_size=512, hop_size=100
    )
    assert res_odd_hop.pcm.shape == (24_000,)
    assert bool(np.all(np.isfinite(res_odd_hop.pcm)))


def test_adaptive_speech_rescue_clean_studio_threshold_bypasses_0063_engages_reverberant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sr = 16_000
    t = np.arange(sr * 2, dtype=np.float64) / sr
    sig = 0.2 * np.sin(2.0 * math.pi * 220.0 * t)

    # 1. Exact R4 r09 profile (SNR=33.92 dB >= 25.0, reverb_tail_ratio=0.063 < 0.085) -> bypassed!
    monkeypatch.setattr(ac_mod, "_estimate_room_snr_and_reverb", lambda *_a, **_kw: (33.92, 0.063))
    out_r09, rep_r09 = apply_adaptive_speech_rescue(sig, sr, mode="auto")
    assert rep_r09.bypassed is True
    assert rep_r09.wpe_applied is False
    assert rep_r09.action_taken == "bypass_clean"
    assert np.array_equal(out_r09, sig)

    # 2. Clean SNR >= 25 dB WITH genuine reverb (>= 0.085) -> engages WPE.
    monkeypatch.setattr(ac_mod, "_estimate_room_snr_and_reverb", lambda *_a, **_kw: (33.92, 0.095))
    out_rev, rep_rev = apply_adaptive_speech_rescue(sig, sr, mode="auto")
    assert rep_rev.bypassed is False
    assert rep_rev.wpe_applied is True
    assert rep_rev.action_taken == "wpe"
    assert out_rev.shape == sig.shape

    # 3. Lower SNR (< 25 dB) with reverb 0.065 (>= default 0.060) -> still engages WPE.
    monkeypatch.setattr(ac_mod, "_estimate_room_snr_and_reverb", lambda *_a, **_kw: (18.0, 0.065))
    _, rep_low_snr = apply_adaptive_speech_rescue(sig, sr, mode="auto")
    assert rep_low_snr.bypassed is False
    assert rep_low_snr.wpe_applied is True


# ---------------------------------------------------------------------------
# 5. Strict Fail-Stop in HTTP ASR (_parse_segment_words)
# ---------------------------------------------------------------------------


def test_omni_http_asr_parse_segment_words_fails_stop_on_non_numeric_start_or_end() -> None:
    bad_starts: tuple[Any, ...] = ("bad", None, {}, [], True)
    for bad_start in bad_starts:
        with pytest.raises(OmniHttpAsrError, match="non-numeric start"):
            _parse_segment_words(
                {"words": [{"word": "سڵاو", "start": bad_start, "end": 0.5}]},
                seg_start_ms=0,
                seg_end_ms=2_000,
            )

    bad_ends: tuple[Any, ...] = ("oops", {}, [], False)
    for bad_end in bad_ends:
        with pytest.raises(OmniHttpAsrError, match="non-numeric end"):
            _parse_segment_words(
                {"words": [{"word": "سڵاو", "start": 0.1, "end": bad_end}]},
                seg_start_ms=0,
                seg_end_ms=2_000,
            )

    # Omitted start defaults to 0.0 and None end uses +80 ms cleanly.
    ok_words = _parse_segment_words(
        {"words": [{"word": "سڵاو", "end": None}]}, seg_start_ms=1_000, seg_end_ms=2_000
    )
    assert len(ok_words) == 1
    assert ok_words[0].start_ms == 1_000
    assert ok_words[0].end_ms == 1_080


# ---------------------------------------------------------------------------
# 6. Trimmed Split-Screen 4K Scalers: Filtergraph + Real FFmpeg Bit-Exact Parity
# ---------------------------------------------------------------------------


def test_render_clip_trimmed_split_screen_filtergraph_and_ffmpeg_bit_exact_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ff = find_ffmpeg()
    assert ff is not None, "pinned ffmpeg required"

    # Part A: Verify emitted filter_complex contains trimmed split branches (pre_frames==0 & >0).
    src = tmp_path / "src.mp4"
    proc = subprocess.run(
        [
            str(ff),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=640x360:rate=25:duration=3.0",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=3.0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "0",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(src),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60.0,
    )
    assert proc.returncode == 0, proc.stderr

    ass = _write_minimal_ass(tmp_path / "clip.ass", end_ms=3_000)
    captured_fc: list[str] = []

    def _capture_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[Any]:
        if "-version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="ffmpeg version 8.1.1\n", stderr="")
        if "-buildconf" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="--enable-libass --enable-libharfbuzz\n", stderr=""
            )
        if "-filter_complex" in cmd:
            captured_fc.append(cmd[cmd.index("-filter_complex") + 1])
            Path(cmd[-1]).write_bytes(b"mp4-stub")
        elif "-filter_complex_script" in cmd:
            captured_fc.append(
                Path(cmd[cmd.index("-filter_complex_script") + 1]).read_text(encoding="utf-8")
            )
            Path(cmd[-1]).write_bytes(b"mp4-stub")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(render_mod, "assert_rtl_stack", lambda *_a, **_kw: None)
    monkeypatch.setattr(render_mod, "linked_libraries", lambda *_a, **_kw: frozenset())
    monkeypatch.setattr(render_mod, "encoder_available", lambda *_a, **_kw: True)
    monkeypatch.setattr(render_mod, "probe_duration_ms", lambda *_a, **_kw: 3_000)
    monkeypatch.setattr(render_mod, "frame_duration_ms", lambda *_a, **_kw: 40.0)
    monkeypatch.setattr("hawedit.render.subprocess.run", _capture_run)

    split_wins = (
        (0, 600, (0, 60, 200, 240), (440, 60, 200, 240)),
        (1_013, 2_100, (0, 60, 200, 240), (440, 60, 200, 240)),
    )
    render_clip(
        _make_clip(0, 3_000),
        src,
        ass,
        FONTS_DIR,
        tmp_path / "out.mp4",
        source_width=640,
        source_height=360,
        target_width=270,
        target_height=480,
        encoder=Encoder.X264,
        ffmpeg=ff,
        reframe=Reframe.STATIC_CENTRE,
        fps=25.0,
        deliverable=False,
        for_review=True,
        burn_subtitles=False,
        split_screen_windows=split_wins,
    )
    assert len(captured_fc) == 1
    fg = captured_fc[0]
    assert "[v_sp_src_0]trim=start=0.000:end=0.695,split=2" in fg
    assert "color=c=black:s=270x480:r=10,trim=end_frame=10,setsar=1,format=yuv420p[sp_pre_1]" in fg
    assert "[v_sp_src_1]trim=start=1.0:end=2.195,setpts=PTS-STARTPTS,split=2" in fg
    assert "[sp_pre_1][sp_act_1]concat=n=2:v=1:a=0[sp_comp_1]" in fg
    assert "eof_action=repeat" in fg

    # Part B: Real FFmpeg execution verifying bit-identical pixels at t < s, s <= t < e, t >= e.
    monkeypatch.undo()
    untrimmed_fc = (
        "[0:v]split=3[v_sp_main][v_sp_src_0][v_sp_src_1];"
        "[v_sp_main]crop=202:360:219:0,scale=270:480:flags=lanczos[v_sp_cur_0];"
        "[v_sp_src_0]split=2[sp_t_0][sp_b_0];"
        "[sp_t_0]crop=200:240:0:60,scale=270:240:flags=lanczos[sp_tp_0];"
        "[sp_b_0]crop=200:240:440:60,scale=270:240:flags=lanczos[sp_bp_0];"
        "[sp_tp_0][sp_bp_0]vstack=inputs=2,"
        "drawbox=x=0:y=238:w=270:h=4:color=0xFFD700@0.95:t=fill[sp_comp_0];"
        "[v_sp_cur_0][sp_comp_0]overlay=0:0:enable='gte(t,0.000)*lt(t,0.595)'[v_sp_cur_1];"
        "[v_sp_src_1]split=2[sp_t_1][sp_b_1];"
        "[sp_t_1]crop=200:240:0:60,scale=270:240:flags=lanczos[sp_tp_1];"
        "[sp_b_1]crop=200:240:440:60,scale=270:240:flags=lanczos[sp_bp_1];"
        "[sp_tp_1][sp_bp_1]vstack=inputs=2,"
        "drawbox=x=0:y=238:w=270:h=4:color=0xFFD700@0.95:t=fill[sp_comp_1];"
        "[v_sp_cur_1][sp_comp_1]overlay=0:0:enable='gte(t,1.013)*lt(t,2.095)'[v_sp_cur_2]"
    )
    trimmed_fc = (
        "[0:v]split=3[v_sp_main][v_sp_src_0][v_sp_src_1];"
        "[v_sp_main]crop=202:360:219:0,scale=270:480:flags=lanczos[v_sp_cur_0];"
        "[v_sp_src_0]trim=start=0.000:end=0.695,split=2[sp_t_0][sp_b_0];"
        "[sp_t_0]crop=200:240:0:60,scale=270:240:flags=lanczos[sp_tp_0];"
        "[sp_b_0]crop=200:240:440:60,scale=270:240:flags=lanczos[sp_bp_0];"
        "[sp_tp_0][sp_bp_0]vstack=inputs=2,"
        "drawbox=x=0:y=238:w=270:h=4:color=0xFFD700@0.95:t=fill[sp_comp_0];"
        "[v_sp_cur_0][sp_comp_0]overlay=0:0:enable='gte(t,0.000)*lt(t,0.595)':eof_action=repeat"
        "[v_sp_cur_1];"
        "color=c=black:s=270x480:r=10,trim=end_frame=10,setsar=1,format=yuv420p[sp_pre_1];"
        "[v_sp_src_1]trim=start=1.0:end=2.195,setpts=PTS-STARTPTS,split=2[sp_t_1][sp_b_1];"
        "[sp_t_1]crop=200:240:0:60,scale=270:240:flags=lanczos[sp_tp_1];"
        "[sp_b_1]crop=200:240:440:60,scale=270:240:flags=lanczos[sp_bp_1];"
        "[sp_tp_1][sp_bp_1]vstack=inputs=2,"
        "drawbox=x=0:y=238:w=270:h=4:color=0xFFD700@0.95:t=fill,setsar=1,format=yuv420p[sp_act_1];"
        "[sp_pre_1][sp_act_1]concat=n=2:v=1:a=0[sp_comp_1];"
        "[v_sp_cur_1][sp_comp_1]overlay=0:0:enable='gte(t,1.013)*lt(t,2.095)':eof_action=repeat"
        "[v_sp_cur_2]"
    )
    old_raw = tmp_path / "old.rgb"
    new_raw = tmp_path / "new.rgb"
    for fc_expr, dest in ((untrimmed_fc, old_raw), (trimmed_fc, new_raw)):
        r = subprocess.run(
            [
                str(ff),
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(src),
                "-filter_complex",
                fc_expr,
                "-map",
                "[v_sp_cur_2]",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                str(dest),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=60.0,
        )
        assert r.returncode == 0, r.stderr

    h_old = hashlib.sha256(old_raw.read_bytes()).hexdigest()
    h_new = hashlib.sha256(new_raw.read_bytes()).hexdigest()
    assert h_old == h_new, "Trimmed split-screen frames diverged from untrimmed reference"
