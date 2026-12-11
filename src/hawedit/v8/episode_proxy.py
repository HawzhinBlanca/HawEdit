"""Shared GPU-accelerated episode media proxy & 48 kHz audio cache (Track D).

Decodes a long-form 4K/VP9 podcast episode ONCE into:
1. ``episode_proxy_640p.mp4``: 640p H.264 CFR (GOP=25, ``+faststart``) for fast sequential
   and keyframe-aligned reads across Mirage strip scans, face tracking, ASD, and saliency.
2. ``episode_audio_48k.wav``: 48 kHz stereo PCM S16LE master audio for zero-redecode slicing.

Strict fail-stop policy: explicit ``hwdecode="cuda"`` refuses CPU fallback; missing inputs,
corrupt streams, or FFmpeg failures raise :class:`EpisodeProxyError` immediately.
"""

from __future__ import annotations

import json
import math
import os
import stat
import subprocess
import threading
import time
import uuid
import weakref
from collections.abc import Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from hawedit.atomic_fs import is_reparse_point, replace_atomic, write_text_atomic
from hawedit.captions import ffprobe_for
from hawedit.render import Encoder, encoder_available

__all__ = [
    "CUDA_HWDECODE_CODECS",
    "EpisodeMediaProxy",
    "EpisodeProxyError",
    "build_or_load_episode_proxy",
    "clear_cuda_hwdecode_probe_cache",
    "detect_cuda_gpu_indices",
    "probe_cuda_hwdecode_supported",
    "probe_cuda_scale_filter_supported",
    "slice_proxy_spans_fast",
]

CUDA_HWDECODE_CODECS: Final[frozenset[str]] = frozenset({"vp9", "h264", "hevc", "av1"})
_CUDA_HWDECODE_8BIT_420_PIX_FMTS: Final[frozenset[str]] = frozenset({"yuv420p", "yuvj420p", "nv12"})
_CUDA_HWDECODE_10BIT_420_PIX_FMTS: Final[frozenset[str]] = frozenset({"yuv420p10le", "p010le"})
_CUDA_HWDECODE_PIX_FMTS_BY_CODEC: Final[dict[str, frozenset[str]]] = {
    "h264": _CUDA_HWDECODE_8BIT_420_PIX_FMTS,
    "hevc": _CUDA_HWDECODE_8BIT_420_PIX_FMTS | _CUDA_HWDECODE_10BIT_420_PIX_FMTS,
    "vp9": _CUDA_HWDECODE_8BIT_420_PIX_FMTS | _CUDA_HWDECODE_10BIT_420_PIX_FMTS,
    "av1": _CUDA_HWDECODE_8BIT_420_PIX_FMTS | _CUDA_HWDECODE_10BIT_420_PIX_FMTS,
}
_META_SCHEMA_VERSION: Final[int] = 1
_PROBE_TIMEOUT_S: Final[float] = 30.0
_ENCODE_TIMEOUT_S: Final[float] = 7_200.0
_SLICE_TIMEOUT_S: Final[float] = 600.0
_DUAL_GPU_MIN_DURATION_S: Final[float] = 600.0
_CUDA_PROBE_LOCK: Final = threading.Lock()
_CUDA_RUNTIME_PROBE_CACHE: dict[str, tuple[bool, weakref.ReferenceType[Any] | None]] = {}
_CUDA_SCALE_PROBE_CACHE: dict[str, tuple[bool, weakref.ReferenceType[Any] | None]] = {}
_CUDA_GPU_CACHE_TTL_S: Final[float] = 10.0
_CUDA_GPU_INDICES_CACHE: (
    tuple[tuple[int, ...], weakref.ReferenceType[Any] | None, str | None, float] | None
) = None
_REAL_SUBPROCESS_RUN: Final = subprocess.run
_REAL_SUBPROCESS_POPEN: Final = subprocess.Popen


class EpisodeProxyError(RuntimeError):
    """Strict fail-stop error raised when episode proxy probing, building, or slicing fails."""


@dataclass(frozen=True, slots=True)
class EpisodeMediaProxy:
    """Verified shared 640p H.264 proxy video and 48 kHz stereo WAV for one source episode."""

    source_video: Path
    proxy_video_640p: Path
    episode_wav_48k: Path
    source_width: int
    source_height: int
    proxy_width: int
    proxy_height: int
    fps: float
    duration_ms: int
    hwaccel_used: str

    def __post_init__(self) -> None:
        for name, val in (
            ("source_width", self.source_width),
            ("source_height", self.source_height),
            ("proxy_width", self.proxy_width),
            ("proxy_height", self.proxy_height),
            ("duration_ms", self.duration_ms),
        ):
            if type(val) is not int or val <= 0:
                raise ValueError(f"{name} must be a positive int, got {val!r}")
        if (
            isinstance(self.fps, bool)
            or not isinstance(self.fps, int | float)
            or not math.isfinite(self.fps)
            or self.fps <= 0.0
        ):
            raise ValueError(f"fps must be a positive finite number, got {self.fps!r}")
        if not isinstance(self.hwaccel_used, str) or not self.hwaccel_used.strip():
            raise ValueError(f"hwaccel_used must be a non-empty string, got {self.hwaccel_used!r}")


def _assert_not_symlink_or_reparse(path: Path, label: str) -> None:
    if not os.path.lexists(path):
        return
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise EpisodeProxyError(f"Cannot inspect {label} {path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or is_reparse_point(st):
        raise EpisodeProxyError(f"Refusing symlink/reparse {label}: {path}")


def clear_cuda_hwdecode_probe_cache() -> None:
    """Clear per-process runtime CUDA hardware-decode, scale_cuda, and GPU index probe caches."""
    global _CUDA_GPU_INDICES_CACHE
    with _CUDA_PROBE_LOCK:
        _CUDA_RUNTIME_PROBE_CACHE.clear()
        _CUDA_SCALE_PROBE_CACHE.clear()
        _CUDA_GPU_INDICES_CACHE = None


_MIN_CUDA_FREE_VRAM_MIB: Final[int] = 1536
_NA_VRAM_TOKENS: Final[frozenset[str]] = frozenset(
    {"[n/a]", "n/a", "[not supported]", "not supported"}
)


def _parse_cuda_visible_devices(raw: str | None) -> tuple[bool, list[int] | None]:
    """Parse ``CUDA_VISIBLE_DEVICES`` -> ``(hide_all, physical_order_or_none)``."""
    if raw is None:
        return False, None
    stripped = raw.strip()
    if not stripped or stripped == "-1" or stripped.lower() in {"none", "nodevfiles"}:
        return True, []
    phys_order: list[int] = []
    seen: set[int] = set()
    for raw_tok in stripped.split(","):
        tok = raw_tok.strip()
        if not tok:
            continue
        if tok == "-1" or tok.lower() == "none":
            break
        try:
            phys_idx = int(tok)
        except ValueError:
            # Non-integer token (e.g. GPU UUID); leave nvidia-smi indices unmapped.
            return False, None
        if phys_idx < 0:
            break
        if phys_idx not in seen:
            seen.add(phys_idx)
            phys_order.append(phys_idx)
    if not phys_order:
        return True, []
    return False, phys_order


def detect_cuda_gpu_indices() -> tuple[int, ...]:
    """Return available CUDA GPU indices with VRAM headroom from ``nvidia-smi``, or ``()``.

    Respects ``CUDA_VISIBLE_DEVICES`` (remapping visible physical indices to logical ``0..k-1``),
    filters out GPUs below ``1536 MiB`` free VRAM when ``memory.free`` is reported (falling back
    to the single GPU with the most free VRAM if all are below the floor), accepts ``[N/A]`` and
    single-column ``index``-only output, and caches with a ``10.0 s`` monotonic TTL keyed on
    ``subprocess.run`` identity and ``CUDA_VISIBLE_DEVICES``.
    """
    global _CUDA_GPU_INDICES_CACHE
    runner = subprocess.run
    cuda_visible_raw = os.environ.get("CUDA_VISIBLE_DEVICES")
    now = time.monotonic()
    with _CUDA_PROBE_LOCK:
        cached = _CUDA_GPU_INDICES_CACHE
        if cached is not None:
            cached_indices, cached_ref, cached_env, cached_ts = cached
            if (
                cached_ref is not None
                and cached_ref() is runner
                and cached_env == cuda_visible_raw
                and (now - cached_ts) < _CUDA_GPU_CACHE_TTL_S
            ):
                return cached_indices

    hide_all, phys_order = _parse_cuda_visible_devices(cuda_visible_raw)
    entries: list[tuple[int, int | None]] = []
    if not hide_all:
        try:
            proc = runner(
                [
                    "nvidia-smi",
                    "--query-gpu=index,memory.free",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=_PROBE_TIMEOUT_S,
            )
            if proc.returncode == 0:
                seen: set[int] = set()
                valid = True
                for raw_line in proc.stdout.splitlines():
                    tok = raw_line.strip()
                    if not tok:
                        continue
                    parts = [p.strip() for p in tok.split(",")]
                    if len(parts) == 1:
                        try:
                            idx = int(parts[0])
                        except ValueError:
                            valid = False
                            break
                        free_mib: int | None = None
                    elif len(parts) == 2:
                        try:
                            idx = int(parts[0])
                        except ValueError:
                            valid = False
                            break
                        if parts[1].lower() in _NA_VRAM_TOKENS:
                            free_mib = None
                        else:
                            try:
                                free_val = float(parts[1])
                            except ValueError:
                                valid = False
                                break
                            if not math.isfinite(free_val) or free_val < 0.0:
                                valid = False
                                break
                            free_mib = int(free_val)
                    else:
                        valid = False
                        break
                    if idx < 0:
                        valid = False
                        break
                    if idx not in seen:
                        seen.add(idx)
                        entries.append((idx, free_mib))
                if not valid:
                    entries.clear()
        except (OSError, subprocess.SubprocessError):
            entries.clear()

    if phys_order is not None and entries:
        by_phys = dict(entries)
        entries = [
            (logical_idx, by_phys[phys_idx])
            for logical_idx, phys_idx in enumerate(phys_order)
            if phys_idx in by_phys
        ]

    if not entries:
        result: tuple[int, ...] = ()
    else:
        eligible = [
            idx
            for idx, free_mib in entries
            if free_mib is None or free_mib >= _MIN_CUDA_FREE_VRAM_MIB
        ]
        if eligible:
            result = tuple(eligible)
        else:
            best_idx = max(entries, key=lambda e: (e[1] if e[1] is not None else -1, -e[0]))[0]
            result = (best_idx,)
    try:
        runner_ref: weakref.ReferenceType[Any] | None = weakref.ref(runner)
    except TypeError:
        runner_ref = None
    with _CUDA_PROBE_LOCK:
        _CUDA_GPU_INDICES_CACHE = (result, runner_ref, cuda_visible_raw, time.monotonic())
    return result


def _probe_cuda_device_runtime(ffmpeg: Path) -> bool:
    """Return True only when ``ffmpeg`` lists ``cuda`` AND initializes a runtime CUDA device.

    Static Linux FFmpeg builds compile in ``cuda`` (listing it in ``-hwaccels``) even on
    GPU-less hosts where ``libcuda.so.1`` is absent; caching the ``-init_hw_device cuda``
    handshake prevents exit-255 decode failures while avoiding per-clip probe overhead.
    """
    key = str(ffmpeg)
    runner = subprocess.run
    with _CUDA_PROBE_LOCK:
        cached = _CUDA_RUNTIME_PROBE_CACHE.get(key)
        if cached is not None:
            cached_ok, cached_ref = cached
            if cached_ref is not None and cached_ref() is runner:
                return cached_ok

    ok = False
    try:
        proc = runner(
            [str(ffmpeg), "-hide_banner", "-hwaccels"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=_PROBE_TIMEOUT_S,
        )
        methods = (
            {line.strip().lower() for line in proc.stdout.splitlines() if line.strip()}
            if proc.returncode == 0
            else set()
        )
        if "cuda" in methods:
            init_proc = runner(
                [
                    str(ffmpeg),
                    "-hide_banner",
                    "-v",
                    "error",
                    "-init_hw_device",
                    "cuda",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=black:s=16x16:d=0.04",
                    "-f",
                    "null",
                    "-",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=_PROBE_TIMEOUT_S,
            )
            ok = init_proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False

    try:
        runner_ref: weakref.ReferenceType[Any] | None = weakref.ref(runner)
    except TypeError:
        runner_ref = None
    with _CUDA_PROBE_LOCK:
        _CUDA_RUNTIME_PROBE_CACHE[key] = (ok, runner_ref)
    return ok


def probe_cuda_hwdecode_supported(
    ffmpeg: Path,
    codec_name: str,
    *,
    pix_fmt: str | None = None,
) -> bool:
    """Return True when ``codec_name`` (and optional ``pix_fmt``) supports CUDA hwdecode."""
    normalized = codec_name.strip().lower()
    if normalized not in CUDA_HWDECODE_CODECS:
        return False
    if pix_fmt is not None:
        norm_pix = pix_fmt.strip().lower()
        if norm_pix not in _CUDA_HWDECODE_PIX_FMTS_BY_CODEC.get(normalized, frozenset()):
            return False
    return _probe_cuda_device_runtime(ffmpeg)


def probe_cuda_scale_filter_supported(ffmpeg: Path) -> bool:
    """Return True when runtime CUDA init succeeds and ``scale_cuda`` runs on GPU frames.

    Short-circuits immediately when :func:`_probe_cuda_device_runtime` returns ``False`` so
    CPU-only Linux runners never invoke a broken CUDA filter probe.
    """
    if not _probe_cuda_device_runtime(ffmpeg):
        return False

    key = str(ffmpeg)
    runner = subprocess.run
    with _CUDA_PROBE_LOCK:
        cached = _CUDA_SCALE_PROBE_CACHE.get(key)
        if cached is not None:
            cached_ok, cached_ref = cached
            if cached_ref is not None and cached_ref() is runner:
                return cached_ok

    ok = False
    try:
        proc = runner(
            [
                str(ffmpeg),
                "-hide_banner",
                "-v",
                "error",
                "-hwaccel",
                "cuda",
                "-hwaccel_output_format",
                "cuda",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=64x64:d=0.04:r=25",
                "-vf",
                "format=nv12,hwupload_cuda,scale_cuda=-2:640:format=nv12",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=_PROBE_TIMEOUT_S,
        )
        ok = proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False

    try:
        runner_ref: weakref.ReferenceType[Any] | None = weakref.ref(runner)
    except TypeError:
        runner_ref = None
    with _CUDA_PROBE_LOCK:
        _CUDA_SCALE_PROBE_CACHE[key] = (ok, runner_ref)
    return ok


def _probe_video_metadata(video_path: Path, ffmpeg: Path) -> tuple[str, int, int, int, str]:
    """Return ``(codec, width, height, duration_ms, pix_fmt)`` via ffprobe beside ``ffmpeg``."""
    ffprobe = ffprobe_for(ffmpeg)
    if not ffprobe.exists():
        raise EpisodeProxyError(f"ffprobe not found beside ffmpeg: {ffprobe}")
    try:
        proc = subprocess.run(
            [
                str(ffprobe),
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_name,pix_fmt,width,height,duration,nb_frames:format=duration",
                "-of",
                "json",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=_PROBE_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise EpisodeProxyError(f"ffprobe failed on {video_path}: {exc}") from exc
    if proc.returncode != 0:
        raise EpisodeProxyError(
            f"ffprobe exited {proc.returncode} on {video_path}: {proc.stderr[-300:]}"
        )
    try:
        doc = json.loads(proc.stdout)
    except ValueError as exc:
        raise EpisodeProxyError(f"ffprobe emitted invalid JSON for {video_path}: {exc}") from exc
    if not isinstance(doc, dict):
        raise EpisodeProxyError(f"ffprobe emitted non-object JSON for {video_path}")
    streams = doc.get("streams")
    if not isinstance(streams, list) or not streams or not isinstance(streams[0], dict):
        raise EpisodeProxyError(f"No video stream found in {video_path}")
    vstream = streams[0]
    codec_name = str(vstream.get("codec_name") or "").strip().lower()
    pix_fmt = str(vstream.get("pix_fmt") or "").strip().lower()
    raw_nb = vstream.get("nb_frames")
    if raw_nb is not None:
        nb_text = str(raw_nb).strip()
        if nb_text and nb_text.lower() != "n/a":
            try:
                nb_frames = int(nb_text)
            except ValueError:
                nb_frames = None
            if nb_frames is not None and nb_frames <= 0:
                raise EpisodeProxyError(f"Video stream has zero frames in {video_path}")
    try:
        width = int(vstream["width"])
        height = int(vstream["height"])
    except (KeyError, TypeError, ValueError) as exc:
        raise EpisodeProxyError(f"Missing video dimensions in {video_path}") from exc
    if width <= 0 or height <= 0:
        raise EpisodeProxyError(f"Invalid video dimensions {width}x{height} in {video_path}")

    raw_fmt = doc.get("format")
    fmt: dict[str, Any] = raw_fmt if isinstance(raw_fmt, dict) else {}
    duration_s: float | None = None
    for raw in (fmt.get("duration"), vstream.get("duration")):
        if raw is None:
            continue
        text = str(raw).strip()
        if not text or text.lower() == "n/a":
            continue
        try:
            val = float(text)
        except ValueError:
            continue
        if math.isfinite(val) and val > 0.0:
            duration_s = val
            break
    if duration_s is None:
        raise EpisodeProxyError(f"ffprobe returned no valid duration for {video_path}")
    duration_ms = max(1, int(round(duration_s * 1000.0)))
    return codec_name, width, height, duration_ms, pix_fmt


def _unpack_video_metadata(
    meta: tuple[str, int, int, int] | tuple[str, int, int, int, str],
) -> tuple[str, int, int, int, str | None]:
    if len(meta) == 5:
        return meta[0], meta[1], meta[2], meta[3], meta[4]
    return meta[0], meta[1], meta[2], meta[3], None


def _load_cached_proxy(
    *,
    meta_path: Path,
    source_video: Path,
    proxy_path: Path,
    wav_path: Path,
    source_size: int,
    source_mtime_ns: int,
    target_height: int,
    fps: float,
    hwdecode: Literal["auto", "cuda", "off"],
) -> EpisodeMediaProxy | None:
    _assert_not_symlink_or_reparse(meta_path, "episode proxy sidecar")
    _assert_not_symlink_or_reparse(proxy_path, "episode proxy video")
    _assert_not_symlink_or_reparse(wav_path, "episode proxy wav")
    if not (meta_path.is_file() and proxy_path.is_file() and wav_path.is_file()):
        return None
    if proxy_path.stat().st_size <= 0 or wav_path.stat().st_size <= 0:
        return None
    try:
        saved = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(saved, dict):
        return None
    if (
        saved.get("schema_version") != _META_SCHEMA_VERSION
        or saved.get("source_size") != source_size
        or saved.get("source_mtime_ns") != source_mtime_ns
        or saved.get("target_height") != target_height
        or not isinstance(saved.get("fps"), int | float)
        or not math.isclose(float(saved["fps"]), fps, rel_tol=0.0, abs_tol=1e-6)
    ):
        return None
    hwaccel_used = saved.get("hwaccel_used")
    if not isinstance(hwaccel_used, str) or not hwaccel_used.strip():
        return None
    if hwdecode == "cuda" and hwaccel_used != "cuda":
        return None
    try:
        return EpisodeMediaProxy(
            source_video=source_video,
            proxy_video_640p=proxy_path,
            episode_wav_48k=wav_path,
            source_width=int(saved["source_width"]),
            source_height=int(saved["source_height"]),
            proxy_width=int(saved["proxy_width"]),
            proxy_height=int(saved["proxy_height"]),
            fps=float(saved["fps"]),
            duration_ms=int(saved["duration_ms"]),
            hwaccel_used=hwaccel_used,
        )
    except (KeyError, TypeError, ValueError):
        return None


def _proxy_encode_args(
    use_nvenc: bool,
    gop: int,
    *,
    cuda_frames: bool = False,
    gpu_index: int | None = None,
) -> list[str]:
    if use_nvenc:
        args = [
            "-c:v",
            Encoder.NVENC.value,
        ]
        if gpu_index is not None:
            args.extend(["-gpu", str(gpu_index)])
        args.extend(
            [
                "-preset",
                "p1",
                "-rc",
                "vbr",
                "-cq",
                "26",
                "-b:v",
                "0",
                "-g",
                str(gop),
                "-bf",
                "0",
            ]
        )
        # Pure-GPU CUDA frames already carry NV12 surfaces from scale_cuda; forcing -pix_fmt yuv420p
        # injects a software format filter that fails on AV_PIX_FMT_CUDA links.
        if not cuda_frames:
            args.extend(["-pix_fmt", "yuv420p"])
        return args
    return [
        "-c:v",
        Encoder.X264.value,
        "-preset",
        "ultrafast",
        "-crf",
        "24",
        "-g",
        str(gop),
        "-keyint_min",
        str(gop),
        "-sc_threshold",
        "0",
        "-bf",
        "0",
        "-pix_fmt",
        "yuv420p",
    ]


def build_or_load_episode_proxy(
    source_video: Path,
    work_dir: Path,
    *,
    ffmpeg: Path,
    target_height: int = 640,
    fps: float = 25.0,
    hwdecode: Literal["auto", "cuda", "off"] = "auto",
) -> EpisodeMediaProxy:
    """Build or load cached 640p H.264 GOP-25 proxy video and 48 kHz stereo PCM WAV."""
    if not source_video.is_file():
        raise EpisodeProxyError(f"Source video not found: {source_video}")
    if type(target_height) is not int or target_height < 64 or target_height % 2 != 0:
        raise ValueError(f"target_height must be an even int >= 64, got {target_height!r}")
    if (
        isinstance(fps, bool)
        or not isinstance(fps, int | float)
        or not math.isfinite(fps)
        or fps <= 0.0
    ):
        raise ValueError(f"fps must be a positive finite number, got {fps!r}")
    if hwdecode not in ("auto", "cuda", "off"):
        raise ValueError(f"hwdecode must be 'auto', 'cuda', or 'off', got {hwdecode!r}")

    _assert_not_symlink_or_reparse(work_dir, "episode proxy work_dir")
    work_dir.mkdir(parents=True, exist_ok=True)

    src_stat = source_video.stat()
    source_size = int(src_stat.st_size)
    source_mtime_ns = int(src_stat.st_mtime_ns)
    if source_size <= 0:
        raise EpisodeProxyError(f"Source video is empty: {source_video}")

    proxy_path = work_dir / f"episode_proxy_{target_height}p.mp4"
    wav_path = work_dir / "episode_audio_48k.wav"
    meta_path = work_dir / f"episode_proxy_{target_height}p.meta.json"

    cached = _load_cached_proxy(
        meta_path=meta_path,
        source_video=source_video,
        proxy_path=proxy_path,
        wav_path=wav_path,
        source_size=source_size,
        source_mtime_ns=source_mtime_ns,
        target_height=target_height,
        fps=float(fps),
        hwdecode=hwdecode,
    )
    if cached is not None:
        return cached

    codec_name, src_w, src_h, duration_ms, pix_fmt = _unpack_video_metadata(
        _probe_video_metadata(source_video, ffmpeg)
    )
    nvenc_ok = encoder_available(Encoder.NVENC, ffmpeg)
    cuda_supported = probe_cuda_hwdecode_supported(ffmpeg, codec_name, pix_fmt=pix_fmt)

    if hwdecode == "off":
        use_cuda_decode = False
    elif hwdecode == "cuda":
        if not cuda_supported:
            raise EpisodeProxyError(
                f"CUDA hardware decode requested (hwdecode='cuda'), but codec={codec_name!r}, "
                f"pix_fmt={pix_fmt!r} or ffmpeg -hwaccels cuda is unsupported "
                f"(zero silent CPU fallback)"
            )
        use_cuda_decode = True
    else:
        # Auto mode requires both allowlisted CUDA hwaccel and a working NVIDIA runtime probe
        # so CPU-only CI runners whose static ffmpeg lists `cuda` never fail on libcuda.
        use_cuda_decode = cuda_supported and nvenc_ok

    hwaccel_used = "cuda" if use_cuda_decode else "cpu"
    gop = max(1, int(round(float(fps))))
    # Preserve aspect ratio, cap height at target_height, and force even width/height for yuv420p.
    out_h = max(2, (min(src_h, target_height) // 2) * 2)
    out_w = max(2, (int(round(src_w * (out_h / float(max(1, src_h))))) // 2) * 2)
    use_nvenc = nvenc_ok and out_w >= 160 and out_h >= 64
    use_cuda_scale = (
        hwaccel_used == "cuda" and use_nvenc and probe_cuda_scale_filter_supported(ffmpeg)
    )
    hwaccel_in_args: tuple[str, ...]
    if use_cuda_scale:
        hwaccel_in_args = ("-hwaccel", "cuda", "-hwaccel_output_format", "cuda")
        vf_expr = f"fps={float(fps):g},scale_cuda=-2:{out_h}:format=nv12"
    elif use_cuda_decode:
        hwaccel_in_args = ("-hwaccel", "cuda")
        vf_expr = f"fps={float(fps):g},scale=-2:{out_h}"
    else:
        hwaccel_in_args = ()
        vf_expr = f"fps={float(fps):g},scale=-2:{out_h}"

    token = uuid.uuid4().hex[:12]
    tmp_proxy = work_dir / f".{token}.proxy.mp4"
    tmp_wav = work_dir / f".{token}.audio.wav"
    tmp_part0 = work_dir / f".{token}.part0.mp4"
    tmp_part1 = work_dir / f".{token}.part1.mp4"
    tmp_concat = work_dir / f".{token}.concat.txt"

    duration_s = duration_ms / 1000.0
    gpu_indices = detect_cuda_gpu_indices() if (hwaccel_used == "cuda" and use_nvenc) else ()
    mid_frame = int(round((duration_s / 2.0) * float(fps)))
    use_dual_gpu = (
        len(gpu_indices) >= 2 and duration_s >= _DUAL_GPU_MIN_DURATION_S and mid_frame >= 1
    )

    def _run_ffmpeg_step(step_cmd: list[str], label: str) -> None:
        try:
            proc = subprocess.run(
                step_cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=_ENCODE_TIMEOUT_S,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise EpisodeProxyError(f"{label} failed: {exc}") from exc
        if proc.returncode != 0:
            raise EpisodeProxyError(
                f"{label} exited {proc.returncode} (hwaccel={hwaccel_used}): {proc.stderr[-400:]}"
            )

    try:
        if use_dual_gpu:
            g0, g1 = gpu_indices[0], gpu_indices[1]
            mid_s = mid_frame / float(fps)
            fps_str = f"{float(fps):g}"

            def _gpu_hw_args(gpu_idx: int) -> tuple[str, ...]:
                if use_cuda_scale:
                    return (
                        "-hwaccel",
                        "cuda",
                        "-hwaccel_device",
                        str(gpu_idx),
                        "-hwaccel_output_format",
                        "cuda",
                    )
                return ("-hwaccel", "cuda", "-hwaccel_device", str(gpu_idx))

            cmd_part0: list[str] = [
                str(ffmpeg),
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                *_gpu_hw_args(g0),
                "-i",
                str(source_video),
                "-map",
                "0:v:0",
                "-vf",
                vf_expr,
                "-r",
                fps_str,
                "-frames:v",
                str(mid_frame),
                *_proxy_encode_args(True, gop, cuda_frames=use_cuda_scale, gpu_index=g0),
                "-an",
                "-f",
                "mp4",
                str(tmp_part0),
            ]
            cmd_part1: list[str] = [
                str(ffmpeg),
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                *_gpu_hw_args(g1),
                "-ss",
                f"{mid_s:.6f}",
                "-i",
                str(source_video),
                "-map",
                "0:v:0",
                "-vf",
                vf_expr,
                "-r",
                fps_str,
                *_proxy_encode_args(True, gop, cuda_frames=use_cuda_scale, gpu_index=g1),
                "-an",
                "-f",
                "mp4",
                str(tmp_part1),
            ]
            cmd_audio: list[str] = [
                str(ffmpeg),
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(source_video),
                "-map",
                "0:a:0",
                "-vn",
                "-ac",
                "2",
                "-ar",
                "48000",
                "-c:a",
                "pcm_s16le",
                "-f",
                "wav",
                str(tmp_wav),
            ]
            use_tracked_popen = (
                subprocess.Popen is not _REAL_SUBPROCESS_POPEN
                or subprocess.run is _REAL_SUBPROCESS_RUN
            )
            live_procs: set[subprocess.Popen[str]] = set()
            procs_lock = threading.Lock()
            cancel_dual = threading.Event()

            def _terminate_live_procs() -> None:
                with procs_lock:
                    snapshot = list(live_procs)
                for p in snapshot:
                    if p.poll() is None:
                        with suppress(OSError):
                            p.terminate()
                for p in snapshot:
                    if p.poll() is None:
                        try:
                            p.wait(timeout=2.0)
                        except (OSError, subprocess.SubprocessError):
                            with suppress(OSError, subprocess.SubprocessError):
                                p.kill()
                                p.wait(timeout=2.0)

            def _run_dual_step(step_cmd: list[str], label: str) -> None:
                if cancel_dual.is_set():
                    return
                if not use_tracked_popen:
                    _run_ffmpeg_step(step_cmd, label)
                    return
                try:
                    proc = subprocess.Popen(
                        step_cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    raise EpisodeProxyError(f"{label} failed: {exc}") from exc
                with procs_lock:
                    live_procs.add(proc)
                    aborted_early = cancel_dual.is_set()
                if aborted_early:
                    with suppress(OSError):
                        proc.terminate()
                try:
                    _out, err = proc.communicate(timeout=_ENCODE_TIMEOUT_S)
                except subprocess.TimeoutExpired as exc:
                    with suppress(OSError, subprocess.SubprocessError):
                        proc.kill()
                        proc.communicate(timeout=2.0)
                    raise EpisodeProxyError(f"{label} failed: {exc}") from exc
                except (OSError, subprocess.SubprocessError) as exc:
                    raise EpisodeProxyError(f"{label} failed: {exc}") from exc
                finally:
                    with procs_lock:
                        live_procs.discard(proc)
                if cancel_dual.is_set():
                    return
                if proc.returncode != 0:
                    raise EpisodeProxyError(
                        f"{label} exited {proc.returncode} (hwaccel={hwaccel_used}): "
                        f"{(err or '')[-400:]}"
                    )

            dual_aborted = False
            pool = ThreadPoolExecutor(max_workers=3)
            futs: list[Future[None]] = []
            try:
                futs = [
                    pool.submit(_run_dual_step, cmd_part0, f"Episode proxy GPU {g0} half 0"),
                    pool.submit(_run_dual_step, cmd_part1, f"Episode proxy GPU {g1} half 1"),
                    pool.submit(_run_dual_step, cmd_audio, "Episode proxy audio extraction"),
                ]
                for fut in as_completed(futs):
                    fut.result()
            except BaseException:
                dual_aborted = True
                cancel_dual.set()
                for pending in futs:
                    pending.cancel()
                _terminate_live_procs()
                raise
            finally:
                pool.shutdown(wait=not dual_aborted, cancel_futures=True)
            if not tmp_part0.is_file() or tmp_part0.stat().st_size <= 0:
                raise EpisodeProxyError(f"Episode proxy half 0 produced no bytes: {tmp_part0}")
            if not tmp_part1.is_file() or tmp_part1.stat().st_size <= 0:
                raise EpisodeProxyError(f"Episode proxy half 1 produced no bytes: {tmp_part1}")

            p0_escaped = tmp_part0.resolve().as_posix().replace("'", "'\\''")
            p1_escaped = tmp_part1.resolve().as_posix().replace("'", "'\\''")
            tmp_concat.write_text(
                f"file '{p0_escaped}'\nfile '{p1_escaped}'\n",
                encoding="utf-8",
            )
            cmd_concat: list[str] = [
                str(ffmpeg),
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(tmp_concat),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                "-f",
                "mp4",
                str(tmp_proxy),
            ]
            _run_ffmpeg_step(cmd_concat, "Episode proxy lossless concat")
        else:
            single_gpu_idx: int | None = (
                gpu_indices[0] if (hwaccel_used == "cuda" and use_nvenc and gpu_indices) else None
            )
            if single_gpu_idx is not None:
                single_hw_args: tuple[str, ...] = (
                    (
                        "-hwaccel",
                        "cuda",
                        "-hwaccel_device",
                        str(single_gpu_idx),
                        "-hwaccel_output_format",
                        "cuda",
                    )
                    if use_cuda_scale
                    else ("-hwaccel", "cuda", "-hwaccel_device", str(single_gpu_idx))
                )
            else:
                single_hw_args = hwaccel_in_args
            cmd: list[str] = [
                str(ffmpeg),
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                *single_hw_args,
                "-i",
                str(source_video),
                "-map",
                "0:v:0",
                "-vf",
                vf_expr,
                *_proxy_encode_args(
                    use_nvenc, gop, cuda_frames=use_cuda_scale, gpu_index=single_gpu_idx
                ),
                "-an",
                "-movflags",
                "+faststart",
                "-f",
                "mp4",
                str(tmp_proxy),
                "-map",
                "0:a:0",
                "-vn",
                "-ac",
                "2",
                "-ar",
                "48000",
                "-c:a",
                "pcm_s16le",
                "-f",
                "wav",
                str(tmp_wav),
            ]
            _run_ffmpeg_step(cmd, "Episode proxy ffmpeg")

        if not tmp_proxy.is_file() or tmp_proxy.stat().st_size <= 0:
            raise EpisodeProxyError(f"Episode proxy ffmpeg produced no video bytes: {tmp_proxy}")
        if not tmp_wav.is_file() or tmp_wav.stat().st_size <= 44:
            raise EpisodeProxyError(f"Episode proxy ffmpeg produced no audio bytes: {tmp_wav}")

        _, proxy_w, proxy_h, _, _ = _unpack_video_metadata(_probe_video_metadata(tmp_proxy, ffmpeg))
        replace_atomic(tmp_proxy, proxy_path)
        replace_atomic(tmp_wav, wav_path)
    except BaseException:
        tmp_proxy.unlink(missing_ok=True)
        tmp_wav.unlink(missing_ok=True)
        raise
    finally:
        tmp_part0.unlink(missing_ok=True)
        tmp_part1.unlink(missing_ok=True)
        tmp_concat.unlink(missing_ok=True)

    meta_doc: dict[str, Any] = {
        "schema_version": _META_SCHEMA_VERSION,
        "source_video": str(source_video),
        "source_size": source_size,
        "source_mtime_ns": source_mtime_ns,
        "target_height": target_height,
        "fps": float(fps),
        "source_width": src_w,
        "source_height": src_h,
        "proxy_width": proxy_w,
        "proxy_height": proxy_h,
        "duration_ms": duration_ms,
        "hwaccel_used": hwaccel_used,
    }
    write_text_atomic(meta_path, json.dumps(meta_doc, ensure_ascii=False, indent=2) + "\n")

    return EpisodeMediaProxy(
        source_video=source_video,
        proxy_video_640p=proxy_path,
        episode_wav_48k=wav_path,
        source_width=src_w,
        source_height=src_h,
        proxy_width=proxy_w,
        proxy_height=proxy_h,
        fps=float(fps),
        duration_ms=duration_ms,
        hwaccel_used=hwaccel_used,
    )


def slice_proxy_spans_fast(
    proxy: EpisodeMediaProxy,
    spans: Sequence[tuple[int, int] | Any],
    dest_mp4: Path,
    *,
    ffmpeg: Path,
) -> Path:
    """Assemble a 0-frame-drift tracking proxy from the shared 640p H.264 episode proxy.

    Accepts ``(start_ms, end_ms)`` pairs or :class:`hawedit.assembly.AssemblySpan` objects
    (preserving ``video_head_freeze_ms`` / ``video_tail_freeze_ms`` ``tpad`` holds) and mirrors
    ``render_clip``'s ``assembled_splice_filter`` + ``v=1:a=1`` ``concat`` segment duration
    anchoring so cut timestamps match the 4K render to 0 frames.
    """
    from hawedit.assembly import (
        AssemblySpan,
        assembled_splice_filter,
        clustered_span_input_args,
    )
    from hawedit.sentences import Sentence
    from hawedit.transcripts import Word

    if not proxy.proxy_video_640p.is_file():
        raise EpisodeProxyError(f"Episode proxy video not found: {proxy.proxy_video_640p}")
    if not spans:
        raise ValueError("spans must contain at least one (start_ms, end_ms) interval")

    norm_spans: list[AssemblySpan] = []
    for idx, item in enumerate(spans):
        if isinstance(item, AssemblySpan):
            norm_spans.append(item)
            continue
        if not isinstance(item, tuple | list) or len(item) != 2:
            raise ValueError(f"span[{idx}] must be a (start_ms, end_ms) pair, got {item!r}")
        s_ms, e_ms = item
        if type(s_ms) is not int or type(e_ms) is not int or s_ms < 0 or e_ms <= s_ms:
            raise ValueError(f"span[{idx}] has invalid bounds: ({s_ms!r}, {e_ms!r})")
        norm_spans.append(
            AssemblySpan(
                span_index=idx,
                source_in_ms=s_ms,
                source_out_ms=e_ms,
                duration_ms=e_ms - s_ms,
                sentences=(
                    Sentence(
                        words=(Word(w="_", start_ms=s_ms, end_ms=e_ms, conf=1.0),), complete=True
                    ),
                ),
            )
        )

    min_frame_ms = max(1, int(math.floor(1000.0 / float(proxy.fps))))
    for idx, sp in enumerate(norm_spans):
        span_dur = sp.source_out_ms - sp.source_in_ms
        if span_dur < min_frame_ms:
            raise ValueError(
                f"span[{idx}] duration ({span_dur} ms) is shorter than one proxy frame "
                f"({min_frame_ms} ms at {proxy.fps:g} fps)"
            )

    _assert_not_symlink_or_reparse(dest_mp4, "sliced proxy destination")
    dest_mp4.parent.mkdir(parents=True, exist_ok=True)

    gop = max(1, int(round(proxy.fps)))
    use_nvenc = (
        proxy.hwaccel_used == "cuda"
        and proxy.proxy_width >= 160
        and proxy.proxy_height >= 64
        and encoder_available(Encoder.NVENC, ffmpeg)
    )
    token = uuid.uuid4().hex[:12]
    tmp_out = dest_mp4.parent / f".{token}.slice.mp4"

    source_args, span_input_indices, span_offsets = clustered_span_input_args(
        norm_spans, proxy.proxy_video_640p
    )
    v_splice = assembled_splice_filter(
        norm_spans,
        crossfade_ms=0,
        input_offsets_ms=span_offsets,
        input_indices=span_input_indices,
        fps=proxy.fps,
        video_only=True,
    )

    # Mirror render_clip's v=1:a=1 concat segment-end anchoring using zero-cost silent anchors
    # so non-40ms-aligned spans never accumulate per-span frame truncation drift vs 4K render.
    v_clauses = v_splice.split(";")[:-1]
    a_anchors = [
        (
            "anullsrc=r=48000:cl=mono,"
            f"atrim=duration={(sp.source_out_ms - sp.source_in_ms) / 1000.0:.3f},"
            f"asetpts=PTS-STARTPTS[a{i}]"
        )
        for i, sp in enumerate(norm_spans)
    ]
    concat_in = "".join(f"[v{i}][a{i}]" for i in range(len(norm_spans)))
    filter_complex = ";".join(
        [
            *v_clauses,
            *a_anchors,
            f"{concat_in}concat=n={len(norm_spans)}:v=1:a=1[v_concat][a_concat]",
            "[a_concat]anullsink",
            f"[v_concat]fps={proxy.fps:g}[vout]",
        ]
    )

    cmd: list[str] = [
        str(ffmpeg),
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        *source_args,
        "-filter_complex",
        filter_complex,
        "-map",
        "[vout]",
        *_proxy_encode_args(use_nvenc, gop),
        "-an",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        str(tmp_out),
    ]

    try:
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=_SLICE_TIMEOUT_S,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise EpisodeProxyError(f"Failed to slice proxy spans: {exc}") from exc
        if proc.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size <= 0:
            raise EpisodeProxyError(
                f"Proxy span slice failed (exit {proc.returncode}): {proc.stderr[-300:]}"
            )
        # Refuse publishing header-only / 0-frame MP4 outputs from edge trim boundaries.
        _probe_video_metadata(tmp_out, ffmpeg)
        replace_atomic(tmp_out, dest_mp4)
    except BaseException:
        tmp_out.unlink(missing_ok=True)
        raise

    return dest_mp4
