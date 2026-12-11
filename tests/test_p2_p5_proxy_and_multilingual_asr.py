"""Tests for Track D: EpisodeMediaProxy, Mirage scale/dedup, ASD frames & multilingual ASR."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import tomllib
import types
import wave
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest
from numpy.typing import NDArray

from hawedit import asr as asr_mod
from hawedit.asr import (
    FastWhisperEnglishAsrBackend,
    OmniAsrBackend,
    OmniAsrProducer,
    Qwen3MultilingualAsrBackend,
    WslOmniAsrProducer,
    create_omni_asr_producer,
)
from hawedit.captions import find_ffmpeg
from hawedit.ingest import SpeechSegment
from hawedit.registry import (
    EXCLUDED,
    NON_KURDISH_ASR_MODELS,
    REGISTRY,
    ModelExcluded,
    resolve,
    resolve_non_kurdish_asr,
)
from hawedit.v8 import asd as asd_mod
from hawedit.v8 import episode_proxy as proxy_mod
from hawedit.v8 import omni_http_asr as http_asr_mod
from hawedit.v8.asd import (
    ActiveSpeakerError,
    FaceDetectionFrame,
    cuda_onnx_available,
    score_active_speakers,
)
from hawedit.v8.cactus_mirage import (
    CactusMirageError,
    MirageClipFrameCache,
    analyze_video_keyframes_with_mirage,
    scan_episode_strip_with_mirage,
)
from hawedit.v8.episode_proxy import (
    EpisodeMediaProxy,
    EpisodeProxyError,
    build_or_load_episode_proxy,
    clear_cuda_hwdecode_probe_cache,
    probe_cuda_hwdecode_supported,
    slice_proxy_spans_fast,
)
from hawedit.v8.omni_http_asr import (
    OmniHttpAsrError,
    _encode_multipart,
    transcribe_episode_via_omni_http,
)

ROOT = Path(__file__).resolve().parents[1]


def _make_synthetic_av_mp4(path: Path, ffmpeg: Path, *, duration_s: float = 2.0) -> Path:
    proc = subprocess.run(
        [
            str(ffmpeg),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size=640x360:rate=25:duration={duration_s:.2f}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=48000:duration={duration_s:.2f}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60.0,
    )
    assert proc.returncode == 0, proc.stderr
    return path


def _write_cv_video(
    path: Path, *, width: int = 320, height: int = 180, n_frames: int = 12, fps: float = 6.0
) -> Path:
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")  # type: ignore[attr-defined]
    writer = cv2.VideoWriter(str(path), fourcc, fps, (width, height))
    assert writer.isOpened()
    for idx in range(n_frames):
        frame = np.full((height, width, 3), 30 + idx * 4, dtype=np.uint8)
        cv2.rectangle(
            frame, (width // 3, height // 4), (2 * width // 3, 3 * height // 4), (200, 120, 40), -1
        )
        writer.write(frame)
    writer.release()
    return path


def _write_pcm16_wav(path: Path, samples: NDArray[np.float32], sr: int = 16_000) -> Path:
    pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return path


class _RecordingMirageRunner:
    def __init__(self) -> None:
        self.shapes: list[tuple[int, ...]] = []

    def describe(self, image: NDArray[np.uint8], **settings: Any) -> Mapping[str, Any]:
        _ = settings
        self.shapes.append(tuple(image.shape))
        return {
            "objects": [{"name": "smartphone", "bbox": [200, 200, 500, 700], "confidence": 0.9}],
            "events": ["holding smartphone"],
            "summary": "presenter holding smartphone",
        }

    def extract(
        self, image: NDArray[np.uint8], form: Mapping[str, Any], **settings: Any
    ) -> Mapping[str, Any]:
        _ = image, form, settings
        return {}


# ---------------------------------------------------------------------------
# 1. EpisodeMediaProxy: CUDA probe, build/cache, atomic publish & fast slice
# ---------------------------------------------------------------------------


def test_probe_cuda_hwdecode_supported_checks_allowlist_and_hwaccels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_cuda_hwdecode_probe_cache()
    calls: list[list[str]] = []

    def _fake_run_cuda_ok(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if "-hwaccels" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="Hardware acceleration methods:\ncuda\nd3d11va\n", stderr=""
            )
        if "-init_hw_device" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unexpected")

    monkeypatch.setattr(subprocess, "run", _fake_run_cuda_ok)
    ff = Path("ffmpeg")

    for codec in ("vp9", "VP9", "h264", "hevc", "av1"):
        assert proxy_mod.probe_cuda_hwdecode_supported(ff, codec) is True
    # Cached per process: only 1 -hwaccels + 1 -init_hw_device across all 5 allowlisted calls.
    assert len(calls) == 2
    assert "-hwaccels" in calls[0]
    assert "-init_hw_device" in calls[1] and "cuda" in calls[1]

    # Disallowed codecs short-circuit without invoking ffmpeg.
    for bad in ("mjpeg", "mpeg4", "prores", ""):
        assert probe_cuda_hwdecode_supported(ff, bad) is False
    assert len(calls) == 2

    # clear_cuda_hwdecode_probe_cache forces a fresh probe on the same runner.
    clear_cuda_hwdecode_probe_cache()
    assert probe_cuda_hwdecode_supported(ff, "vp9") is True
    assert len(calls) == 4

    # Static Linux ffmpeg builds list `cuda` in -hwaccels even on GPU-less CI where
    # -init_hw_device cuda fails with Cannot load libcuda.so.1 -> must return False!
    no_gpu_calls: list[list[str]] = []

    def _fake_run_no_libcuda(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        no_gpu_calls.append(cmd)
        if "-hwaccels" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="Hardware acceleration methods:\ncuda\nvaapi\n", stderr=""
            )
        return subprocess.CompletedProcess(
            cmd,
            255,
            stdout="",
            stderr="[CUDA @ 0x1] Cannot load libcuda.so.1\nDevice creation failed: -1.\n",
        )

    monkeypatch.setattr(subprocess, "run", _fake_run_no_libcuda)
    assert probe_cuda_hwdecode_supported(ff, "h264") is False
    assert probe_cuda_hwdecode_supported(ff, "vp9") is False
    assert len(no_gpu_calls) == 2  # cached False after single -hwaccels + -init_hw_device

    # Missing cuda in -hwaccels returns False without attempting -init_hw_device.
    vaapi_calls: list[list[str]] = []

    def _fake_run_vaapi_only(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        vaapi_calls.append(cmd)
        return subprocess.CompletedProcess(
            cmd, 0, stdout="Hardware acceleration methods:\nvaapi\n", stderr=""
        )

    monkeypatch.setattr(subprocess, "run", _fake_run_vaapi_only)
    assert probe_cuda_hwdecode_supported(ff, "vp9") is False
    assert len(vaapi_calls) == 1
    clear_cuda_hwdecode_probe_cache()


def test_build_or_load_episode_proxy_builds_caches_and_slices_spans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ff = find_ffmpeg()
    assert ff is not None, "pinned ffmpeg binary required for real proxy roundtrip"
    src = _make_synthetic_av_mp4(tmp_path / "episode.mp4", ff, duration_s=2.0)
    work = tmp_path / "proxy_work"

    # Build once on CPU mode (portable on every runner, including non-GPU CI).
    proxy = build_or_load_episode_proxy(
        src, work, ffmpeg=ff, target_height=240, fps=25.0, hwdecode="off"
    )
    assert proxy.source_video == src
    assert proxy.proxy_video_640p.is_file()
    assert proxy.episode_wav_48k.is_file()
    assert proxy.source_width == 640
    assert proxy.source_height == 360
    assert proxy.proxy_height == 240
    assert proxy.proxy_width % 2 == 0 and proxy.proxy_width > 0
    assert proxy.fps == 25.0
    assert 1_800 <= proxy.duration_ms <= 2_200
    assert proxy.hwaccel_used == "cpu"

    # Verify 48 kHz stereo PCM S16LE WAV.
    with wave.open(str(proxy.episode_wav_48k), "rb") as wf:
        assert wf.getnchannels() == 2
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 48_000
        assert wf.getnframes() > 40_000

    # Cache hit: zero subprocess calls on unchanged (size, mtime_ns, height, fps).
    def _boom(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("cache hit must not invoke subprocess")

    monkeypatch.setattr(subprocess, "run", _boom)
    cached = build_or_load_episode_proxy(
        src, work, ffmpeg=ff, target_height=240, fps=25.0, hwdecode="off"
    )
    assert cached == proxy
    monkeypatch.undo()

    # Fingerprint change (mtime bump) invalidates cache and rebuilds cleanly.
    st = src.stat()
    os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    rebuilt = build_or_load_episode_proxy(
        src, work, ffmpeg=ff, target_height=240, fps=25.0, hwdecode="off"
    )
    assert rebuilt.proxy_height == 240

    # Multi-span and single-span fast slicing from proxy.
    multi_dest = tmp_path / "sliced_multi.mp4"
    out_multi = slice_proxy_spans_fast(proxy, [(100, 700), (1_100, 1_700)], multi_dest, ffmpeg=ff)
    assert out_multi == multi_dest and multi_dest.is_file()
    cap = cv2.VideoCapture(str(multi_dest))
    try:
        frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        assert 22 <= frames <= 38
    finally:
        cap.release()

    single_dest = tmp_path / "sliced_single.mp4"
    out_single = slice_proxy_spans_fast(proxy, [(200, 1_000)], single_dest, ffmpeg=ff)
    assert out_single == single_dest and single_dest.is_file()


def test_build_or_load_episode_proxy_explicit_cuda_fails_stop_and_invalid_spans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_src = tmp_path / "ep.mp4"
    fake_src.write_bytes(b"placeholder-video-bytes")
    monkeypatch.setattr(
        proxy_mod, "_probe_video_metadata", lambda *_a, **_kw: ("vp9", 3840, 2160, 60_000)
    )
    monkeypatch.setattr(proxy_mod, "encoder_available", lambda *_a, **_kw: False)
    monkeypatch.setattr(proxy_mod, "probe_cuda_hwdecode_supported", lambda *_a, **_kw: False)

    with pytest.raises(EpisodeProxyError, match="zero silent CPU fallback"):
        build_or_load_episode_proxy(
            fake_src, tmp_path / "w", ffmpeg=Path("ffmpeg"), hwdecode="cuda"
        )

    fake_proxy = EpisodeMediaProxy(
        source_video=fake_src,
        proxy_video_640p=fake_src,
        episode_wav_48k=fake_src,
        source_width=3840,
        source_height=2160,
        proxy_width=1138,
        proxy_height=640,
        fps=25.0,
        duration_ms=60_000,
        hwaccel_used="cpu",
    )
    with pytest.raises(ValueError, match="at least one"):
        slice_proxy_spans_fast(fake_proxy, (), tmp_path / "out.mp4", ffmpeg=Path("ffmpeg"))
    with pytest.raises(ValueError, match="invalid bounds"):
        slice_proxy_spans_fast(
            fake_proxy, [(500, 500)], tmp_path / "out.mp4", ffmpeg=Path("ffmpeg")
        )
    missing_proxy = EpisodeMediaProxy(
        source_video=fake_src,
        proxy_video_640p=tmp_path / "missing.mp4",
        episode_wav_48k=fake_src,
        source_width=3840,
        source_height=2160,
        proxy_width=1138,
        proxy_height=640,
        fps=25.0,
        duration_ms=60_000,
        hwaccel_used="cpu",
    )
    with pytest.raises(EpisodeProxyError, match="not found"):
        slice_proxy_spans_fast(
            missing_proxy, [(0, 1_000)], tmp_path / "out.mp4", ffmpeg=Path("ffmpeg")
        )

    # hwdecode="auto" wires -hwaccel cuda + h264_nvenc when both probes succeed.
    captured_cmds: list[list[str]] = []

    def _fake_cuda_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd and cmd[0] == "nvidia-smi":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        captured_cmds.append(cmd)
        # Materialize the two staging paths (mp4 + wav) at the end of each output group.
        for arg in cmd:
            if arg.endswith(".proxy.mp4"):
                Path(arg).write_bytes(b"mp4-proxy-bytes")
            elif arg.endswith(".audio.wav"):
                Path(arg).write_bytes(b"RIFF" + b"\x00" * 60)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(proxy_mod, "encoder_available", lambda *_a, **_kw: True)
    monkeypatch.setattr(proxy_mod, "probe_cuda_hwdecode_supported", lambda *_a, **_kw: True)
    monkeypatch.setattr(proxy_mod, "probe_cuda_scale_filter_supported", lambda *_a, **_kw: True)
    monkeypatch.setattr(subprocess, "run", _fake_cuda_run)
    cuda_proxy = build_or_load_episode_proxy(
        fake_src, tmp_path / "w_cuda", ffmpeg=Path("ffmpeg"), hwdecode="auto"
    )
    assert cuda_proxy.hwaccel_used == "cuda"
    assert captured_cmds
    assert "-hwaccel" in captured_cmds[0] and "cuda" in captured_cmds[0]
    assert "-hwaccel_output_format" in captured_cmds[0]
    assert "scale_cuda=-2:640:format=nv12" in captured_cmds[0][captured_cmds[0].index("-vf") + 1]
    assert "h264_nvenc" in captured_cmds[0]

    # When scale_cuda probe returns False, stays on -hwaccel cuda + CPU scale cleanly.
    captured_cmds.clear()
    monkeypatch.setattr(proxy_mod, "probe_cuda_scale_filter_supported", lambda *_a, **_kw: False)
    cuda_cpu_scale_proxy = build_or_load_episode_proxy(
        fake_src, tmp_path / "w_cuda_cpu_scale", ffmpeg=Path("ffmpeg"), hwdecode="auto"
    )
    assert cuda_cpu_scale_proxy.hwaccel_used == "cuda"
    assert captured_cmds
    assert "-hwaccel" in captured_cmds[0] and "-hwaccel_output_format" not in captured_cmds[0]
    assert "scale=-2:640" in captured_cmds[0][captured_cmds[0].index("-vf") + 1]
    assert "h264_nvenc" in captured_cmds[0]


# ---------------------------------------------------------------------------
# 2. Cactus Mirage: 4K -> 640p crop scaling, proxy strip scan & frame cache
# ---------------------------------------------------------------------------


def test_mirage_crop_source_size_scales_4k_crop_and_refuses_unscaled_overflow(
    tmp_path: Path,
) -> None:
    vid = _write_cv_video(tmp_path / "proxy_640p.mp4", width=320, height=180)
    crop_4k = ((0, 5_000, 1280, 0, 1280, 2160),)

    # Without crop_source_size, a 4K crop on a 320x180 frame MUST fail loudly (no 1px clamp!).
    runner_bad = _RecordingMirageRunner()
    with pytest.raises(CactusMirageError, match="crop_source_size"):
        analyze_video_keyframes_with_mirage(
            vid, duration_ms=2_000, sample_step_ms=1_000, crop_windows=crop_4k, runner=runner_bad
        )
    assert runner_bad.shapes == []

    # With inconsistent crop_source_size where cx + cw > src_w, fail loudly.
    with pytest.raises(CactusMirageError, match="exceeds crop_source_size"):
        analyze_video_keyframes_with_mirage(
            vid,
            duration_ms=2_000,
            sample_step_ms=1_000,
            crop_windows=crop_4k,
            crop_source_size=(1920, 1080),
            runner=runner_bad,
        )

    # With exact crop_source_size=(3840, 2160), scales proportionally to 106/107 x 180 on 320x180.
    runner_ok = _RecordingMirageRunner()
    res = analyze_video_keyframes_with_mirage(
        vid,
        duration_ms=2_000,
        sample_step_ms=1_000,
        crop_windows=crop_4k,
        crop_source_size=(3840, 2160),
        runner=runner_ok,
    )
    assert res.frames_scanned >= 1
    assert runner_ok.shapes
    for h_px, w_px, ch in runner_ok.shapes:
        assert h_px == 180 and ch == 3
        assert 105 <= w_px <= 108


def test_mirage_strip_proxy_video_and_clip_frame_cache_dedup(tmp_path: Path) -> None:
    src = _write_cv_video(tmp_path / "src_4k_stub.mp4", width=320, height=180)
    proxy = _write_cv_video(tmp_path / "proxy_fast.mp4", width=160, height=90)
    cache_dir = tmp_path / "strip_cache"

    # Missing proxy_video must fail stop (zero silent fallback to src).
    with pytest.raises(CactusMirageError, match="proxy video not found"):
        scan_episode_strip_with_mirage(
            src,
            2_000,
            step_ms=1_000,
            proxy_video=tmp_path / "missing_proxy.mp4",
            runner=_RecordingMirageRunner(),
        )

    strip_runner = _RecordingMirageRunner()
    entries_1 = scan_episode_strip_with_mirage(
        src,
        2_000,
        step_ms=1_000,
        cache_dir=cache_dir,
        proxy_video=proxy,
        runner=strip_runner,
    )
    assert entries_1
    assert strip_runner.shapes and all(sh == (90, 160, 3) for sh in strip_runner.shapes)
    calls_first = len(strip_runner.shapes)

    # Second call hits source-keyed disk cache without invoking runner.
    entries_2 = scan_episode_strip_with_mirage(
        src,
        2_000,
        step_ms=1_000,
        cache_dir=cache_dir,
        proxy_video=proxy,
        runner=strip_runner,
    )
    assert entries_2 == entries_1
    assert len(strip_runner.shapes) == calls_first

    # MirageClipFrameCache shares ONE keyframe scan across awareness + saliency.
    clip_cache = MirageClipFrameCache()
    clip_runner = _RecordingMirageRunner()
    crops = ((0, 2_000, 640, 0, 1280, 2160),)
    scan_a = clip_cache.get_or_analyze(
        src,
        2_000,
        sample_step_ms=1_000,
        crop_windows=crops,
        crop_source_size=(3840, 2160),
        runner=clip_runner,
    )
    calls_after_a = len(clip_runner.shapes)
    scan_b = clip_cache.get_or_analyze(
        src,
        2_000,
        sample_step_ms=1_000,
        crop_windows=crops,
        crop_source_size=(3840, 2160),
        runner=clip_runner,
    )
    assert scan_b is scan_a
    assert len(clip_runner.shapes) == calls_after_a
    assert clip_cache.misses == 1 and clip_cache.hits == 1 and len(clip_cache) == 1

    # Different crop_windows misses cleanly.
    clip_cache.get_or_analyze(src, 2_000, sample_step_ms=1_000, crop_windows=(), runner=clip_runner)
    assert clip_cache.misses == 2 and len(clip_cache) == 2


# ---------------------------------------------------------------------------
# 3. Single-Decode ASD (frames_gray) & CUDA ExecutionProvider helper
# ---------------------------------------------------------------------------


def test_score_active_speakers_frames_gray_skips_decode_and_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vid = _write_cv_video(tmp_path / "asd_clip.mp4", width=320, height=180, n_frames=10, fps=10.0)
    t = np.arange(16_000, dtype=np.float64) / 16_000.0
    wav = _write_pcm16_wav(
        tmp_path / "asd_clip.wav", (0.3 * np.sin(2.0 * np.pi * 600.0 * t)).astype(np.float32)
    )
    dets = [
        FaceDetectionFrame(at_ms=i * 100, track_id=1, cx=160.0, cy=90.0, w=80.0, h=80.0)
        for i in range(10)
    ]

    baseline = score_active_speakers(vid, wav, dets)

    # Pre-decode frames once.
    gray_seq: list[NDArray[np.uint8]] = []
    cap = cv2.VideoCapture(str(vid))
    try:
        while True:
            ok, bgr = cap.read()
            if not ok or bgr is None:
                break
            gray_seq.append(np.asarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY), dtype=np.uint8))
    finally:
        cap.release()
    gray_map = {i * 100: gray_seq[i] for i in range(10)}

    # Ensure _decode_gray_frames is NEVER called when frames_gray is provided.
    monkeypatch.setattr(
        asd_mod,
        "_decode_gray_frames",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must skip video decode")),
    )
    nonexistent = tmp_path / "never_opened.mp4"
    scores_map = score_active_speakers(nonexistent, wav, dets, frames_gray=gray_map)
    scores_seq = score_active_speakers(nonexistent, wav, dets, frames_gray=gray_seq)
    scores_fps = score_active_speakers(
        nonexistent, wav, dets, frames_gray=gray_seq, frames_fps=10.0
    )
    assert scores_map == baseline
    assert scores_seq == baseline
    assert scores_fps == baseline

    # Strict fail-stop on missing timestamp or wrong sequence length without frames_fps.
    with pytest.raises(ActiveSpeakerError, match="missing timestamp"):
        score_active_speakers(nonexistent, wav, dets, frames_gray={0: gray_seq[0]})
    with pytest.raises(ActiveSpeakerError, match="pass frames_fps"):
        score_active_speakers(nonexistent, wav, dets, frames_gray=gray_seq[:5])
    bad_frames: Any = {i * 100: gray_seq[i].astype(np.float32) for i in range(10)}
    with pytest.raises(ActiveSpeakerError, match="dtype uint8"):
        score_active_speakers(nonexistent, wav, dets, frames_gray=bad_frames)


def test_cuda_onnx_available_and_strict_gpu_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(
        sys.modules,
        "onnxruntime",
        types.SimpleNamespace(
            get_available_providers=lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"]
        ),
    )
    assert cuda_onnx_available() is True

    monkeypatch.setitem(
        sys.modules,
        "onnxruntime",
        types.SimpleNamespace(get_available_providers=lambda: ["CPUExecutionProvider"]),
    )
    assert cuda_onnx_available() is False

    # Explicit use_gpu=True MUST fail stop when CUDAExecutionProvider is absent.
    dummy_onnx = tmp_path / "asd.onnx"
    dummy_onnx.write_bytes(b"onnx-stub")
    wav = _write_pcm16_wav(tmp_path / "a.wav", np.zeros(1600, dtype=np.float32))
    det = (FaceDetectionFrame(at_ms=0, track_id=0, cx=50.0, cy=50.0, w=40.0, h=40.0),)
    gray = {0: np.zeros((100, 100), dtype=np.uint8)}
    with pytest.raises(ActiveSpeakerError, match="CUDAExecutionProvider unavailable"):
        score_active_speakers(
            tmp_path / "unused.mp4",
            wav,
            det,
            onnx_model_path=dummy_onnx,
            use_gpu=True,
            frames_gray=gray,
        )


# ---------------------------------------------------------------------------
# 4. Multilingual / Global English ASR, Registry, pyproject.toml & ADRs
# ---------------------------------------------------------------------------


def test_omni_http_asr_custom_model_and_language_multipart_and_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body_default, _ = _encode_multipart(b"RIFF", "seg.wav")
    assert b'name="model"\r\n\r\nkurdish-omniasr-7b\r\n' in body_default
    assert b'name="language"' not in body_default

    body_en, _ = _encode_multipart(
        b"RIFF", "seg.wav", model="Systran/faster-whisper-large-v3-turbo", language="en"
    )
    assert b'name="model"\r\n\r\nSystran/faster-whisper-large-v3-turbo\r\n' in body_en
    assert b'name="language"\r\n\r\nen\r\n' in body_en

    with pytest.raises(OmniHttpAsrError, match="language cannot be empty"):
        _encode_multipart(b"RIFF", "seg.wav", language="   ")
    with pytest.raises(OmniHttpAsrError, match="CR/LF"):
        _encode_multipart(b"RIFF", "seg.wav", language="en\r\nX-Inject: 1")

    # End-to-end transcribe_episode_via_omni_http with injected transport & language="en".
    fake_src = tmp_path / "en_podcast.mp4"
    fake_src.write_bytes(b"mp4")
    fake_wav = _write_pcm16_wav(tmp_path / "audio.wav", np.zeros(32_000, dtype=np.float32))
    monkeypatch.setattr(http_asr_mod, "find_ffmpeg", lambda: Path("ffmpeg"))
    monkeypatch.setattr(http_asr_mod, "extract_audio", lambda *_a, **_kw: fake_wav)
    monkeypatch.setattr(
        http_asr_mod, "detect_speech", lambda *_a, **_kw: [SpeechSegment(start_ms=0, end_ms=1_500)]
    )

    seen_bodies: list[bytes] = []

    def _fake_tx(url: str, body: bytes, headers: Mapping[str, str]) -> tuple[int, bytes]:
        _ = url, headers
        seen_bodies.append(body)
        payload = {
            "text": "hello world",
            "words": [
                {"word": "hello", "start": 0.1, "end": 0.5, "probability": 0.96},
                {"word": "world", "start": 0.6, "end": 1.1, "probability": 0.94},
            ],
        }
        return 200, json.dumps(payload).encode("utf-8")

    words, tx_json, _ = transcribe_episode_via_omni_http(
        fake_src,
        tmp_path / "work",
        endpoints=("http://127.0.0.1:8000",),
        model="Qwen/Qwen3-ASR-1.7B",
        language="en",
        transport=_fake_tx,
    )
    assert [w.w for w in words] == ["hello", "world"]
    assert seen_bodies and b'name="language"\r\n\r\nen\r\n' in seen_bodies[0]
    assert b'name="model"\r\n\r\nQwen/Qwen3-ASR-1.7B\r\n' in seen_bodies[0]
    saved = json.loads(tx_json.read_text(encoding="utf-8"))
    assert saved["asr"]["model"] == "Qwen/Qwen3-ASR-1.7B"
    assert saved["asr"]["language"] == "en"


def test_omni_asr_producers_plumb_language_preserving_default_ckb() -> None:
    p_local_default = create_omni_asr_producer("local")
    p_wsl_default = create_omni_asr_producer("wsl")
    assert isinstance(p_local_default, OmniAsrProducer)
    assert isinstance(p_wsl_default, WslOmniAsrProducer)
    assert p_local_default.language == "ckb_Arab"
    assert p_wsl_default.language == "ckb_Arab"
    assert p_local_default.admission_policy == p_wsl_default.admission_policy
    assert p_local_default.admission_policy is not None
    assert "lang-" not in p_local_default.admission_policy

    p_local_en = create_omni_asr_producer("local", language="eng_Latn")
    p_wsl_en = create_omni_asr_producer("wsl", language="eng_Latn")
    assert isinstance(p_local_en, OmniAsrProducer)
    assert isinstance(p_wsl_en, WslOmniAsrProducer)
    assert p_local_en.language == "eng_Latn"
    assert isinstance(p_local_en.backend, OmniAsrBackend)
    assert p_local_en.backend.language == "eng_Latn"
    assert p_wsl_en.language == "eng_Latn"
    assert p_local_en.admission_policy == p_wsl_en.admission_policy
    assert p_local_en.admission_policy is not None
    assert p_local_en.admission_policy.endswith("+lang-eng_Latn")

    with pytest.raises(ValueError, match="non-empty string"):
        create_omni_asr_producer("local", language="  ")


def test_wsl_producer_writes_language_field_only_when_non_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav = _write_pcm16_wav(tmp_path / "ep.wav", np.zeros(16_000, dtype=np.float32))
    captured_reqs: list[dict[str, Any]] = []

    def _run_for(language: str, sub: str) -> dict[str, Any]:
        work = tmp_path / sub
        producer = WslOmniAsrProducer(
            interpreter="/opt/wsl/python",
            validate_hard_segments=False,
            language=language,
        )
        monkeypatch.setattr(producer, "_runtime", lambda: ("/opt/wsl/python", "/mnt/c/src"))
        monkeypatch.setattr(producer, "_wsl_path", lambda p: f"/mnt/c/{Path(p).name}")

        def _fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
            req_doc = json.loads((work / "omni-asr-request.json").read_text(encoding="utf-8"))
            captured_reqs.append(req_doc)
            out_doc = {
                "media_id": "ep",
                "text_ckb": "hello",
                "words": [{"w": "hello", "start_ms": 0, "end_ms": 500, "conf": 0.9}],
                "asr": {
                    "canonical": "omniASR_LLM_7B_v2",
                    "adapter": None,
                    "aligner": "ctc_viterbi",
                    "validated_by": None,
                    "mean_logprob": -0.1,
                },
                "unaligned": [],
                "segment_confidence": [],
                "rejected_validator_corrections": [],
            }
            (work / "omni-asr-worker-output.json").write_text(json.dumps(out_doc), encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        monkeypatch.setattr(subprocess, "run", _fake_run)
        producer.transcribe("ep", wav, [SpeechSegment(0, 1_000)], work)
        return captured_reqs[-1]

    req_ckb = _run_for("ckb_Arab", "w_ckb")
    assert "language" not in req_ckb
    req_en = _run_for("eng_Latn", "w_en")
    assert req_en["language"] == "eng_Latn"


def test_fast_whisper_and_qwen3_multilingual_backends_enforce_ckb_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Kurdish MUST be hard-rejected by both non-Kurdish backends.
    for ckb_tag in ("ckb", "ckb_Arab", "CKB-arab", "sorani", "ku"):
        with pytest.raises(ModelExcluded, match="BLUEPRINT §7"):
            FastWhisperEnglishAsrBackend(language=ckb_tag)
        with pytest.raises(ModelExcluded, match="BLUEPRINT §7"):
            Qwen3MultilingualAsrBackend(tmp_path, language=ckb_tag)

    # FastWhisperEnglishAsrBackend lazy import fails loudly when faster_whisper is missing.
    wav = _write_pcm16_wav(tmp_path / "en.wav", np.zeros(16_000, dtype=np.float32))
    backend = FastWhisperEnglishAsrBackend(language="en", device="cpu", compute_type="int8")

    real_import = importlib.import_module

    def _missing_fw(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "faster_whisper":
            raise ImportError("No module named 'faster_whisper'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(importlib, "import_module", _missing_fw)
    with pytest.raises(RuntimeError, match="en_asr"):
        backend.transcribe_segment(wav, 1.0)

    # Override language="ckb" at call time is also refused.
    with pytest.raises(ModelExcluded, match="BLUEPRINT §7"):
        backend.transcribe_segment(wav, 1.0, language="ckb")

    # Stubbed faster_whisper emits native word timestamps cleanly.
    class _FakeWhisperModel:
        def __init__(self, model_size: str, *, device: str, compute_type: str) -> None:
            self.args = (model_size, device, compute_type)

        def transcribe(self, _audio: str, **_kwargs: Any) -> tuple[list[Any], Any]:
            seg = types.SimpleNamespace(
                text="good morning",
                avg_logprob=-0.18,
                words=[
                    types.SimpleNamespace(word=" good", start=0.10, end=0.40, probability=0.95),
                    types.SimpleNamespace(word=" morning", start=0.45, end=0.90, probability=0.92),
                ],
            )
            return [seg], types.SimpleNamespace(language="en")

    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name, *a, **kw: (
            types.SimpleNamespace(WhisperModel=_FakeWhisperModel)
            if name == "faster_whisper"
            else real_import(name, *a, **kw)
        ),
    )
    seg_res = backend.transcribe_segment(wav, 1.0)
    assert seg_res.text_raw == "good morning"
    assert [(w.w, w.start_ms, w.end_ms) for w in seg_res.words] == [
        ("good", 100, 400),
        ("morning", 450, 900),
    ]
    file_words = backend.transcribe_file(wav)
    assert [w.w for w in file_words] == ["good", "morning"]

    # Missing word timestamps MUST fail stop (zero uniform-timing fallback).
    class _NoWordsWhisperModel:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def transcribe(self, _audio: str, **_kwargs: Any) -> tuple[list[Any], Any]:
            return [types.SimpleNamespace(text="hello", avg_logprob=-0.2, words=None)], None

    no_words_backend = FastWhisperEnglishAsrBackend(
        language="en", device="cpu", compute_type="int8"
    )
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name, *a, **kw: (
            types.SimpleNamespace(WhisperModel=_NoWordsWhisperModel)
            if name == "faster_whisper"
            else real_import(name, *a, **kw)
        ),
    )
    with pytest.raises(RuntimeError, match="zero uniform-timing fallback"):
        no_words_backend.transcribe_segment(wav, 1.0)

    # Qwen3MultilingualAsrBackend reuses qwen_asr cleanly for "ar" / "en".
    model_dir = tmp_path / "qwen3_asr_1_7b"
    model_dir.mkdir()
    (model_dir / "config.json").write_text(
        json.dumps({"model_type": "qwen3_asr"}), encoding="utf-8"
    )
    fake_qwen_model = object()

    class _FakeQwenLoader:
        @classmethod
        def from_pretrained(cls, _path: str, **_kwargs: Any) -> Any:
            return fake_qwen_model

    monkeypatch.setitem(
        sys.modules,
        "qwen_asr",
        types.SimpleNamespace(Qwen3ASRModel=_FakeQwenLoader),
    )
    monkeypatch.setattr(asr_mod, "assert_qwen_runtime", lambda: None)
    monkeypatch.setattr(
        asr_mod,
        "transcribe_qwen_completed",
        lambda _model, _inp: [
            types.SimpleNamespace(
                text="welcome everyone",
                words=[
                    {"word": "welcome", "start": 0.05, "end": 0.45, "confidence": 0.93},
                    {"word": "everyone", "start": 0.50, "end": 0.95, "confidence": 0.91},
                ],
            )
        ],
    )
    qwen_backend = Qwen3MultilingualAsrBackend(model_dir, language="en", device="cpu")
    q_res = qwen_backend.transcribe_segment(wav, 1.0)
    assert q_res.text_raw == "welcome everyone"
    assert [w.w for w in q_res.words] == ["welcome", "everyone"]
    with pytest.raises(ModelExcluded, match="BLUEPRINT §7"):
        qwen_backend.transcribe_segment(wav, 1.0, language="ckb_Arab")


def test_registry_pyproject_and_decisions_invariants_for_d426_to_d428() -> None:
    # §7 Kurdish registry and Whisper exclusion remain strictly untouched.
    assert set(REGISTRY) & set(EXCLUDED) == set()
    with pytest.raises(ModelExcluded, match="BLUEPRINT §7"):
        resolve("Whisper")

    # Non-Kurdish registry resolves commercial MIT / Apache-2.0 entries for en/ar only.
    assert "Qwen/Qwen3-ASR-1.7B" in NON_KURDISH_ASR_MODELS
    assert "faster-whisper" in NON_KURDISH_ASR_MODELS
    assert resolve_non_kurdish_asr("faster-whisper", language="en").licence.name == "MIT"
    assert (
        resolve_non_kurdish_asr("Qwen/Qwen3-ASR-1.7B", language="ar").licence.name == "Apache-2.0"
    )
    with pytest.raises(ModelExcluded):
        resolve_non_kurdish_asr("faster-whisper", language="ckb")

    # pyproject.toml optional [en_asr] extra and mypy override.
    doc = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    en_asr_specs = doc["project"]["optional-dependencies"]["en_asr"]
    assert en_asr_specs == ["faster-whisper==1.1.1"]
    overrides = doc["tool"]["mypy"]["overrides"]
    assert any("faster_whisper.*" in ov.get("module", []) for ov in overrides)

    # DECISIONS.md contains ADRs D-426, D-427, and D-428.
    decisions_tail = (ROOT / "DECISIONS.md").read_text(encoding="utf-8")[-8_000:]
    for adr in ("## D-426", "## D-427", "## D-428"):
        assert adr in decisions_tail
