"""§3 Stage 6 — render. Reframe, burn in captions, encode.

    Reframing, captions, encode. Caption requirements in §4.3 are not optional. Vertical
    reframing tracks the active speaker from diarization plus face detection.

Three things this module refuses to do, each because the alternative fails silently:

**It will not render a clip that has not cleared the gate.** `Clip.assert_renderable()` runs
first, every time. §2 puts a human QC gate before output *always*, and Kurdish invariant #2
forbids rendering a boundary whose sentence is incomplete. A render function that takes an
`in_ms`/`out_ms` pair and trusts them is how a clip that was rejected reaches a client.

**It names what drove the crop.** Static centre, continuous face tracking and future
speaker tracking are distinct artifact values. The current dynamic path follows a smoothed,
continuous dominant face; it does not claim active-speaker association while diarization remains
gated (`BLOCKED.md` #4). A centre crop that called itself reframing would be wrong on a two-shot.

**It will not silently fall back to a software encoder.** §6 puts NVENC on hawapc01. Asking
for NVENC on a machine without it and getting x264 anyway means a throughput measurement that
is quietly about the wrong encoder — the same class of mistake §3 Stage 1 warns about with
published RTF figures. Ask for what is not there and it raises.

**It never encodes into the client-visible path.** ffmpeg writes a private sibling, that file
is measured, and only then is it linked into place with write-once semantics. An interrupted
encode leaves no plausible partial MP4, and a concurrent worker cannot replace the artifact
that won the name first.

The burn-in goes through `captions.subtitle_filter`, which hard-codes `shaping=complex` and an
explicit `fontsdir`. §4.3.1 is emphatic that `auto` must not be relied on and §4.3.4 that
fontconfig must not be trusted to find the font, and the golden render (§4.3.6) proves the
difference is real on this build rather than theoretical.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import struct
import subprocess
import tempfile
import threading
import weakref
import zlib
from collections.abc import Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from enum import Enum
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal

if TYPE_CHECKING:
    from hawedit.assembly import AssemblySpan
    from hawedit.edit_plan import VisualEditPlan

import hawedit.ingest as _ingest_mod
from hawedit.atomic_fs import (
    file_identity,
    is_reparse_point,
    read_bound_file,
    reject_duplicate_json_keys,
    write_bytes_atomic,
)
from hawedit.brand import BrandKit, _validate_ffmpeg_color, logo_overlay_coordinates
from hawedit.captions import (
    FontCoverageError,
    assert_ass_fonts_cover_kurdish,
    assert_captions_within_clip,
    assert_rtl_stack,
    find_ffmpeg,
    subtitle_filter,
)
from hawedit.clip import Clip
from hawedit.ingest import IngestError, probe_duration_ms, probe_stream
from hawedit.measure import AudioMeasurement
from hawedit.silence import (
    SilencePlan,
    audio_cut_fade_filters,
    silence_trim_filter,
)
from hawedit.sound_design import MusicMood, write_cinema_sfx_wav
from hawedit.transcripts import Word

_REAL_PROBE_DURATION_MS: Final = probe_duration_ms
_REAL_PROBE_STREAM: Final = probe_stream
_REAL_INGEST_RUN: Final = _ingest_mod._run
_PROBE_CACHE_LOCK: Final = threading.Lock()
_PROBE_CACHE_MAX_ENTRIES: Final = 512
_ENCODER_AVAILABLE_CACHE: dict[tuple[Any, ...], tuple[bool, weakref.ReferenceType[Any]]] = {}
_FFMPEG_INFO_CACHE: dict[tuple[Any, ...], tuple[tuple[str, str], weakref.ReferenceType[Any]]] = {}
_LINKED_LIBS_CACHE: dict[tuple[Any, ...], tuple[str, weakref.ReferenceType[Any]]] = {}
_DURATION_PROBE_CACHE: dict[tuple[Any, ...], tuple[int, weakref.ReferenceType[Any]]] = {}
_STREAM_PROBE_CACHE: dict[tuple[Any, ...], tuple[str, weakref.ReferenceType[Any]]] = {}
_VIGNETTE_PNG_LOCK: Final = threading.Lock()
_VIGNETTE_PNG_CACHE: dict[tuple[int, int, str, str], Path] = {}
_VIGNETTE_ANGLE_RAD: Final[float] = math.pi / 6.5
_PNG_SIG: Final[bytes] = b"\x89PNG\r\n\x1a\n"

__all__ = [
    "DEFAULT_PUSH_STEP_MS",
    "DEFAULT_PUSH_ZOOM",
    "DELIVERY_AUDIO_RATE",
    "DELIVERY_COLOR_ARGS",
    "DELIVERY_LUFS",
    "DELIVERY_TRUE_PEAK_DB",
    "ENCODER_PROBE_SIZE",
    "NVENC_MIN_FRAME",
    "SPEECH_CHAIN_FILTERS",
    "VERTICAL_HEIGHT",
    "VERTICAL_WIDTH",
    "BRollItem",
    "CinemaMotionPlan",
    "Encoder",
    "LoudnessStats",
    "ProvenanceViolation",
    "Reframe",
    "RenderError",
    "RenderResult",
    "assert_asset_provenance",
    "assert_encoded_span",
    "audio_filter",
    "blurred_fill_filter",
    "build_cinema_motion_filter",
    "clear_render_probe_caches",
    "content_aware_push_schedule",
    "crop_filter",
    "decide_wide_shot_layout",
    "deliverable_video_args",
    "eased_push_schedule",
    "encoder_available",
    "frame_duration_ms",
    "frame_rate",
    "get_or_create_vignette_png",
    "linked_libraries",
    "measure_audio_loudness",
    "measure_final_audio",
    "quality_args",
    "render_clip",
    "resolve_encoder",
    "shot_spans",
    "two_person_split_filter",
    "verify_final_audio_contract",
    "vertical_crop_size",
]

# §4.3's caption geometry is built for 1080x1920, and `render_caption_png` defaults to it.
# Keeping one vertical target means the ASS PlayResX/PlayResY match the frame and libass is
# never scaling text — scaled text is the failure the golden render would otherwise measure.
VERTICAL_WIDTH: Final = 1080
VERTICAL_HEIGHT: Final = 1920

# NVENC's smallest accepted H.264 frame, measured on hawapc01's RTX 3090 Ti with ffmpeg
# 8.1.1: 64x64 and 128x128 write zero bytes with "Frame Dimension less than the minimum
# supported value"; 145x49 encodes. Recorded as a constant so `encoder_available`'s probe
# geometry has something to be checked against — the value itself is NVIDIA's, not ours.
NVENC_MIN_FRAME: Final = (145, 49)

# What `encoder_available` encodes when it asks whether an encoder works. Stage 6's own output
# size, because that is the frame the encoder will really be handed, and because anything
# smaller can fail for reasons that say nothing about availability. See `encoder_available`.
ENCODER_PROBE_SIZE: Final = (VERTICAL_WIDTH, VERTICAL_HEIGHT)

# Broadcast delivery targets Rec.709 color tags to ensure standard sRGB/Rec.709 display
# consistency across modern mobile devices and video platforms (Task T2.10). Both container
# tags and bitstream SPS VUI parameters are populated so decoder probes read bt709.
DELIVERY_COLOR_ARGS: Final[tuple[str, ...]] = (
    "-color_primaries",
    "bt709",
    "-color_trc",
    "bt709",
    "-colorspace",
    "bt709",
    "-bsf:v",
    "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1",
)


class RenderError(RuntimeError):
    """Raised when Stage 6 cannot produce a clip it would be honest to ship."""


# Every platform this pipeline delivers to normalises playback to roughly -14 LUFS, and a
# podcast master sits ten decibels below that. Uploading unnormalised means either the viewer
# reaches for the volume or the platform's own limiter does the job less carefully than this
# does. -1 dBTP of headroom leaves room for the lossy re-encode on the other side to overshoot
# without clipping.
DELIVERY_LUFS: Final = -14.0
DELIVERY_TRUE_PEAK_DB: Final = -1.0
# Pre-AAC ceiling leaves 1.10 dB headroom below -1 dBTP (2.10 dB below 0 dBFS) so FFmpeg's
# native aacenc transient overshoot (up to +1.68 dB on Ch-2 in R6 cand-03) stays strictly below
# digital full scale with Flat factor == 0.000 while loudnorm holds -14.0 LUFS.
PRE_AAC_TRUE_PEAK_LIMITER: Final = "alimiter=limit=-2.10dB:attack=5:release=50:asc=1:level=false"

# 48 kHz stereo is what every target re-encodes to. Handing them 44.1 kHz buys one extra
# resample for nothing.
DELIVERY_AUDIO_RATE: Final = 48_000
DELIVERY_AUDIO_BITRATE: Final = "192k"
# Disable FFmpeg native aacenc twoloop Intensity Stereo / PNS / auto M-S stereo coupling, which
# can inject +3 dB single-channel MDCT spikes on near-mono amix transients past alimiter.
DELIVERY_AAC_ENCODER_ARGS: Final[tuple[str, ...]] = (
    "-aac_is",
    "0",
    "-aac_pns",
    "0",
    "-aac_ms",
    "0",
)
_MIN_ASSEMBLY_SEAM_FADE_MS: Final = 12

# Task T3.2 / D-264 / D-360 / D-364: Native speech conditioning and broadcast mastering chain.
# Order: Highpass rumble cut (80 Hz) -> Adaptive FFT denoiser (-25 dB) ->
# Sibilance de-esser (6 kHz) -> Presence EQ (+1.5 dB @ 3 kHz) ->
# Natural-dynamics speech compressor (-18 dB, 2.2:1, +3.5 dB) -> Lookahead peak limiter (-1.5 dB).
SPEECH_CHAIN_FILTERS: Final = (
    "highpass=f=80:p=2,"
    "afftdn=nf=-25:tn=1,"
    "deesser=i=0.4:m=0.5:f=0.5:s=o,"
    "equalizer=f=3000:t=q:w=1.5:g=1.5,"
    "acompressor=threshold=-18dB:ratio=2.2:attack=10:release=120:makeup=3.5dB,"
    "alimiter=limit=-1.5dB:attack=5:release=50:level=disabled"
)


def _validate_gpu_index(gpu_index: int | None) -> None:
    if gpu_index is not None and (type(gpu_index) is not int or gpu_index < 0):
        raise ValueError(f"gpu_index must be a non-negative int, got {gpu_index!r}")


def clear_render_probe_caches() -> None:
    """Clear per-process FFmpeg, encoder, and media probe caches."""
    with _PROBE_CACHE_LOCK:
        _ENCODER_AVAILABLE_CACHE.clear()
        _FFMPEG_INFO_CACHE.clear()
        _LINKED_LIBS_CACHE.clear()
        _DURATION_PROBE_CACHE.clear()
        _STREAM_PROBE_CACHE.clear()


def _file_stat_key(path: Path) -> tuple[str, int, int] | None:
    try:
        st = path.stat()
        return (str(path.resolve()), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def _cache_get(
    cache: dict[tuple[Any, ...], tuple[Any, weakref.ReferenceType[Any]]],
    key: tuple[Any, ...],
    runner: Any,
) -> tuple[bool, Any]:
    with _PROBE_CACHE_LOCK:
        entry = cache.get(key)
        if entry is not None and entry[1]() is runner:
            return True, entry[0]
    return False, None


def _cache_put(
    cache: dict[tuple[Any, ...], tuple[Any, weakref.ReferenceType[Any]]],
    key: tuple[Any, ...],
    value: Any,
    runner: Any,
) -> None:
    try:
        ref: weakref.ReferenceType[Any] = weakref.ref(runner)
    except TypeError:
        return
    with _PROBE_CACHE_LOCK:
        if len(cache) >= _PROBE_CACHE_MAX_ENTRIES:
            cache.clear()
        cache[key] = (value, ref)


def _cached_probe_duration_ms(path: Path, binary: Path) -> int:
    if (
        probe_duration_ms is not _REAL_PROBE_DURATION_MS
        or _ingest_mod.probe_duration_ms is not _REAL_PROBE_DURATION_MS
        or _ingest_mod.probe_stream is not _REAL_PROBE_STREAM
        or _ingest_mod._run is not _REAL_INGEST_RUN
    ):
        return probe_duration_ms(path, binary)
    stat_key = _file_stat_key(path)
    if stat_key is None:
        return probe_duration_ms(path, binary)
    runner = subprocess.run
    cache_key = (str(binary), stat_key, id(runner))
    hit, cached_val = _cache_get(_DURATION_PROBE_CACHE, cache_key, runner)
    if hit:
        return int(cached_val)
    val = probe_duration_ms(path, binary)
    _cache_put(_DURATION_PROBE_CACHE, cache_key, val, runner)
    return val


def _cached_probe_stream(
    path: Path, entries: str, binary: Path | None, *, video_only: bool = False
) -> str:
    if (
        probe_stream is not _REAL_PROBE_STREAM
        or _ingest_mod.probe_stream is not _REAL_PROBE_STREAM
        or _ingest_mod._run is not _REAL_INGEST_RUN
    ):
        return probe_stream(path, entries, binary, video_only=video_only)
    stat_key = _file_stat_key(path)
    if stat_key is None:
        return probe_stream(path, entries, binary, video_only=video_only)
    runner = subprocess.run
    cache_key = (
        str(binary) if binary is not None else "",
        stat_key,
        entries,
        video_only,
        id(runner),
    )
    hit, cached_val = _cache_get(_STREAM_PROBE_CACHE, cache_key, runner)
    if hit:
        return str(cached_val)
    val = probe_stream(path, entries, binary, video_only=video_only)
    _cache_put(_STREAM_PROBE_CACHE, cache_key, val, runner)
    return val


def _probe_ffmpeg_version_and_buildconf(binary: Path) -> tuple[str, str]:
    runner = subprocess.run
    bin_key = _file_stat_key(binary) or (str(binary), -1, -1)
    cache_key = (bin_key, id(runner))
    hit, cached_val = _cache_get(_FFMPEG_INFO_CACHE, cache_key, runner)
    if hit:
        return str(cached_val[0]), str(cached_val[1])
    try:
        version_proc = runner(
            [str(binary), "-hide_banner", "-version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30.0,
        )
        buildconf_proc = runner(
            [str(binary), "-hide_banner", "-buildconf"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30.0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RenderError(f"failed to probe ffmpeg {binary}: {exc}") from exc
    version_lines = version_proc.stdout.splitlines()
    if version_proc.returncode != 0 or not version_lines:
        raise RenderError(
            f"failed to read ffmpeg version from {binary} (exit {version_proc.returncode})"
        )
    if buildconf_proc.returncode != 0:
        raise RenderError(
            f"failed to read ffmpeg buildconf from {binary} (exit {buildconf_proc.returncode})"
        )
    info = (version_lines[0], buildconf_proc.stdout)
    _cache_put(_FFMPEG_INFO_CACHE, cache_key, info, runner)
    return info


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + chunk_type
        + data
        + struct.pack(">I", zlib.crc32(chunk_type + data) & 0xFFFFFFFF)
    )


def _lstat_vignette_path(path: Path, *, current_uid: int | None) -> os.stat_result | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    file_attrs = int(getattr(st, "st_file_attributes", 0))
    reparse_flag = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
    if stat.S_ISLNK(st.st_mode) or (reparse_flag and (file_attrs & reparse_flag)):
        raise RenderError(f"refusing symlink/reparse vignette cache path: {path}")
    if current_uid is not None and st.st_uid != current_uid:
        raise RenderError(
            f"refusing vignette cache path owned by uid {st.st_uid} "
            f"(expected {current_uid}): {path}"
        )
    return st


def _is_valid_vignette_png(path: Path, *, current_uid: int | None) -> bool:
    st = _lstat_vignette_path(path, current_uid=current_uid)
    if st is None or not stat.S_ISREG(st.st_mode) or st.st_size <= 33:
        return False
    try:
        with path.open("rb") as fh:
            return fh.read(len(_PNG_SIG)) == _PNG_SIG
    except OSError:
        return False


def get_or_create_vignette_png(
    width: int,
    height: int,
    *,
    cache_dir: Path | None = None,
    angle_rad: float = _VIGNETTE_ANGLE_RAD,
) -> Path:
    """Return a cached static RGBA radial-vignette PNG matching FFmpeg ``vignette=PI/6.5``.

    Precomputes ``alpha = 1 - cos(d * angle)^4`` over black RGB once per ``(width, height)`` so
    FFmpeg composites via SIMD ``overlay`` instead of single-threaded per-frame CPU ``vignette``.
    """
    if type(width) is not int or type(height) is not int or width < 2 or height < 2:
        raise ValueError(f"width and height must be ints >= 2, got {width!r}x{height!r}")
    if (
        isinstance(angle_rad, bool)
        or not isinstance(angle_rad, int | float)
        or not math.isfinite(angle_rad)
        or not (0.0 < float(angle_rad) < math.pi / 2.0)
    ):
        raise ValueError(f"angle_rad must be finite in (0, pi/2), got {angle_rad!r}")

    getuid_fn = getattr(os, "getuid", None)
    current_uid: int | None = int(getuid_fn()) if callable(getuid_fn) else None
    if cache_dir is not None:
        root = cache_dir
    else:
        dirname = (
            f"hawedit_vignette_cache_{current_uid}"
            if current_uid is not None
            else "hawedit_vignette_cache"
        )
        root = Path(tempfile.gettempdir()) / dirname
    angle_tag = f"{float(angle_rad):.6f}".replace(".", "p")
    cache_key = (width, height, angle_tag, str(root))
    with _VIGNETTE_PNG_LOCK:
        cached = _VIGNETTE_PNG_CACHE.get(cache_key)
        if cached is not None and _is_valid_vignette_png(cached, current_uid=current_uid):
            return cached

        root_st = _lstat_vignette_path(root, current_uid=current_uid)
        if root_st is None:
            root.mkdir(
                parents=True, exist_ok=True, mode=0o700 if current_uid is not None else 0o777
            )
            _lstat_vignette_path(root, current_uid=current_uid)
        elif not stat.S_ISDIR(root_st.st_mode):
            raise RenderError(f"vignette cache root is not a directory: {root}")
        dest = root / f"vignette_{width}x{height}_{angle_tag}.png"
        if not _is_valid_vignette_png(dest, current_uid=current_uid):
            import numpy as np

            xs = np.arange(width, dtype=np.float64)[np.newaxis, :] - (width * 0.5)
            ys = np.arange(height, dtype=np.float64)[:, np.newaxis] - (height * 0.5)
            dmax = math.hypot(width * 0.5, height * 0.5)
            dist = np.hypot(xs, ys) / dmax
            cos_v = np.cos(np.minimum(dist * float(angle_rad), math.pi * 0.5))
            alpha_f = np.clip(1.0 - np.power(cos_v, 4.0), 0.0, 1.0)
            alpha_u8 = np.rint(alpha_f * 255.0).astype(np.uint8)

            rgba = np.zeros((height, width, 4), dtype=np.uint8)
            rgba[:, :, 3] = alpha_u8
            scanlines = np.empty((height, width * 4 + 1), dtype=np.uint8)
            scanlines[:, 0] = 0
            scanlines[:, 1:] = rgba.reshape(height, width * 4)
            ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
            png_bytes = (
                _PNG_SIG
                + _png_chunk(b"IHDR", ihdr)
                + _png_chunk(b"IDAT", zlib.compress(scanlines.tobytes(), level=1))
                + _png_chunk(b"IEND", b"")
            )
            write_bytes_atomic(dest, png_bytes)
        _VIGNETTE_PNG_CACHE[cache_key] = dest
        return dest


def quality_args(encoder: Encoder, crf: int, *, gpu_index: int | None = None) -> list[str]:
    """The flags that actually make `encoder` hold a constant quality.

    **`-crf` is silently ignored by NVENC**, and that is not a style preference — measured on
    hawapc01 with ffmpeg 8.1.1, `-crf 18` and `-crf 30` into `h264_nvenc` produce byte-for-byte
    identical output (976,781 bytes for the same 3 s 1080x1920 source). So every render on the
    machine §6 designates for NVENC ignored the quality argument it was given and encoded at
    the driver's default rate-control instead. `-rc vbr -cq N -b:v 0` responds: the same two
    values give 5,412,913 and 1,763,082 bytes.

    This is `encoder_available`'s lesson a second time — the encoder accepting an option is not
    the encoder honouring it — and the reason both numbers above are in this docstring rather
    than in a commit message.
    """
    _validate_gpu_index(gpu_index)
    if encoder is Encoder.NVENC:
        # -b:v 0 is required: without it NVENC caps the constant-quality result at a default
        # bitrate ceiling and the cq value stops mattering again at the top of the range.
        args = ["-rc", "vbr", "-cq", str(crf), "-b:v", "0"]
        if gpu_index is not None:
            args.extend(["-gpu", str(gpu_index)])
        return args
    return ["-crf", str(crf)]


def deliverable_video_args(
    encoder: Encoder,
    crf: int = 20,
    fps: float = 25.0,
    *,
    deliverable: bool = True,
    gpu_index: int | None = None,
) -> list[str]:
    """The encoder flags for broadcast delivery vs working renders (Task T2.10).

    Deliverable profile targets 8–12 Mbps vertical output at 1080x1920:
    - NVENC: -preset p6 -profile:v high -bf 3 -spatial-aq 1 -temporal-aq 1
      -rc vbr -cq <crf> -b:v 0 -g <2*fps>
    - libx264: -preset slow -profile:v high -bf 3 -crf <crf> -g <2*fps>

    Working renders keep -cq 27 / -crf 27 via quality_args.
    """
    _validate_gpu_index(gpu_index)
    if not deliverable:
        return quality_args(encoder, crf, gpu_index=gpu_index)

    gop = str(max(1, round(2 * fps)))
    if encoder is Encoder.NVENC:
        args = [
            "-preset",
            "p6",
            "-profile:v",
            "high",
            "-bf",
            "3",
            "-spatial-aq",
            "1",
            "-temporal-aq",
            "1",
            "-rc",
            "vbr",
            "-cq",
            str(crf),
            "-b:v",
            "0",
            "-g",
            gop,
        ]
        if gpu_index is not None:
            args.extend(["-gpu", str(gpu_index)])
        return args
    return [
        "-preset",
        "slow",
        "-profile:v",
        "high",
        "-bf",
        "3",
        "-crf",
        str(crf),
        "-g",
        gop,
    ]


@dataclass(frozen=True, slots=True)
class LoudnessStats:
    """EBU R128 loudness statistics from FFmpeg loudnorm filter output."""

    input_i: float
    input_tp: float
    input_lra: float
    input_thresh: float
    target_offset: float
    output_i: float | None = None
    output_tp: float | None = None
    output_lra: float | None = None
    output_thresh: float | None = None
    normalization_type: str = "linear"

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_i": self.input_i,
            "input_tp": self.input_tp,
            "input_lra": self.input_lra,
            "input_thresh": self.input_thresh,
            "target_offset": self.target_offset,
            "output_i": self.output_i,
            "output_tp": self.output_tp,
            "output_lra": self.output_lra,
            "output_thresh": self.output_thresh,
            "normalization_type": self.normalization_type,
        }

    @staticmethod
    def from_dict(data: dict[str, Any]) -> LoudnessStats:
        return LoudnessStats(
            input_i=float(data["input_i"]),
            input_tp=float(data["input_tp"]),
            input_lra=float(data["input_lra"]),
            input_thresh=float(data["input_thresh"]),
            target_offset=float(data["target_offset"]),
            output_i=float(data["output_i"]) if data.get("output_i") is not None else None,
            output_tp=float(data["output_tp"]) if data.get("output_tp") is not None else None,
            output_lra=float(data["output_lra"]) if data.get("output_lra") is not None else None,
            output_thresh=float(data["output_thresh"])
            if data.get("output_thresh") is not None
            else None,
            normalization_type=str(data.get("normalization_type", "linear")),
        )


def _parse_loudnorm_stats(stderr_text: str, default_norm_type: str = "linear") -> LoudnessStats:
    """Extract and parse the loudnorm JSON block from FFmpeg stderr."""
    match = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", stderr_text)
    if not match:
        raise RenderError(
            f"failed to parse loudnorm JSON from FFmpeg output:\n{stderr_text[-1000:]}"
        )
    try:
        data = json.loads(match.group(0))
        return LoudnessStats(
            input_i=float(data["input_i"]),
            input_tp=float(data["input_tp"]),
            input_lra=float(data["input_lra"]),
            input_thresh=float(data["input_thresh"]),
            target_offset=float(data["target_offset"]),
            output_i=float(data["output_i"]) if "output_i" in data else None,
            output_tp=float(data["output_tp"]) if "output_tp" in data else None,
            output_lra=float(data["output_lra"]) if "output_lra" in data else None,
            output_thresh=float(data["output_thresh"]) if "output_thresh" in data else None,
            normalization_type=str(data.get("normalization_type", default_norm_type)),
        )
    except (KeyError, ValueError, json.JSONDecodeError) as exc:
        raise RenderError(f"invalid loudnorm JSON statistics: {exc}") from exc


def measure_audio_loudness(
    source: Path,
    in_ms: int,
    duration_ms: int,
    binary: Path | None = None,
    speech_chain: bool = False,
    retained_intervals_ms: Sequence[tuple[int, int]] = (),
    assembly_spans: Sequence[AssemblySpan] | None = None,
) -> LoudnessStats:
    """Pass 1 of two-pass EBU R128 loudness measurement (Task T3.1 / T3.2).

    Executes FFmpeg with loudnorm print_format=json into null muxer to measure
    integrated loudness, true peak, loudness range, input threshold, and target offset.
    If `speech_chain=True`, conditioning filters (highpass, afftdn, deesser, EQ)
    are applied so measurement reflects the final conditioned signal.
    If `assembly_spans` is non-empty, measures the exact spliced source spans.
    If `retained_intervals_ms` has multiple segments, dead air is excised before measurement.
    """
    if binary is None:
        binary = find_ffmpeg()
    if binary is None:
        raise RenderError(
            "cannot measure loudness: no ffmpeg available — "
            "run hawedit-ffmpeg-setup or set HAWEDIT_FFMPEG"
        )
    if not source.exists():
        raise RenderError(f"cannot measure loudness: source file {source} does not exist")
    if duration_ms <= 0:
        raise RenderError(f"cannot measure loudness: invalid duration {duration_ms}ms")

    af_chain = (
        f"{SPEECH_CHAIN_FILTERS},"
        f"loudnorm=I={DELIVERY_LUFS:g}:TP={DELIVERY_TRUE_PEAK_DB:g}:LRA=11:print_format=json"
        if speech_chain
        else f"loudnorm=I={DELIVERY_LUFS:g}:TP={DELIVERY_TRUE_PEAK_DB:g}:LRA=11:print_format=json"
    )

    has_assembly = assembly_spans is not None and len(assembly_spans) > 0
    clustered_input_args: list[str] = []
    span_input_indices: tuple[int, ...] = ()
    if has_assembly and assembly_spans is not None:
        from hawedit.assembly import clustered_span_input_args

        clustered_input_args, span_input_indices, span_offsets = clustered_span_input_args(
            assembly_spans, source
        )
        input_cut_args: list[str] = []
        intervals_for_trim = tuple(
            (sp.source_in_ms - off, sp.source_out_ms - off)
            for sp, off in zip(assembly_spans, span_offsets, strict=True)
        )
    elif retained_intervals_ms and (
        len(retained_intervals_ms) > 1
        or retained_intervals_ms[0][0] > 0
        or retained_intervals_ms[0][1] < duration_ms
    ):
        intervals_for_trim = tuple(retained_intervals_ms)
        input_cut_args = ["-ss", f"{in_ms / 1000:.3f}", "-t", f"{duration_ms / 1000:.3f}"]
    else:
        intervals_for_trim = ()
        input_cut_args = ["-ss", f"{in_ms / 1000:.3f}", "-t", f"{duration_ms / 1000:.3f}"]

    if intervals_for_trim:
        n = len(intervals_for_trim)
        if n == 1:
            s_ms, e_ms = intervals_for_trim[0]
            atrim_graph = (
                f"[0:a]atrim=start={s_ms / 1000.0:.3f}:end={e_ms / 1000.0:.3f},"
                f"asetpts=PTS-STARTPTS,{af_chain}"
            )
        else:
            atrim_parts: list[str] = []
            concat_in: list[str] = []
            for idx, (s_ms, e_ms) in enumerate(intervals_for_trim):
                s_sec = s_ms / 1000.0
                e_sec = e_ms / 1000.0
                src_idx = span_input_indices[idx] if span_input_indices else 0
                fades = audio_cut_fade_filters(
                    e_ms - s_ms, fade_in=(idx > 0), fade_out=(idx < n - 1)
                )
                a_seg = ",".join(["asetpts=PTS-STARTPTS", *fades])
                atrim_parts.append(
                    f"[{src_idx}:a]atrim=start={s_sec:.3f}:end={e_sec:.3f},{a_seg}[a{idx}]"
                )
                concat_in.append(f"[a{idx}]")
            atrim_graph = (
                f"{';'.join(atrim_parts)};"
                f"{''.join(concat_in)}concat=n={n}:v=0:a=1[a_tightened];"
                f"[a_tightened]aresample={DELIVERY_AUDIO_RATE},{af_chain}"
            )
        audio_stream_args = ["-filter_complex", atrim_graph]
    else:
        audio_stream_args = ["-af", af_chain]

    source_args = clustered_input_args if has_assembly else [*input_cut_args, "-i", str(source)]
    cmd = [
        str(binary),
        "-hide_banner",
        "-loglevel",
        "info",
        "-nostats",
        *source_args,
        "-vn",
        "-sn",
        "-dn",
        *audio_stream_args,
        "-f",
        "null",
        "-",
    ]
    effective_dur_ms = (
        sum(sp.source_out_ms - sp.source_in_ms for sp in assembly_spans)
        if (has_assembly and assembly_spans is not None)
        else duration_ms
    )
    timeout_s = max(30.0, (effective_dur_ms / 1000.0) * 5.0)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            check=False,
            timeout=timeout_s,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RenderError(
            f"loudness measurement failed or timed out after {timeout_s:.1f}s for {source}: {exc}"
        ) from exc

    if proc.returncode != 0:
        raise RenderError(
            f"loudness measurement failed ({proc.returncode}): "
            f"{proc.stderr.decode('utf-8', 'replace')[-800:]}"
        )

    stderr_text = proc.stderr.decode("utf-8", "replace")
    return _parse_loudnorm_stats(stderr_text, default_norm_type="dynamic")


def audio_filter(
    measured: LoudnessStats | None = None,
    linear: bool = False,
    speech_chain: bool = False,
    *,
    boundary_fade_ms: tuple[int, int] | None = None,
    duration_ms: int | None = None,
) -> str:
    """EBU R128 normalisation to the delivery target, with optional speech conditioning.

    If `speech_chain=True`, prepends highpass, afftdn denoiser, de-esser, and presence EQ.
    If `measured` is provided and `linear=True`, applies two-pass linear normalisation
    with static gain scaling and True Peak ceiling, eliminating dynamic volume pumping.
    If `measured` is None, falls back to single-pass dynamic normalisation for working renders.
    When `boundary_fade_ms=(in_ms, out_ms)` and `duration_ms` are supplied, appends gentle
    quadratic-sine start/end micro-fades so social-feed loops never pop on DC offsets (D-368).
    """
    prefix = f"{SPEECH_CHAIN_FILTERS}," if speech_chain else ""
    if measured is not None and linear:
        chain = (
            f"{prefix}"
            f"loudnorm=I={DELIVERY_LUFS:g}:TP={DELIVERY_TRUE_PEAK_DB:g}:LRA=11:"
            f"measured_I={measured.input_i:.2f}:measured_TP={measured.input_tp:.2f}:"
            f"measured_LRA={measured.input_lra:.2f}:measured_thresh={measured.input_thresh:.2f}:"
            f"offset={measured.target_offset:.2f}:linear=true:print_format=json,"
            f"aresample={DELIVERY_AUDIO_RATE}"
        )
    else:
        chain = (
            f"{prefix}"
            f"loudnorm=I={DELIVERY_LUFS:g}:TP={DELIVERY_TRUE_PEAK_DB:g}:LRA=11,"
            f"aresample={DELIVERY_AUDIO_RATE}"
        )

    if boundary_fade_ms is not None and duration_ms is not None and duration_ms >= 500:
        fade_in_ms, fade_out_ms = boundary_fade_ms
        fade_terms: list[str] = []
        if fade_in_ms > 0:
            fade_terms.append(f"afade=t=in:st=0:d={fade_in_ms / 1000.0:.3f}:curve=qsin")
        if fade_out_ms > 0 and duration_ms > fade_out_ms + fade_in_ms:
            out_st = (duration_ms - fade_out_ms) / 1000.0
            fade_terms.append(
                f"afade=t=out:st={out_st:.3f}:d={fade_out_ms / 1000.0:.3f}:curve=qsin"
            )
        if fade_terms:
            chain = f"{chain},{','.join(fade_terms)}"
    return chain


def measure_final_audio(
    media_path: Path,
    ffmpeg: Path | None = None,
) -> AudioMeasurement:
    """Independently probe and measure the final audio stream of an encoded media file (T13).

    Measures codec, sample rate, channels, duration, integrated loudness (LUFS), true peak (dB),
    and silence intervals from the encoded container without trusting internal state.
    """
    from hawedit.captions import ffprobe_for, find_ffmpeg
    from hawedit.measure import probe_audio_dynamics, probe_container

    binary = ffmpeg or find_ffmpeg()
    if binary is None or not binary.is_file():
        raise RenderError("ffmpeg binary could not be found for final audio measurement")
    ffprobe = ffprobe_for(binary)

    video_meas, audio_info, _ = probe_container(media_path, ffprobe)
    return probe_audio_dynamics(media_path, binary, audio_info, video_meas.duration_ms)


def verify_final_audio_contract(
    media_path: Path,
    *,
    target_lufs: float = DELIVERY_LUFS,
    target_true_peak_db: float = -0.7,
    lufs_tolerance: float | None = None,
    ffmpeg: Path | None = None,
) -> AudioMeasurement:
    """Verify that the final encoded media artifact meets the delivery audio contract (T13).

    Checks Level C delivery audio constraints:
    - Codec is 'aac'.
    - Sample rate is 48,000 Hz (DELIVERY_AUDIO_RATE).
    - Channel count is 2 (stereo).
    - Integrated loudness matches target_lufs (-14.0 LUFS) within duration-gated tolerance:
      * +/-0.5 LUFS for >= 10s clips
      * +/-2.5 LUFS for 3-10s clips
      * +/-7.0 LUFS for < 3s clips (ITU-R BS.1770 gating limit)
    - True Peak does not exceed target_true_peak_db (-0.7 dB).

    Raises:
        RenderError: if any contract condition is violated.
    """
    measurement = measure_final_audio(media_path, ffmpeg=ffmpeg)

    if measurement.codec.lower() != "aac":
        raise RenderError(
            f"delivery audio contract violation: codec must be 'aac', got {measurement.codec!r}"
        )
    if measurement.sample_rate != DELIVERY_AUDIO_RATE:
        raise RenderError(
            f"delivery audio contract violation: sample rate must be {DELIVERY_AUDIO_RATE} Hz, "
            f"got {measurement.sample_rate} Hz"
        )
    if measurement.channels != 2:
        raise RenderError(
            f"delivery audio contract violation: channels must be 2 (stereo), "
            f"got {measurement.channels}"
        )

    if lufs_tolerance is not None:
        tol = lufs_tolerance
    elif measurement.duration_ms >= 10_000:
        tol = 0.5
    elif measurement.duration_ms >= 3_000:
        tol = 2.5
    else:
        tol = 7.0

    lufs_diff = abs(measurement.integrated_lufs - target_lufs)
    if lufs_diff > tol:
        raise RenderError(
            f"delivery audio contract violation: integrated loudness "
            f"{measurement.integrated_lufs:.2f} LUFS deviates from target {target_lufs:.2f} LUFS "
            f"by {lufs_diff:.2f} LU (max {tol:.2f} LU)"
        )

    if measurement.true_peak_db > target_true_peak_db:
        raise RenderError(
            f"delivery audio contract violation: true peak {measurement.true_peak_db:.2f} dB "
            f"exceeds ceiling {target_true_peak_db:.2f} dB"
        )

    return measurement


def _publish_render(staging: Path, output: Path) -> None:
    """Atomically publish one verified render without replacing a competing artifact."""
    try:
        # Same-directory hard-link publication is atomic and refuses EEXIST on both POSIX
        # and Windows. os.replace would be atomic but would silently overwrite the winner.
        os.link(staging, output)
    except FileExistsError as exc:
        raise RenderError(
            f"refusing to overwrite render artifact {output}; another job published it"
        ) from exc
    except OSError as exc:
        raise RenderError(f"could not atomically publish render artifact {output}: {exc}") from exc


class Reframe(Enum):
    """How the vertical crop was chosen. The name travels with the artifact.

    `FACE_TRACKED` is the current dynamic path. `SPEAKER_TRACKED` is what §3 Stage 6 ultimately
    specifies and still needs diarization (`BLOCKED.md` #4) plus face association. It exists so
    that the day it lands,
    every clip rendered before it is distinguishable from every clip rendered after, without
    anyone having to remember which was which.
    """

    STATIC_CENTRE = "static_centre"
    FACE_TRACKED = "face_tracked"
    SPEAKER_TRACKED = "speaker_tracked"
    BLURRED_FILL = "blurred_fill"
    TWO_PERSON_SPLIT = "two_person_split"


class Encoder(Enum):
    """§6: NVENC on hawapc01, x264 everywhere else. Never silently substituted."""

    X264 = "libx264"
    NVENC = "h264_nvenc"


def encoder_available(encoder: Encoder, ffmpeg: Path, *, gpu_index: int | None = None) -> bool:
    """Can this ffmpeg actually encode with `encoder`? Attempted, not looked up.

    `-encoders` is a list of what was *compiled in*, which is not the same question. The
    static build used here lists `h264_nvenc` and cannot encode a single frame with it,
    because NVENC is loaded at runtime and there is no NVIDIA driver — measured, not assumed.
    Trusting the listing would let `render_clip` accept an NVENC request on this machine and
    fail deep inside the real encode, or worse, produce a truncated file.

    This is §4.3.2's lesson applied to encoders: "a build accepting the option may still lack
    the backing library". The only answer worth having comes from trying it, so this encodes
    one frame to a real file and checks that bytes came out. Availability is probed on each
    request: executable bytes, driver readiness and available resources can change in-process.

    **The probe encodes at the size Stage 6 actually outputs, and that is not a detail.** It
    used to use 64x64, and on hawapc01 — the machine §6 says to use NVENC on — that reported
    `h264_nvenc` unavailable while NVENC worked perfectly: NVENC refuses a frame below roughly
    `NVENC_MIN_FRAME` with "Frame Dimension less than the minimum supported value", and the
    probe was under it. Measured on this box: 64x64 and 128x128 write **0 bytes**, 145x49 and
    1080x1920 both encode. So the one function written because a capability listing cannot be
    trusted was itself returning a confident wrong answer, and `render_clip` would have refused
    NVENC exactly where §6 requires it. The question is "can this encoder encode what Stage 6
    will hand it", so the probe asks that question at that size.
    """
    _validate_gpu_index(gpu_index)
    runner = subprocess.run
    bin_key = _file_stat_key(ffmpeg) or (str(ffmpeg), -1, -1)
    cache_key = (bin_key, encoder.value, gpu_index, id(runner))
    hit, cached_ok = _cache_get(_ENCODER_AVAILABLE_CACHE, cache_key, runner)
    if hit:
        return bool(cached_ok)
    with tempfile.TemporaryDirectory() as work:
        probe = Path(work) / "probe.mp4"
        gpu_args = (
            ["-gpu", str(gpu_index)] if (encoder is Encoder.NVENC and gpu_index is not None) else []
        )
        try:
            result = runner(
                [
                    str(ffmpeg),
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    f"color=c=black:s={ENCODER_PROBE_SIZE[0]}x{ENCODER_PROBE_SIZE[1]}:d=0.1",
                    "-frames:v",
                    "1",
                    "-c:v",
                    encoder.value,
                    *gpu_args,
                    "-pix_fmt",
                    "yuv420p",
                    "-y",
                    str(probe),
                ],
                capture_output=True,
                check=False,
                timeout=30.0,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        # ffmpeg can exit 0 having written nothing when the encoder fails to initialise, so
        # the exit code alone is not the answer either.
        ok = result.returncode == 0 and probe.exists() and probe.stat().st_size > 0
        if ok or encoder is not Encoder.NVENC:
            _cache_put(_ENCODER_AVAILABLE_CACHE, cache_key, ok, runner)
        return ok


def resolve_encoder(choice: str | Encoder, ffmpeg: Path | None = None) -> Encoder:
    """Resolve an explicit or automatic encoder choice without silent fallback (D-357).

    - ``"libx264"`` / ``Encoder.X264`` -> ``Encoder.X264``.
    - ``"h264_nvenc"`` / ``Encoder.NVENC`` -> probes ``encoder_available(Encoder.NVENC, binary)``;
      raises :class:`RenderError` if unavailable (strict fail-stop, zero silent fallback).
    - ``"auto"`` -> probes ``encoder_available(Encoder.NVENC, binary)`` once and returns
      ``Encoder.NVENC`` when available or ``Encoder.X264`` otherwise.
    - Any unknown string -> raises ``ValueError``.
    """
    if isinstance(choice, Encoder):
        normalized = choice.value
    elif isinstance(choice, str):
        normalized = choice.strip().lower()
    else:
        raise TypeError(f"encoder choice must be a string or Encoder, got {type(choice).__name__}")

    if normalized == Encoder.X264.value:
        return Encoder.X264

    if normalized in (Encoder.NVENC.value, "auto"):
        binary = ffmpeg or find_ffmpeg()
        if binary is None:
            raise RenderError(
                "no ffmpeg available — run hawedit-ffmpeg-setup or set HAWEDIT_FFMPEG"
            )
        if encoder_available(Encoder.NVENC, binary):
            return Encoder.NVENC
        if normalized == Encoder.NVENC.value:
            raise RenderError(
                f"{binary} has no {Encoder.NVENC.value} encoder — explicit NVENC request "
                "refuses silent fallback to libx264."
            )
        return Encoder.X264

    raise ValueError(
        f"unknown encoder choice {choice!r}; expected 'auto', 'h264_nvenc', or 'libx264'"
    )


def linked_libraries(ffmpeg: Path) -> str:
    """What this ffmpeg binary is dynamically linked against, via `ldd`.

    §4.3.2's warning is that a build accepting `shaping=complex` may lack the backing library,
    and `assert_rtl_stack` takes two evidence sources for exactly that reason: ffmpeg's own
    `--enable-libharfbuzz` governs *drawtext*, not whether the separately built, dynamically
    linked `libass.so` was itself compiled with HarfBuzz. The render path passed `""` for the
    second source, so the distro-build case the parameter exists for was dead code and Kurdish
    invariant #4 rested on a flag string. Found by the independent review of 2026-08-07.

    Returns the empty string rather than raising when `ldd` is absent or the binary is static —
    both are normal (the pinned build here *is* static), and a crash would take down every
    render. An empty result simply means this source contributes no evidence, which is what
    `assert_rtl_stack` already handles.
    """
    runner = subprocess.run
    bin_key = _file_stat_key(ffmpeg) or (str(ffmpeg), -1, -1)
    cache_key = (bin_key, id(runner))
    hit, cached_out = _cache_get(_LINKED_LIBS_CACHE, cache_key, runner)
    if hit:
        return str(cached_out)
    try:
        result = runner(
            ["ldd", str(ffmpeg)], capture_output=True, text=True, check=False, timeout=30
        )
    except (OSError, subprocess.SubprocessError):
        _cache_put(_LINKED_LIBS_CACHE, cache_key, "", runner)
        return ""
    _cache_put(_LINKED_LIBS_CACHE, cache_key, result.stdout, runner)
    return result.stdout


# Measured 2026-08-27 with the OpenCV frontal and profile cascades, 60 samples per source,
# 20 s apart, on two 1920x1080 Kurdish podcast sources:
#
#   ep10-0zC2bd03stw   1920x1080   246 detections   centre 33% down   face height 28.5%
#   ep29-VbX8UWwl1c4   2560x1440   163 detections   centre 31% down   face height 16.2%
#   01-MmQ9XPggSig     1920x1080   309 detections   centre 45% down   face height 11.6%
#
# The first two are the owner's own channel and both are well composed on the rule-of-thirds
# line; the third is a wide shot from a different channel. So the target is a floor that every
# well-shot source clears untouched, not an ideal every frame is dragged to — and it is set
# below **16.2%**, not below 28.5%.
#
# It was 0.22 for one commit, derived from ep10 alone, and ep29 disproved it. Measured: at 0.22
# ep29's 810x1440 crop tightens to 598x1062, so the upscale to 1080 wide goes from 1.33x to
# 1.81x — throwing away exactly the sharpness 1440p bought — and the crop cuts into the top of
# the subject's head. One source is not a distribution. D-258.
TARGET_FACE_HEIGHT_SHARE: Final = 0.15
# Where the face centre sits in the crop. Standard upper-third framing for a talking head, and
# close to the 33% the well-shot source measures on its own.
FACE_COMPOSITION_LINE: Final = 0.38
# The cap, and the honest part. Tightening is never free: a 1920x1080 source is already upscaled
# 1.78x to reach 1920 tall, so every bit of zoom comes straight out of sharpness. The 11.6% wide
# shot reaches 15% at 1.29x, taking its upscale to 2.30x — better framed and visibly softer, and
# a source shot that wide is better fixed at the camera than here. The cap bounds how far that
# trade can ever go.
MAX_VERTICAL_ZOOM: Final = 1.5

# How much tighter a punch-in sits than the base framing. Small on purpose: a punch-in is a change
# of emphasis, not a different shot, and past about a third it reads as a zoom effect rather than
# as an edit.
PUNCH_IN_ZOOM: Final = 1.25
# The floor on how often the framing may change. Measured against the delivered ep29 clip: 34.65 s
# in one unbroken framing. A social edit cuts far more often than that, but a change every second
# is a strobe, so each framing holds at least this long and every change lands on a sentence
# boundary — a cut mid-word reads as a glitch, not as a beat. D-259.
MIN_SHOT_MS: Final = 3_000
# The shortest gap between words that counts as a place to cut. A breath, not a sentence end.
#
# Measured on the delivered ep29 clip: 34.65 s carrying **two** sentences, so cutting only on
# sentence starts allowed exactly **one** framing change in the whole clip. The same clip has
# five pauses of 120 ms or more, which `MIN_SHOT_MS` then thins to three usable cuts. One change
# in 35 s is not an edit; three is a rhythm.
#
# A pause between words is also a *better* cut point than a sentence start, not merely a more
# frequent one: it is where the speaker themselves broke, which is where a human editor cuts.
# The rule that matters — never cut inside a word — is satisfied either way.
CUT_PAUSE_MS: Final = 120
# How far a punch-in must stay from a cut the *source* already made.
#
# Measured on the 56 s multi-angle clip: the source changes camera at 0.57 s, 17.09 s and
# 26.01 s, and a punch-in landed at **26.78 s** — 0.77 s after an angle change. The camera cuts,
# then the crop jumps scale before the eye has settled. Two changes that close read as a glitch
# rather than as rhythm, and the source cut *is already* the framing change, so the punch-in on
# top of it is redundant as well as jarring.
#
# Symmetric, because a punch-in shortly *before* an angle change is the same defect arriving in
# the other order.
SHOT_CUT_GUARD_MS: Final = 1_500


def cut_points_ms(words: Sequence[Word], clip_in_ms: int) -> tuple[int, ...]:
    """Clip-relative instants where a framing change may land, from the word alignment.

    Every gap of at least `CUT_PAUSE_MS` between consecutive words, timed at the *later* word's
    start so the new framing arrives with the new speech rather than during the silence.

    Empty when the speech has no pauses that long, which leaves `punch_in_schedule` with nothing
    to keep and the clip with the single framing it had before punch-ins existed.
    """
    points: list[int] = []
    for earlier, later in pairwise(words):
        if later.start_ms - earlier.end_ms >= CUT_PAUSE_MS:
            points.append(later.start_ms - clip_in_ms)
    return tuple(points)


def punch_in_schedule(
    boundaries_ms: Sequence[int],
    clip_duration_ms: int,
    *,
    min_shot_ms: int = MIN_SHOT_MS,
    zoom: float = PUNCH_IN_ZOOM,
    avoid_ms: Sequence[int] = (),
    guard_ms: int = SHOT_CUT_GUARD_MS,
) -> tuple[tuple[int, float], ...]:
    """Alternating wide/tight framings, one per kept boundary, clip-relative.

    `boundaries_ms` are instants measured from the clip's own zero where a framing may change —
    breaths between words, from `cut_points_ms`. Boundaries closer together than `min_shot_ms`
    are dropped rather than merged: holding a framing is the default and a change has to earn its
    place.

    `avoid_ms` are instants the *source* already cuts at. A punch-in within `guard_ms` of one is
    dropped: the angle change is the framing change, and a second one 0.77 s later — measured —
    reads as a glitch rather than as rhythm.

    Returns `()` when nothing survives, which is the honest answer for a clip too short or too
    sparse to cut, and which leaves `crop_filter` on exactly the path it took before punch-ins
    existed.

    Raises:
        ValueError: a non-positive duration, or a zoom that would widen instead of tighten.
    """
    if clip_duration_ms <= 0:
        raise ValueError(f"clip duration must be positive, got {clip_duration_ms}")
    if zoom < 1.0:
        raise ValueError(f"a punch-in tightens, so zoom must be at least 1.0, got {zoom}")

    kept: list[int] = []
    for at_ms in sorted(boundaries_ms):
        # A change at the first frame is the opening framing rather than a cut, and one at or
        # past the end would never be seen.
        if at_ms <= 0 or at_ms >= clip_duration_ms:
            continue
        if any(abs(at_ms - cut_ms) < guard_ms for cut_ms in avoid_ms):
            # The source already changes the picture here; adding to it is a double-cut.
            continue
        previous = kept[-1] if kept else 0
        if at_ms - previous < min_shot_ms:
            continue
        kept.append(at_ms)
    if not kept:
        return ()
    # The clip opens wide; every kept boundary flips it.
    return tuple((at_ms, zoom if index % 2 == 0 else 1.0) for index, at_ms in enumerate(kept))


DEFAULT_PUSH_ZOOM: Final = 1.08
DEFAULT_PUSH_STEP_MS: Final = 100


def shot_spans(
    boundaries_ms: Sequence[int],
    clip_duration_ms: int,
    *,
    source_cuts_ms: Sequence[int] = (),
    min_shot_ms: int = MIN_SHOT_MS,
    guard_ms: int = SHOT_CUT_GUARD_MS,
) -> tuple[tuple[int, int], ...]:
    """Partition clip duration into contiguous shot intervals [start_ms, end_ms] (Task T2.6).

    Uses pause boundaries and source cuts to determine motivated shot cuts.
    Boundaries closer together than min_shot_ms are dropped, and pause boundaries within
    guard_ms of a source cut are discarded.

    Returns:
        tuple of (start_ms, end_ms) contiguous intervals spanning 0 to clip_duration_ms.
    """
    if clip_duration_ms <= 0:
        raise ValueError(f"clip duration must be positive, got {clip_duration_ms}")

    # Collect source cuts strictly within the clip interior
    valid_source_cuts = [
        cut_ms for cut_ms in sorted(source_cuts_ms) if 0 < cut_ms < clip_duration_ms
    ]

    # Filter pause boundaries avoiding source cuts
    valid_boundaries = [
        b_ms
        for b_ms in sorted(boundaries_ms)
        if 0 < b_ms < clip_duration_ms
        and not any(abs(b_ms - cut_ms) < guard_ms for cut_ms in valid_source_cuts)
    ]

    # Combine all candidate cut points
    all_candidates = sorted(set(valid_source_cuts + valid_boundaries))

    kept_points: list[int] = [0]
    for pt in all_candidates:
        if pt - kept_points[-1] >= min_shot_ms and clip_duration_ms - pt >= 1_000:
            kept_points.append(pt)

    kept_points.append(clip_duration_ms)

    spans: list[tuple[int, int]] = []
    for start, end in pairwise(kept_points):
        if end > start:
            spans.append((start, end))

    return tuple(spans)


def eased_push_schedule(
    shot_spans: Sequence[tuple[int, int]],
    *,
    push_zoom: float = DEFAULT_PUSH_ZOOM,
    step_ms: int = DEFAULT_PUSH_STEP_MS,
    base_zoom: float = 1.0,
) -> tuple[tuple[int, float], ...]:
    """Generate discrete keyframes implementing continuous eased push-ins per shot (Task T2.6).

    Within each shot interval [start_ms, end_ms], smoothly interpolates the zoom factor
    from base_zoom to base_zoom * push_zoom using cubic smoothstep easing (S(p) = 3p^2 - 2p^3).
    At shot boundaries, the zoom factor resets to base_zoom, producing an instantaneous hard cut.

    Returns:
        tuple of (at_ms, factor) keyframes directly consumable by crop_filter.
    """
    if push_zoom < 1.0:
        raise ValueError(f"push_zoom must be at least 1.0, got {push_zoom}")
    if step_ms <= 0:
        raise ValueError(f"step_ms must be positive, got {step_ms}")

    keyframes: list[tuple[int, float]] = []

    for start_ms, end_ms in shot_spans:
        duration = end_ms - start_ms
        if duration <= 0:
            continue

        num_steps = max(1, duration // step_ms)
        for i in range(num_steps + 1):
            t_ms = min(end_ms, start_ms + i * step_ms)
            p = (t_ms - start_ms) / duration
            # Cubic smoothstep easing: 3*p^2 - 2*p^3
            ease = 3.0 * (p**2) - 2.0 * (p**3)
            factor = base_zoom * (1.0 + (push_zoom - 1.0) * ease)
            keyframes.append((t_ms, round(factor, 4)))

    # Deduplicate consecutive identical timestamps if any, keeping latest
    deduped: list[tuple[int, float]] = []
    for at_ms, factor in keyframes:
        if deduped and deduped[-1][0] == at_ms:
            deduped[-1] = (at_ms, factor)
        else:
            deduped.append((at_ms, factor))

    return tuple(deduped)


def content_aware_push_schedule(
    spans: Sequence[tuple[int, int]],
    *,
    excitement_by_span: Sequence[float] = (),
    payoff_at_ms: int | None = None,
    step_ms: int = 80,
    min_push_span_ms: int = 0,
) -> tuple[tuple[int, float], ...]:
    """Generate acoustic- and payoff-driven eased push-in keyframes per shot span (D-360 / D-364).

    Scales smoothstep push depth per span by acoustic excitement and narrative payoff:
    - High-excitement spans (`excitement >= 0.65`) or the span covering `payoff_at_ms`:
      stronger eased push-in up to `1.12x` (`1.12x` on payoff; `1.09x`..`1.12x` on excited).
    - Mid-energy spans (`0.35 <= excitement < 0.65`, or default when omitted): `1.06x`.
    - Low-energy spans (`excitement < 0.35`): steady `1.00x` hold (`< 0.15`) or subtle
      `1.03x` drift (`0.15 <= excitement < 0.35`).
    - When `min_push_span_ms > 0`, dynamic multi-cam shots shorter than `min_push_span_ms`
      hold rock-steady at `1.00x` (avoiding discrete integer `sendcmd` micro-stepping on shots
      that already have natural multi-camera pacing, D-364).

    All zoom factors are clamped within `[1.0, MAX_VERTICAL_ZOOM]`. Reuses
    `eased_push_schedule` for smoothstep interpolation and boundary resets.
    """
    if step_ms <= 0:
        raise ValueError(f"step_ms must be positive, got {step_ms}")
    if min_push_span_ms < 0:
        raise ValueError(f"min_push_span_ms cannot be negative, got {min_push_span_ms}")
    if not spans:
        return ()

    keyframes: list[tuple[int, float]] = []
    last_idx = len(spans) - 1
    for idx, (start_ms, end_ms) in enumerate(spans):
        if end_ms <= start_ms:
            continue
        raw_excitement = float(excitement_by_span[idx]) if idx < len(excitement_by_span) else 0.5
        if not math.isfinite(raw_excitement):
            raise ValueError(f"excitement score must be finite, got {raw_excitement!r}")
        excitement = max(0.0, min(1.0, raw_excitement))
        covers_payoff = payoff_at_ms is not None and (
            start_ms <= payoff_at_ms < end_ms or (idx == last_idx and payoff_at_ms == end_ms)
        )
        if min_push_span_ms > 0 and (end_ms - start_ms) < min_push_span_ms:
            target_zoom = 1.0
        elif covers_payoff:
            target_zoom = 1.12
        elif excitement >= 0.65:
            target_zoom = 1.09 + 0.03 * ((excitement - 0.65) / 0.35)
        elif excitement >= 0.35:
            target_zoom = 1.06
        elif excitement >= 0.15:
            target_zoom = 1.03
        else:
            target_zoom = 1.0

        target_zoom = max(1.0, min(MAX_VERTICAL_ZOOM, round(target_zoom, 4)))
        if target_zoom == 1.0:
            span_frames: Sequence[tuple[int, float]] = ((start_ms, 1.0), (end_ms, 1.0))
        else:
            span_frames = eased_push_schedule(
                ((start_ms, end_ms),),
                push_zoom=target_zoom,
                step_ms=step_ms,
            )
        for at_ms, factor in span_frames:
            clamped = round(max(1.0, min(MAX_VERTICAL_ZOOM, factor)), 4)
            if keyframes and keyframes[-1][0] == at_ms:
                keyframes[-1] = (at_ms, clamped)
            else:
                keyframes.append((at_ms, clamped))

    return tuple(keyframes)


def vertical_framing(
    source_height: int,
    crop_w: int,
    crop_h: int,
    face_center_y: int | None,
    face_height: int | None,
    *,
    target_face_height_share: float = TARGET_FACE_HEIGHT_SHARE,
    max_vertical_zoom: float = MAX_VERTICAL_ZOOM,
) -> tuple[int, int, int]:
    """The crop rectangle after composing for the face: `(crop_w, crop_h, y)`.

    Returns the input untouched, with `y` at the centre, whenever nothing was measured or the
    face already fills at least `target_face_height_share` of the crop. That is the common case
    on a well-shot source and it must cost nothing: for any 16:9 source `crop_h` is the full
    height, so the crop is the whole frame and there is no vertical decision to make.

    When the face is smaller than the target the crop tightens toward it — both dimensions, so
    the 9:16 aspect is preserved — and slides so the face centre lands on
    `FACE_COMPOSITION_LINE`. Tightening is bounded by `max_vertical_zoom` because every bit of it
    is upscale on a source that has none to spare.
    """
    if face_height is not None and face_height <= 0:
        raise ValueError(f"a measured face height must be positive, got {face_height}")

    zoom = 1.0
    if face_height is not None and crop_h > 0:
        share = face_height / crop_h
        if share < target_face_height_share:
            zoom = min(target_face_height_share / share, max_vertical_zoom)
    if zoom > 1.0:
        # Even dimensions: an odd crop is a yuv420p encode failure, not a framing choice.
        crop_w = max(2, int(crop_w / zoom) // 2 * 2)
        crop_h = max(2, int(crop_h / zoom) // 2 * 2)

    if face_center_y is None:
        return crop_w, crop_h, (source_height - crop_h) // 2
    # Clamp rather than raise, for the reason the horizontal path clamps: a detector reporting a
    # face near the frame edge is correct about the face and merely asking for a crop that does
    # not fit. Sliding it into frame keeps the subject.
    y = max(0, min(face_center_y - int(FACE_COMPOSITION_LINE * crop_h), source_height - crop_h))
    return crop_w, crop_h, y


def vertical_crop_size(
    source_width: int,
    source_height: int,
    target_width: int = VERTICAL_WIDTH,
    target_height: int = VERTICAL_HEIGHT,
) -> tuple[int, int]:
    """The source-pixel rectangle a vertical crop takes, before scaling.

    Extracted from `crop_filter` because the reframe stabilizer needs the same number: a
    dead zone is only meaningful as a fraction of what the viewer can actually see, and a
    second copy of this arithmetic would be a second answer to that question.

    Raises:
        ValueError: the source is not positive, or is smaller than the crop it would need.
    """
    if source_width <= 0 or source_height <= 0:
        raise ValueError(f"source dimensions must be positive, got {source_width}x{source_height}")

    aspect = target_width / target_height
    crop_w = min(source_width, int(source_height * aspect))
    crop_h = min(source_height, int(source_width / aspect))
    # Even dimensions: yuv420p chroma is subsampled by two, and an odd crop is an encoder error
    # rather than a rounding difference.
    crop_w -= crop_w % 2
    crop_h -= crop_h % 2
    if crop_w < 2 or crop_h < 2:
        raise ValueError(f"{source_width}x{source_height} cannot be cropped to {aspect:.3f}")
    return crop_w, crop_h


def _interpolated(points: Sequence[tuple[float, int]], fallback: int) -> str:
    """A piecewise-linear ffmpeg expression over `(seconds, value)` pairs.

    Extracted so the punch-in path can interpolate the *raw* face centres. The non-punch path
    interpolates positions that were already clamped against a fixed crop width — correct while
    the width never changes, and wrong the moment it does, because a position computed for the
    opening width drifts the subject sideways once the crop tightens.
    """
    if not points:
        return str(fallback)
    raw_ordered = sorted(points, key=lambda item: item[0])
    ordered: list[tuple[float, int]] = []
    for t, val in raw_ordered:
        if ordered and t <= ordered[-1][0]:
            t = round(ordered[-1][0] + 0.001, 3)
        ordered.append((t, val))

    # Collapse instantaneous shot-cut steps (<= 2 ms apart with a position change, emitted by
    # `reframe.stabilize` as `(cut_ms, old_x), (cut_ms + 1, new_x)`) into a hard switch placed
    # 2 ms before `cut_ms`. Without this, the first frame of a new camera shot (`t == cut_ms`)
    # falls inside `[cut_ms, cut_ms + 1 ms)` and evaluates `old_x`, flashing 1 frame of wrong crop.
    segments: list[tuple[float, int, float, int]] = []
    index = 0
    while index < len(ordered) - 1:
        start_s, here = ordered[index]
        end_s, there = ordered[index + 1]
        span = end_s - start_s
        if 0 < span <= 0.002 and here != there:
            prev_limit = segments[-1][0] + 0.001 if segments else 0.0
            step_s = max(prev_limit, start_s - 0.002)
            if segments:
                p_start, p_here, _p_end, p_there = segments[-1]
                segments[-1] = (p_start, p_here, step_s, p_there)
            else:
                segments.append((0.0, here, step_s, here))
            ordered[index + 1] = (step_s, there)
            index += 1
            continue
        segments.append((start_s, here, end_s, there))
        index += 1

    expression = str(ordered[-1][1])
    for start_s, here, end_s, there in reversed(segments):
        span = end_s - start_s
        segment = (
            str(here)
            if span <= 0 or here == there
            else f"({here}+({there - here})*(t-{start_s:.3f})/{span:.3f})"
        )
        expression = f"if(lt(t\\,{end_s:.3f})\\,{segment}\\,{expression})"
    if ordered[0][0] > 0 and (not segments or segments[0][0] > 0):
        expression = f"if(lt(t\\,{ordered[0][0]:.3f})\\,{ordered[0][1]}\\,{expression})"
    return expression


def crop_filter(
    source_width: int,
    source_height: int,
    focus_x: int | None = None,
    focus_points: Sequence[tuple[int, int]] = (),
    clip_in_ms: int = 0,
    target_width: int = VERTICAL_WIDTH,
    target_height: int = VERTICAL_HEIGHT,
    *,
    face_center_y: int | None = None,
    face_height: int | None = None,
    punch_ins: Sequence[tuple[int, float]] = (),
    per_shot_boxes: Sequence[tuple[int, int, int | None, int | None]] = (),
    lanczos: bool = False,
    unsharp: bool = False,
    cinema_grade: bool = False,
    target_face_height_share: float = TARGET_FACE_HEIGHT_SHARE,
    max_vertical_zoom: float = MAX_VERTICAL_ZOOM,
) -> str:
    """The ffmpeg filter chain that takes a landscape frame to a vertical one.

    Crops to the target aspect ratio at the source's own resolution first and scales after, so
    the crop is expressed in source pixels and no detail is thrown away before it is chosen.

    Args:
        focus_x: horizontal centre of the crop, in source pixels. `None` centres it. This is
            the seam the speaker-tracking path plugs into: §3 Stage 6 derives it from
            diarization plus face detection, and until that exists every caller passes `None`
            and gets a crop that is honestly labelled `Reframe.STATIC_CENTRE`.
        lanczos: use high-quality Lanczos scaling instead of default bicubic (Task T2.10).
        unsharp: apply light luma unsharp sharpening post-scaling (Task T2.10).
        target_face_height_share: target face proportion for vertical framing composition.
        max_vertical_zoom: maximum upscale zoom allowed when tightening crop.
        per_shot_boxes: (start_ms, end_ms, center_y, face_height) per camera shot interval (D-330).

    Raises:
        ValueError: the source is smaller than the crop it would need.
    """
    base_crop_w, base_crop_h = vertical_crop_size(
        source_width, source_height, target_width, target_height
    )
    # D-417: Already-vertical portrait sources (<= 1.12x target 9:16 aspect) pass through at full
    # frame without face-tightening upscale crop or blur bars.
    target_aspect = target_width / float(target_height)
    is_already_portrait = (
        source_height > source_width
        and (source_width / float(source_height)) <= target_aspect * 1.12
    )
    eff_max_vertical_zoom = 1.0 if is_already_portrait else max_vertical_zoom

    init_face_y = (
        per_shot_boxes[0][2]
        if (per_shot_boxes and per_shot_boxes[0][2] is not None)
        else face_center_y
    )
    init_face_h = (
        per_shot_boxes[0][3]
        if (per_shot_boxes and per_shot_boxes[0][3] is not None)
        else face_height
    )
    crop_w, crop_h, y = vertical_framing(
        source_height,
        base_crop_w,
        base_crop_h,
        init_face_y,
        init_face_h,
        target_face_height_share=target_face_height_share,
        max_vertical_zoom=eff_max_vertical_zoom,
    )

    scale_flags = ":flags=lanczos" if lanczos else ""
    unsharp_filter = ",unsharp=5:5:0.5:5:5:0.0" if (unsharp and not cinema_grade) else ""
    scale_part = f"scale={target_width}:{target_height}{scale_flags}{unsharp_filter}"

    if not punch_ins and len(per_shot_boxes) <= 1:
        if focus_points:
            ordered = sorted(focus_points)
            positions = [
                max(0, min(center - crop_w // 2, source_width - crop_w)) for _, center in ordered
            ]
            times = [(at_ms - clip_in_ms) / 1000 for at_ms, _ in ordered]
            x: int | str = _interpolated(
                list(zip(times, positions, strict=True)),
                (source_width - crop_w) // 2,
            )
        elif focus_x is None:
            x = (source_width - crop_w) // 2
        else:
            x = max(0, min(focus_x - crop_w // 2, source_width - crop_w))
        return f"crop={crop_w}:{crop_h}:{x}:{y},{scale_part}"

    centre_x: int | str = (
        _interpolated(
            [((at_ms - clip_in_ms) / 1000, centre) for at_ms, centre in focus_points],
            source_width // 2,
        )
        if focus_points
        else (source_width // 2 if focus_x is None else focus_x)
    )
    x_expr = f"min(max({centre_x}-out_w/2\\,0)\\,in_w-out_w)"

    shot_dims: list[tuple[int, int, int | None]] = []
    if per_shot_boxes:
        for _s_in, _s_out, s_y, s_h in per_shot_boxes:
            eff_y = s_y if s_y is not None else face_center_y
            eff_h = s_h if s_h is not None else face_height
            sw, sh, _ = vertical_framing(
                source_height,
                base_crop_w,
                base_crop_h,
                eff_y,
                eff_h,
                target_face_height_share=target_face_height_share,
                max_vertical_zoom=eff_max_vertical_zoom,
            )
            shot_dims.append((sw, sh, eff_y))
    else:
        shot_dims.append((crop_w, crop_h, face_center_y))

    centre_y = source_height // 2
    has_any_face = face_center_y is not None or any(b[2] is not None for b in per_shot_boxes)
    if not has_any_face:
        y_expr = f"min(max({centre_y}-out_h/2\\,0)\\,in_h-out_h)"
    elif all(d[2] is not None for d in shot_dims):
        face_ys = [d[2] for d in shot_dims if d[2] is not None]
        if len(face_ys) > 1 and len(set(face_ys)) > 1:
            expr = str(face_ys[-1])
            for idx in range(len(face_ys) - 2, -1, -1):
                # Snap 2 ms early matching _interpolated() (D-360) so x, y, w, and h
                # transition on the exact same video frame under fractional -ss timebase rounding.
                cut_t = max(0.0, (per_shot_boxes[idx + 1][0] - clip_in_ms - 2) / 1000.0)
                expr = f"if(lt(t\\,{cut_t:.3f})\\,{face_ys[idx]}\\,{expr})"
            y_center_expr = expr
        else:
            y_center_expr = str(face_ys[0])
        y_expr = f"min(max({y_center_expr}-{FACE_COMPOSITION_LINE}*out_h\\,0)\\,in_h-out_h)"
    else:
        shot_y_terms = [
            f"{d[2]}-{FACE_COMPOSITION_LINE}*out_h" if d[2] is not None else f"{centre_y}-out_h/2"
            for d in shot_dims
        ]
        raw_y_expr = shot_y_terms[-1]
        for idx in range(len(shot_y_terms) - 2, -1, -1):
            cut_t = max(0.0, (per_shot_boxes[idx + 1][0] - clip_in_ms - 2) / 1000.0)
            raw_y_expr = f"if(lt(t\\,{cut_t:.3f})\\,{shot_y_terms[idx]}\\,{raw_y_expr})"
        y_expr = f"min(max({raw_y_expr}\\,0)\\,in_h-out_h)"

    commands_dict: dict[int, tuple[int, int]] = {}

    for at_ms, factor in punch_ins:
        covering_idx = 0
        if per_shot_boxes:
            for s_idx, (s_in, s_out, _, _) in enumerate(per_shot_boxes):
                if s_in - clip_in_ms <= at_ms < s_out - clip_in_ms:
                    covering_idx = s_idx
                    break
                covering_idx = s_idx
        base_w, base_h, _ = shot_dims[covering_idx]
        pw = max(2, int(base_w / factor)) // 2 * 2
        ph = max(2, int(base_h / factor)) // 2 * 2
        commands_dict[at_ms] = (pw, ph)

    punch_factors: dict[int, float] = {at_ms: factor for at_ms, factor in punch_ins}
    if len(per_shot_boxes) > 1:
        for idx in range(1, len(per_shot_boxes)):
            raw_cut_ms = max(0, per_shot_boxes[idx][0] - clip_in_ms)
            # Snap 2 ms early matching _interpolated() and y_center_expr (D-360).
            cut_ms = max(0, raw_cut_ms - 2)
            cut_factor = 1.0
            if raw_cut_ms in punch_factors:
                cut_factor = punch_factors[raw_cut_ms]
                if cut_factor > 1.0:
                    commands_dict.pop(raw_cut_ms, None)
            elif cut_ms in punch_factors and (cut_ms + 1) not in punch_factors:
                cut_factor = punch_factors[cut_ms]
            for stale_ms in [k for k in commands_dict if cut_ms <= k < raw_cut_ms]:
                del commands_dict[stale_ms]
            base_w, base_h, _ = shot_dims[idx]
            if cut_factor > 1.0:
                cw = max(2, int(base_w / cut_factor)) // 2 * 2
                ch = max(2, int(base_h / cut_factor)) // 2 * 2
            else:
                cw, ch = base_w, base_h
            commands_dict[cut_ms] = (cw, ch)

    sorted_cmds = sorted(commands_dict.items(), key=lambda item: item[0])
    commands = ";".join(
        f"{at_ms / 1000:.3f} crop w {w};{at_ms / 1000:.3f} crop h {h}"
        for at_ms, (w, h) in sorted_cmds
        if at_ms > 0
    )

    sendcmd_part = f"sendcmd=c='{commands}'," if commands else ""
    return f"{sendcmd_part}crop={crop_w}:{crop_h}:{x_expr}:{y_expr},{scale_part}"


def blurred_fill_filter(
    source_width: int,
    source_height: int,
    target_width: int = VERTICAL_WIDTH,
    target_height: int = VERTICAL_HEIGHT,
    *,
    blur_radius: int = 20,
    brightness: float = -0.15,
    lanczos: bool = False,
    unsharp: bool = False,
) -> str:
    """The ffmpeg filter chain placing a wide 16:9 shot over a blurred, darkened 9:16 background.

    Used when a shot's face share is too small for a close crop and zooming in would violate the
    sharpness floor (Task T2.2). The wide source is scaled sharp to target_width and centered,
    while the background is scaled to cover the canvas, blurred with boxblur, and darkened with eq.

    Args:
        source_width: original source video width.
        source_height: original source video height.
        target_width: output vertical width (default 1080).
        target_height: output vertical height (default 1920).
        blur_radius: boxblur luma radius for background (default 20).
        brightness: eq brightness adjustment for background (default -0.15).
        lanczos: use high-quality Lanczos scaling for foreground.
        unsharp: apply light sharpening to the sharp foreground.

    Raises:
        ValueError: source dimensions are non-positive.
    """
    if source_width <= 0 or source_height <= 0:
        raise ValueError(f"source dimensions must be positive, got {source_width}x{source_height}")
    if target_width <= 0 or target_height <= 0:
        raise ValueError(f"target dimensions must be positive, got {target_width}x{target_height}")
    if blur_radius < 0:
        raise ValueError(f"blur_radius must be non-negative, got {blur_radius}")

    scale_flags = ":flags=lanczos" if lanczos else ""
    unsharp_filter = ",unsharp=5:5:0.5:5:5:0.0" if unsharp else ""
    # FFmpeg boxblur requires chroma radius <= yuv420p chroma half-extent (min(w, h) // 4).
    eff_blur = min(blur_radius, min(target_width, target_height) // 4)

    return (
        f"split=2[fg][bg];"
        f"[bg]scale={target_width}:{target_height}:force_original_aspect_ratio=increase,"
        f"crop={target_width}:{target_height},"
        f"boxblur={eff_blur}:2,eq=brightness={brightness}[bg_blur];"
        f"[fg]scale={target_width}:-2{scale_flags}{unsharp_filter}[fg_sharp];"
        f"[bg_blur][fg_sharp]overlay=(W-w)/2:(H-h)/2"
    )


def two_person_split_filter(
    source_width: int,
    source_height: int,
    top_crop: tuple[int, int, int, int],
    bottom_crop: tuple[int, int, int, int],
    target_width: int = VERTICAL_WIDTH,
    target_height: int = VERTICAL_HEIGHT,
    *,
    lanczos: bool = False,
    unsharp: bool = False,
) -> str:
    """The ffmpeg filter chain placing two tracked speaker crops in a stacked 9:16 vertical split.

    Used when diarization indicates rapid conversational exchanges (Task T2.12).
    Top crop (9:8) scales to target_width x (target_height // 2) [1080x960].
    Bottom crop (9:8) scales to target_width x (target_height // 2) [1080x960].
    Stacked vertically with vstack=inputs=2 to form a 1080x1920 vertical canvas.

    Args:
        source_width: original source video width.
        source_height: original source video height.
        top_crop: (x, y, w, h) crop rectangle for top speaker pane.
        bottom_crop: (x, y, w, h) crop rectangle for bottom speaker pane.
        target_width: output vertical width (default 1080).
        target_height: output vertical height (default 1920).
        lanczos: use high-quality Lanczos scaling.
        unsharp: apply light sharpening.

    Raises:
        ValueError: dimensions non-positive or crop boxes out of bounds.
    """
    if source_width <= 0 or source_height <= 0:
        raise ValueError(f"source dimensions must be positive, got {source_width}x{source_height}")
    if target_width <= 0 or target_height <= 0:
        raise ValueError(f"target dimensions must be positive, got {target_width}x{target_height}")
    if target_height % 2 != 0:
        raise ValueError(f"target_height must be even, got {target_height}")

    pane_h = target_height // 2

    def _validate_crop(crop: tuple[int, int, int, int], name: str) -> None:
        x, y, w, h = crop
        if w <= 0 or h <= 0:
            raise ValueError(f"{name} crop dimensions must be positive, got {w}x{h}")
        if x < 0 or y < 0:
            raise ValueError(f"{name} crop coordinates must be non-negative, got ({x}, {y})")
        if x + w > source_width or y + h > source_height:
            raise ValueError(
                f"{name} crop box ({x}, {y}, {w}, {h}) exceeds source dimensions "
                f"{source_width}x{source_height}"
            )

    _validate_crop(top_crop, "top")
    _validate_crop(bottom_crop, "bottom")

    scale_flags = ":flags=lanczos" if lanczos else ""
    unsharp_filter = ",unsharp=5:5:0.5:5:5:0.0" if unsharp else ""

    tx, ty, tw, th = top_crop
    bx, by, bw, bh = bottom_crop

    return (
        f"split=2[top_src][bot_src];"
        f"[top_src]crop={tw}:{th}:{tx}:{ty},scale={target_width}:{pane_h}{scale_flags}{unsharp_filter}[top_p];"
        f"[bot_src]crop={bw}:{bh}:{bx}:{by},scale={target_width}:{pane_h}{scale_flags}{unsharp_filter}[bot_p];"
        f"[top_p][bot_p]vstack=inputs=2"
    )


def decide_wide_shot_layout(
    face_height_share: float,
    face_sharpness: float,
    *,
    closeup_sharpness_median: float | None = None,
    target_face_height_share: float = TARGET_FACE_HEIGHT_SHARE,
    max_wide_zoom: float = 2.5,
    default_sharpness_floor: float = 50.0,
) -> tuple[str, float]:
    """Decide wide-shot presentation: standard crop, deep zoom, or blurred-fill (Task T2.2).

    When face_height_share is below target_face_height_share (0.18), either:
    1. Zoom past MAX_VERTICAL_ZOOM (up to max_wide_zoom) if face sharpness is at or above
       the sharpness floor (0.6 * closeup_sharpness_median).
    2. Switch to blurred-fill layout if the face lacks sharpness to withstand deep digital zoom.

    Returns:
        (layout_mode, zoom_factor) where layout_mode is "crop", "zoom", or "blurred_fill".
    """
    if face_height_share <= 0:
        raise ValueError(f"face_height_share must be positive, got {face_height_share}")

    if face_height_share >= target_face_height_share:
        return "crop", 1.0

    floor = (
        closeup_sharpness_median * 0.6
        if closeup_sharpness_median is not None
        else default_sharpness_floor
    )
    if face_sharpness >= floor:
        zoom = min(target_face_height_share / face_height_share, max_wide_zoom)
        return "zoom", round(zoom, 3)

    return "blurred_fill", 1.0


@dataclass(frozen=True, slots=True)
class RenderResult:
    """One rendered clip, and the choices that produced it."""

    clip_id: str
    path: str
    width: int
    height: int
    # Two durations, because they are two different facts. `requested` is the clip's own span
    # — what §5 says this clip is. `measured` is probed from the file that was written. They
    # agreed silently for as long as nobody looked; §8.3 asks for the invariant "on every
    # shipped clip", and a shipped clip is a file, not a plan.
    requested_duration_ms: int
    measured_duration_ms: int
    reframe: Reframe
    encoder: Encoder
    captions_burned_in: bool
    ffmpeg_version: str
    loudness_pass1: LoudnessStats | None = None
    loudness_pass2: LoudnessStats | None = None
    brand_kit: BrandKit | None = None

    @property
    def duration_ms(self) -> int:
        """The duration of the artifact. Kept as a name because the file is the answer."""
        return self.measured_duration_ms


_MIN_FRAME_RATE_FPS: Final[float] = 1.0
_MAX_FRAME_RATE_FPS: Final[float] = 240.0
_MAX_PROVENANCE_SIDECAR_BYTES: Final[int] = 64 * 1024
_MAX_FONT_NOTICE_BYTES: Final[int] = 256 * 1024
_SHA256_HEX_RE: Final = re.compile(r"^[0-9a-fA-F]{64}$")
_FONT_PROVENANCE_SUFFIXES: Final[frozenset[str]] = frozenset(
    {".ttf", ".otf", ".ttc", ".otc", ".woff", ".woff2", ".pfb", ".pfa", ".dfont"}
)
_FONT_NOTICE_SUFFIXES: Final[frozenset[str]] = frozenset({".txt", ".md"})
_DISGUISED_FONT_PREFIXES: Final[tuple[str, ...]] = ("%!PS", "%!Font", "STARTFONT ")


def _parse_frame_rate_ratio(raw: str) -> float | None:
    text = raw.strip()
    if not text or text.upper() == "N/A":
        return None
    parts = text.split("/")
    if len(parts) != 2:
        return None
    try:
        numerator = int(parts[0])
        denominator = int(parts[1])
    except ValueError:
        return None
    if numerator <= 0 or denominator <= 0:
        return None
    value = numerator / denominator
    return value if math.isfinite(value) else None


def frame_duration_ms(video: Path, ffmpeg: Path | None = None) -> int:
    """One frame of `video`, in milliseconds, from the file's own rate.

    Not a constant: the fixture here is 25 fps (40 ms), a 30 fps source is 33 ms. Assuming a
    rate would make the tolerance below either too tight for one source or too loose for
    another, and "too loose" is the direction that ships a truncated clip.
    """
    rate = frame_rate(video, ffmpeg)
    if isinstance(rate, bool) or not math.isfinite(rate) or rate <= 0.0:
        raise RenderError(f"could not read a frame rate from {video}: invalid rate {rate!r}")
    return max(1, round(1000 / rate))


def frame_rate(video: Path, ffmpeg: Path | None = None) -> float:
    """`video`'s frame rate, from `avg_frame_rate` (falling back to `r_frame_rate`).

    `30000/1001` is 29.97002997…, and rounding it to 30 here is the difference between an EDL
    that selects drop-frame numbering and one that drifts. `delivery.ms_to_timecode` can make
    that decision only if it is told the source's true rate. Probing `avg_frame_rate` first
    avoids VFR container timebases like `90000/1` that `r_frame_rate` reports.
    """
    try:
        avg_raw = _cached_probe_stream(video, "stream=avg_frame_rate", ffmpeg, video_only=True)
    except IngestError as exc:
        raise RenderError(str(exc)) from exc
    rate_val = _parse_frame_rate_ratio(avg_raw)
    raw_used = avg_raw
    if rate_val is None:
        try:
            r_raw = _cached_probe_stream(video, "stream=r_frame_rate", ffmpeg, video_only=True)
        except IngestError as exc:
            raise RenderError(str(exc)) from exc
        rate_val = _parse_frame_rate_ratio(r_raw)
        raw_used = r_raw
    if rate_val is None:
        # A video file whose frame rate cannot be read is not a file to guess about.
        raise RenderError(f"could not read a frame rate from {video}: {raw_used!r}")
    if not math.isfinite(rate_val) or not (_MIN_FRAME_RATE_FPS <= rate_val <= _MAX_FRAME_RATE_FPS):
        raise RenderError(
            f"could not read a frame rate from {video}: out-of-range rate {rate_val!r} fps "
            f"(expected {_MIN_FRAME_RATE_FPS:g}..{_MAX_FRAME_RATE_FPS:g})"
        )
    return rate_val


def _probe_video_stream_duration_ms(video: Path, ffmpeg: Path | None = None) -> int | None:
    """Return the first video stream's duration in ms via ffprobe, or None if N/A."""
    try:
        raw = _cached_probe_stream(video, "stream=duration", ffmpeg, video_only=True)
    except IngestError as exc:
        raise RenderError(str(exc)) from exc
    text = raw.strip()
    if text.lower() == "n/a":
        return None
    try:
        seconds = float(text)
    except ValueError as exc:
        raise RenderError(
            f"ffprobe returned invalid video stream duration for {video}: {raw!r}"
        ) from exc
    if not math.isfinite(seconds) or seconds <= 0.0:
        raise RenderError(f"ffprobe returned invalid video stream duration for {video}: {raw!r}")
    return round(seconds * 1000)


def assert_encoded_span(
    measured_ms: int,
    requested_ms: int,
    frame_ms: int,
    *,
    video_measured_ms: int | None = None,
    video_requested_ms: int | None = None,
    video: Path | None = None,
    ffmpeg: Path | None = None,
) -> None:
    """Refuse an encode whose duration differs from the requested clip by over one frame.

    §8.3: "Boundary invariant: assert `final_in <= anchor_in` and `final_out >= anchor_out` on
    every shipped clip." A file short of `requested_ms` ends before the clip's own `final_out`,
    which is mid-sentence — exactly what Kurdish invariant #2 forbids — while every check on
    the numbers passed, because the numbers were never compared to the artifact.

    One frame of slack in each direction, measured rather than assumed: correct cuts of the
    real fixture came back exact except one, which was over by 40 ms — precisely one frame at
    25 fps. A longer file is also a defect: it can expose trailing source footage that has no
    corresponding transcript, captions, editorial review, or consent. One frame of container
    rounding in either direction is not.
    """
    if measured_ms < requested_ms - frame_ms:
        raise RenderError(
            f"the encoded file is {measured_ms} ms, shorter than the {requested_ms} ms clip it "
            f"claims to be (tolerance one frame, {frame_ms} ms). The clip ends before its own "
            f"final_out, which is mid-sentence — §8.3 asserts Kurdish invariant #2 on every "
            f"shipped clip, and the shipped clip is this file."
        )
    if measured_ms > requested_ms + frame_ms:
        raise RenderError(
            f"the encoded file is {measured_ms} ms, longer than the {requested_ms} ms clip it "
            f"claims to be (tolerance one frame, {frame_ms} ms). Trailing source footage "
            f"outside the reviewed clip must never be published."
        )
    v_ms = (
        video_measured_ms
        if video_measured_ms is not None
        else (_probe_video_stream_duration_ms(video, ffmpeg) if video is not None else None)
    )
    if v_ms is not None:
        target_v_ms = requested_ms if video_requested_ms is None else video_requested_ms
        if v_ms < target_v_ms - frame_ms:
            raise RenderError(
                f"the encoded video stream is {v_ms} ms, shorter than the {target_v_ms} ms clip "
                f"it claims to be (tolerance one frame, {frame_ms} ms; container {measured_ms} ms)."
            )
        if v_ms > target_v_ms + frame_ms:
            raise RenderError(
                f"the encoded video stream is {v_ms} ms, longer than the {target_v_ms} ms clip "
                f"it claims to be (tolerance one frame, {frame_ms} ms; container {measured_ms} ms)."
            )


class ProvenanceViolation(RenderError):
    """Raised when an asset lacks a valid cryptographic provenance sidecar."""


def assert_asset_provenance(asset_path: Path) -> None:
    """Verify that an external asset has a matching .provenance.json sidecar."""
    try:
        before_asset = os.lstat(asset_path)
    except OSError as exc:
        raise ProvenanceViolation(f"cannot inspect asset {asset_path.name}: {exc}") from exc
    if stat.S_ISLNK(before_asset.st_mode) or is_reparse_point(before_asset):
        raise ProvenanceViolation(
            f"asset {asset_path.name} must not be a symlink or reparse point: {asset_path}"
        )
    if not stat.S_ISREG(before_asset.st_mode) or before_asset.st_nlink != 1:
        raise ProvenanceViolation(
            f"asset {asset_path.name} must be a regular, non-hardlinked file: {asset_path}"
        )

    provenance_path = asset_path.with_name(f"{asset_path.name}.provenance.json")
    if not os.path.lexists(provenance_path):
        raise ProvenanceViolation(
            f"asset {asset_path.name} lacks provenance sidecar: expected {provenance_path.name}"
        )
    raw_sidecar = read_bound_file(
        provenance_path,
        f"provenance sidecar for {asset_path.name}",
        max_bytes=_MAX_PROVENANCE_SIDECAR_BYTES,
        error_cls=ProvenanceViolation,
    )
    try:
        data = json.loads(
            raw_sidecar.decode("utf-8"),
            object_pairs_hook=lambda pairs: reject_duplicate_json_keys(
                pairs,
                error_cls=ProvenanceViolation,
                label=f"duplicate key in provenance sidecar for {asset_path.name}",
            ),
        )
    except ProvenanceViolation:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProvenanceViolation(
            f"invalid provenance sidecar for {asset_path.name}: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise ProvenanceViolation(f"provenance sidecar for {asset_path.name} must be a JSON object")
    expected_sha256 = data.get("sha256")
    if not isinstance(expected_sha256, str) or _SHA256_HEX_RE.fullmatch(expected_sha256) is None:
        raise ProvenanceViolation(
            f"provenance sidecar for {asset_path.name} is missing a valid 64-hex 'sha256' field"
        )
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        descriptor = os.open(asset_path, flags)
    except OSError as exc:
        raise ProvenanceViolation(f"cannot open asset {asset_path.name}: {exc}") from exc
    try:
        try:
            before_fd = os.fstat(descriptor)
        except OSError as exc:
            raise ProvenanceViolation(
                f"cannot inspect open asset {asset_path.name}: {exc}"
            ) from exc
        if (
            not stat.S_ISREG(before_fd.st_mode)
            or before_fd.st_nlink != 1
            or file_identity(before_fd) != file_identity(before_asset)
        ):
            raise ProvenanceViolation(
                f"asset {asset_path.name} changed or is not a regular file while opening"
            )
        digest = hashlib.sha256()
        try:
            while chunk := os.read(descriptor, 1024 * 1024):
                digest.update(chunk)
            after_fd = os.fstat(descriptor)
        except OSError as exc:
            raise ProvenanceViolation(f"cannot read asset {asset_path.name}: {exc}") from exc
        if (
            file_identity(after_fd) != file_identity(before_fd)
            or after_fd.st_ctime_ns != before_fd.st_ctime_ns
        ):
            raise ProvenanceViolation(f"asset {asset_path.name} changed while being verified")
        actual_sha256 = digest.hexdigest()
    finally:
        os.close(descriptor)

    try:
        after_asset = os.lstat(asset_path)
    except OSError as exc:
        raise ProvenanceViolation(f"cannot re-inspect asset {asset_path.name}: {exc}") from exc
    if (
        file_identity(after_asset) != file_identity(before_asset)
        or after_asset.st_ctime_ns != before_asset.st_ctime_ns
    ):
        raise ProvenanceViolation(f"asset {asset_path.name} path changed while being verified")
    if actual_sha256.lower() != expected_sha256.lower():
        raise ProvenanceViolation(
            f"provenance sha256 mismatch for {asset_path.name}: "
            f"expected {expected_sha256}, got {actual_sha256}"
        )


def _assert_fonts_dir_provenance(fonts_dir: Path) -> None:
    """Verify every entry under ``fonts_dir`` is a provenanced font, sidecar, or UTF-8 notice."""
    try:
        root_stat = os.lstat(fonts_dir)
    except OSError as exc:
        raise ProvenanceViolation(f"cannot inspect fonts directory {fonts_dir}: {exc}") from exc
    if stat.S_ISLNK(root_stat.st_mode) or is_reparse_point(root_stat):
        raise ProvenanceViolation(
            f"fonts directory must not be a symlink or reparse point: {fonts_dir}"
        )
    if not stat.S_ISDIR(root_stat.st_mode):
        raise ProvenanceViolation(f"fonts directory is not a directory: {fonts_dir}")

    verified_sidecars: set[Path] = set()
    seen_sidecars: list[Path] = []
    for entry in sorted(fonts_dir.rglob("*")):
        try:
            entry_stat = os.lstat(entry)
        except OSError as exc:
            raise ProvenanceViolation(
                f"cannot inspect entry in fonts directory {entry}: {exc}"
            ) from exc
        if stat.S_ISLNK(entry_stat.st_mode) or is_reparse_point(entry_stat):
            raise ProvenanceViolation(
                f"symlink or reparse point refused inside fonts directory: {entry}"
            )
        if stat.S_ISDIR(entry_stat.st_mode):
            continue
        if not stat.S_ISREG(entry_stat.st_mode) or entry_stat.st_nlink != 1:
            raise ProvenanceViolation(
                f"non-regular or hardlinked file refused inside fonts directory: {entry}"
            )
        suffix_lower = entry.suffix.lower()
        if suffix_lower in _FONT_PROVENANCE_SUFFIXES:
            assert_asset_provenance(entry)
            verified_sidecars.add(entry.with_name(f"{entry.name}.provenance.json"))
        elif entry.name.endswith(".provenance.json"):
            seen_sidecars.append(entry)
        elif suffix_lower in _FONT_NOTICE_SUFFIXES:
            raw_notice = read_bound_file(
                entry,
                f"font notice file {entry.name}",
                max_bytes=_MAX_FONT_NOTICE_BYTES,
                error_cls=ProvenanceViolation,
            )
            if b"\x00" in raw_notice:
                raise ProvenanceViolation(
                    f"binary data refused in font notice file inside fonts directory: {entry}"
                )
            try:
                notice_text = raw_notice.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ProvenanceViolation(
                    f"non-UTF-8 font notice file refused inside fonts directory: {entry}"
                ) from exc
            if notice_text.lstrip("\ufeff").lstrip().startswith(_DISGUISED_FONT_PREFIXES):
                raise ProvenanceViolation(
                    f"disguised font payload refused in notice file inside fonts directory: {entry}"
                )
        else:
            raise ProvenanceViolation(f"unverified file refused inside fonts directory: {entry}")

    for sidecar in seen_sidecars:
        if sidecar not in verified_sidecars:
            raise ProvenanceViolation(
                f"orphan provenance sidecar refused inside fonts directory: {sidecar}"
            )


@dataclass(frozen=True, slots=True)
class BRollItem:
    """A contextual B-roll cutaway item (image or video) overlaid on the reel (D-273, D-394).

    Parameters:
        path: Path to the media asset (image or video).
        start_ms: Offset in milliseconds from the start of the rendered clip.
        duration_ms: Duration in milliseconds for the cutaway overlay (default 2500 ms).
        position: 'center', 'upper', 'top', 'top_pip', or 'fullscreen' (default 'upper').
        width: Rendered width in pixels on the 1080x1920 canvas (default 920).
        ken_burns: Enable subtle 1.00->1.07 Ken Burns zoom on still images (default False).
    """

    path: Path
    start_ms: int
    duration_ms: int = 2500
    position: str = "upper"
    width: int = 920
    ken_burns: bool = False
    hard_cut_in: bool = False
    hard_cut_out: bool = False
    ken_burns_style: str = "zoom_in"
    lut_path: Path | None = None

    def __post_init__(self) -> None:
        if not self.path.is_file():
            raise FileNotFoundError(f"b-roll media file not found: {self.path}")
        if self.lut_path is not None:
            if not self.lut_path.is_file():
                raise FileNotFoundError(f"b-roll LUT file not found: {self.lut_path}")
            if self.lut_path.suffix.lower() != ".cube":
                raise ValueError(f"b-roll LUT must be a .cube file, got {self.lut_path.name!r}")
        if self.start_ms < 0:
            raise ValueError(f"start_ms must be non-negative, got {self.start_ms}")
        if self.duration_ms <= 0:
            raise ValueError(f"duration_ms must be positive, got {self.duration_ms}")
        if self.width <= 0 or self.width > VERTICAL_WIDTH:
            raise ValueError(f"width must be in (0, {VERTICAL_WIDTH}], got {self.width}")
        if self.position not in ("upper", "center", "top", "top_pip", "fullscreen"):
            raise ValueError(
                "position must be 'upper', 'center', 'top', 'top_pip', or 'fullscreen', "
                f"got {self.position!r}"
            )
        if self.ken_burns_style not in ("zoom_in", "zoom_out", "pan_lr", "pan_rl"):
            raise ValueError(
                "ken_burns_style must be 'zoom_in', 'zoom_out', 'pan_lr', or 'pan_rl', "
                f"got {self.ken_burns_style!r}"
            )


_BROLL_VIDEO_SUFFIXES: Final[frozenset[str]] = frozenset({".mp4", ".mov", ".mkv", ".webm"})


def _top_pip_geometry(
    item: BRollItem,
    target_width: int = VERTICAL_WIDTH,
    target_height: int = VERTICAL_HEIGHT,
) -> tuple[int, int, int, int]:
    """Return ``(pip_w, pip_h, pip_r, pip_y)`` for a ``top_pip`` B-roll overlay."""
    scale_x = float(target_width) / float(VERTICAL_WIDTH)
    scale_y = float(target_height) / float(VERTICAL_HEIGHT)
    # Reserve 8 px so the +6 px gold border pad never overflows small preview canvases.
    cap_w = max(2, ((target_width - 8) // 2) * 2)
    cap_h = max(2, ((target_height - 8) // 2) * 2)
    scaled_item_w = int(round(item.width * scale_x))
    max_pip_w = min(cap_w, max(160, int(round(920 * scale_x))))
    min_pip_w = min(max_pip_w, max(120, int(round(320 * scale_x))))
    pip_w = max(min_pip_w, min(max_pip_w, scaled_item_w - (scaled_item_w % 2)))
    pip_w = max(2, min(cap_w, pip_w - (pip_w % 2)))
    max_pip_h = min(cap_h, max(120, int(round(520 * scale_y))))
    min_pip_h = min(max_pip_h, max(90, int(round(240 * scale_y))))
    pip_h = max(min_pip_h, min(max_pip_h, int(round(pip_w * 9.0 / 16.0)) // 2 * 2))
    pip_h = max(2, min(cap_h, pip_h - (pip_h % 2)))
    pip_r = min(min(pip_w, pip_h) // 2, max(10, int(round(28 * scale_x))))
    pip_y = min(max(0, target_height - pip_h - 6), max(48, int(round(150 * scale_y))))
    return pip_w, pip_h, pip_r, pip_y


def build_broll_overlay_clause(
    input_idx: int,
    item: BRollItem,
    slot_idx: int,
    v_current: str,
    *,
    fps: float = 25.0,
    target_width: int = VERTICAL_WIDTH,
    target_height: int = VERTICAL_HEIGHT,
    alpha_mask_input_idx: int | None = None,
    lut_path: Path | None = None,
    lut_interp: str = "tetrahedral",
) -> tuple[str, str]:
    """Build FFmpeg filtergraph clause for image/video B-roll (upper, top_pip, fullscreen)."""
    b_dur_s = item.duration_ms / 1000.0
    b_st_s = item.start_ms / 1000.0
    b_end_s = b_st_s + b_dur_s
    fade_d = min(0.22, b_dur_s / 3.0)
    fade_in_d = 0.0 if item.hard_cut_in else fade_d
    fade_out_d = 0.0 if item.hard_cut_out else fade_d
    fade_chain = "".join(
        part
        for part in (
            f",fade=t=in:st={b_st_s:.3f}:d={fade_in_d:.3f}:alpha=1" if fade_in_d > 0.0 else "",
            (
                f",fade=t=out:st={b_end_s - fade_out_d:.3f}:d={fade_out_d:.3f}:alpha=1"
                if fade_out_d > 0.0
                else ""
            ),
        )
    )
    en_end_s = max(b_st_s + 0.001, b_end_s - 0.001) if item.hard_cut_out else b_end_s
    b_out_tag = f"broll_out_{slot_idx}"
    v_next = f"[v_brolled_{slot_idx}]"
    is_video = item.path.suffix.lower() in _BROLL_VIDEO_SUFFIXES
    total_frames = max(2, int(round(b_dur_s * fps)))
    scale_x = float(target_width) / float(VERTICAL_WIDTH)
    scale_y = float(target_height) / float(VERTICAL_HEIGHT)

    eff_lut = lut_path if lut_path is not None else item.lut_path
    lut_chain = ""
    if eff_lut is not None:
        from hawedit.v8.color_harmony import build_ffmpeg_lut3d_filter

        lut_chain = f",format=rgb24,{build_ffmpeg_lut3d_filter(eff_lut, interp=lut_interp)}"

    if item.position == "fullscreen":
        if is_video:
            prep_core = (
                f"trim=duration={b_dur_s:.3f},setpts=PTS-STARTPTS,"
                f"scale={target_width}:{target_height}:force_original_aspect_ratio=increase,"
                f"crop={target_width}:{target_height},fps={fps:g}{lut_chain},format=rgba"
            )
        elif item.ken_burns:
            kb_w, kb_h = target_width * 2, target_height * 2
            if item.ken_burns_style == "zoom_out":
                zp_expr = (
                    f"zoompan=z='1.10-0.10*on/{total_frames}':"
                    "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                )
            elif item.ken_burns_style == "pan_lr":
                zp_expr = (
                    f"zoompan=z='1.08':x='(iw-iw/zoom)*on/{total_frames}':y='ih/2-(ih/zoom/2)'"
                )
            elif item.ken_burns_style == "pan_rl":
                zp_expr = (
                    f"zoompan=z='1.08':x='(iw-iw/zoom)*(1-on/{total_frames})':y='ih/2-(ih/zoom/2)'"
                )
            else:
                zp_expr = (
                    f"zoompan=z='1.0+0.10*on/{total_frames}':"
                    "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                )
            prep_core = (
                f"scale={kb_w}:{kb_h}:force_original_aspect_ratio=increase,"
                f"crop={kb_w}:{kb_h},"
                f"{zp_expr}:d={total_frames}:s={target_width}x{target_height}:"
                f"fps={fps:g}{lut_chain},format=rgba"
            )
        else:
            prep_core = (
                f"scale={target_width}:{target_height}:force_original_aspect_ratio=increase,"
                f"crop={target_width}:{target_height}{lut_chain},format=rgba,"
                "loop=loop=-1:size=2"
            )
        scrim_y = int(round(1240 * scale_y))
        scrim_h = int(round(380 * scale_y))
        broll_prep = (
            f"[{input_idx}:v]{prep_core},"
            f"drawbox=x=0:y={scrim_y}:w={target_width}:h={scrim_h}:color=black@0.38:t=fill,"
            f"setpts=PTS-STARTPTS+{b_st_s:.3f}/TB{fade_chain}[{b_out_tag}];"
        )
        broll_overlay = (
            f"{v_current}[{b_out_tag}]overlay=x=0:y=0:"
            f"enable='between(t,{b_st_s:.3f},{en_end_s:.3f})':eof_action=pass{v_next};"
        )
        return f"{broll_prep}{broll_overlay}", v_next

    if item.position == "top_pip":
        pip_w, pip_h, pip_r, pip_y = _top_pip_geometry(item, target_width, target_height)
        if alpha_mask_input_idx is not None:
            # Fast cached SDF PNG mask via alphamerge (zero per-pixel CPU geq evaluation).
            pip_rgb_tag = f"broll_rgb_{slot_idx}"
            pip_mask_tag = f"broll_mask_{slot_idx}"
            gold_pad = f"{lut_chain},pad=iw+6:ih+6:3:3:color=0xFFD700@0.92,format=rgba"
            if is_video:
                rgb_core = (
                    f"trim=duration={b_dur_s:.3f},setpts=PTS-STARTPTS,"
                    f"scale={pip_w}:{pip_h}:force_original_aspect_ratio=increase,"
                    f"crop={pip_w}:{pip_h},fps={fps:g}{gold_pad}"
                )
                broll_prep = (
                    f"[{input_idx}:v]{rgb_core}[{pip_rgb_tag}];"
                    f"[{alpha_mask_input_idx}:v]format=gray,loop=loop=-1:size=2,fps={fps:g}"
                    f"[{pip_mask_tag}];"
                    f"[{pip_rgb_tag}][{pip_mask_tag}]alphamerge=shortest=1,"
                    f"setpts=PTS-STARTPTS+{b_st_s:.3f}/TB{fade_chain}[{b_out_tag}];"
                )
            elif item.ken_burns:
                if item.ken_burns_style == "zoom_out":
                    pip_zp = (
                        f"zoompan=z='1.09-0.09*on/{total_frames}':"
                        "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                    )
                elif item.ken_burns_style == "pan_lr":
                    pip_zp = (
                        f"zoompan=z='1.07':x='(iw-iw/zoom)*on/{total_frames}':y='ih/2-(ih/zoom/2)'"
                    )
                elif item.ken_burns_style == "pan_rl":
                    pip_zp = (
                        f"zoompan=z='1.07':x='(iw-iw/zoom)*(1-on/{total_frames})':"
                        "y='ih/2-(ih/zoom/2)'"
                    )
                else:
                    pip_zp = (
                        f"zoompan=z='1.0+0.09*on/{total_frames}':"
                        "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                    )
                rgb_core = (
                    f"scale={pip_w * 2}:{pip_h * 2}:force_original_aspect_ratio=increase,"
                    f"crop={pip_w * 2}:{pip_h * 2},"
                    f"{pip_zp}:d={total_frames}:s={pip_w}x{pip_h}:fps={fps:g}{gold_pad}"
                )
                broll_prep = (
                    f"[{input_idx}:v]{rgb_core}[{pip_rgb_tag}];"
                    f"[{alpha_mask_input_idx}:v]format=gray,loop=loop=-1:size=2,fps={fps:g}"
                    f"[{pip_mask_tag}];"
                    f"[{pip_rgb_tag}][{pip_mask_tag}]alphamerge=shortest=1,"
                    f"setpts=PTS-STARTPTS+{b_st_s:.3f}/TB{fade_chain}[{b_out_tag}];"
                )
            else:
                rgb_core = (
                    f"scale={pip_w}:{pip_h}:force_original_aspect_ratio=increase,"
                    f"crop={pip_w}:{pip_h}{gold_pad}"
                )
                broll_prep = (
                    f"[{input_idx}:v]{rgb_core}[{pip_rgb_tag}];"
                    f"[{alpha_mask_input_idx}:v]format=gray[{pip_mask_tag}];"
                    f"[{pip_rgb_tag}][{pip_mask_tag}]alphamerge,loop=loop=-1:size=2,"
                    f"setpts=PTS-STARTPTS+{b_st_s:.3f}/TB{fade_chain}[{b_out_tag}];"
                )
            broll_overlay = (
                f"{v_current}[{b_out_tag}]overlay=x=(W-w)/2:y={pip_y}:"
                f"enable='between(t,{b_st_s:.3f},{en_end_s:.3f})':eof_action=pass{v_next};"
            )
            return f"{broll_prep}{broll_overlay}", v_next

        # Pure-string fallback when caller invokes build_broll_overlay_clause without an extra
        # alpha-mask input stream; render_clip always supplies alpha_mask_input_idx (alphamerge).
        rounded_alpha = (
            f"{lut_chain},pad=iw+6:ih+6:3:3:color=0xFFD700@0.92,format=rgba,"
            f"geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':"
            f"a='if(gt(abs(W/2-X),W/2-{pip_r})*gt(abs(H/2-Y),H/2-{pip_r}),"
            f"clip(({pip_r}-hypot({pip_r}-(W/2-abs(W/2-X)),{pip_r}-(H/2-abs(H/2-Y))))*170,0,255),"
            f"255)'"
        )
        if is_video:
            prep_core = (
                f"trim=duration={b_dur_s:.3f},setpts=PTS-STARTPTS,"
                f"scale={pip_w}:{pip_h}:force_original_aspect_ratio=increase,"
                f"crop={pip_w}:{pip_h},fps={fps:g}{rounded_alpha}"
            )
        elif item.ken_burns:
            if item.ken_burns_style == "zoom_out":
                pip_zp = (
                    f"zoompan=z='1.09-0.09*on/{total_frames}':"
                    "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                )
            elif item.ken_burns_style == "pan_lr":
                pip_zp = f"zoompan=z='1.07':x='(iw-iw/zoom)*on/{total_frames}':y='ih/2-(ih/zoom/2)'"
            elif item.ken_burns_style == "pan_rl":
                pip_zp = (
                    f"zoompan=z='1.07':x='(iw-iw/zoom)*(1-on/{total_frames})':y='ih/2-(ih/zoom/2)'"
                )
            else:
                pip_zp = (
                    f"zoompan=z='1.0+0.09*on/{total_frames}':"
                    "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                )
            prep_core = (
                f"scale={pip_w * 2}:{pip_h * 2}:force_original_aspect_ratio=increase,"
                f"crop={pip_w * 2}:{pip_h * 2},"
                f"{pip_zp}:d={total_frames}:s={pip_w}x{pip_h}:fps={fps:g}"
                f"{rounded_alpha}"
            )
        else:
            # Compute software rounded-corner geq alpha ONCE on the single still before looping.
            prep_core = (
                f"scale={pip_w}:{pip_h}:force_original_aspect_ratio=increase,"
                f"crop={pip_w}:{pip_h}{rounded_alpha},"
                "loop=loop=-1:size=2"
            )
        broll_prep = (
            f"[{input_idx}:v]{prep_core},setpts=PTS-STARTPTS+{b_st_s:.3f}/TB{fade_chain}"
            f"[{b_out_tag}];"
        )
        broll_overlay = (
            f"{v_current}[{b_out_tag}]overlay=x=(W-w)/2:y={pip_y}:"
            f"enable='between(t,{b_st_s:.3f},{en_end_s:.3f})':eof_action=pass{v_next};"
        )
        return f"{broll_prep}{broll_overlay}", v_next

    scaled_w = max(64, int(round(item.width * scale_x)) // 2 * 2)
    b_y = (
        str(int(round(120 * scale_y)))
        if item.position == "top"
        else ("(H-h)/2" if item.position == "center" else str(int(round(280 * scale_y))))
    )
    loop_part = (
        f"trim=duration={b_dur_s:.3f},setpts=PTS-STARTPTS,fps={fps:g},"
        if is_video
        else "loop=loop=-1:size=2,"
    )
    broll_prep = (
        f"[{input_idx}:v]{loop_part}"
        f"scale={scaled_w}:-2{lut_chain},format=rgba,"
        f"setpts=PTS-STARTPTS+{b_st_s:.3f}/TB{fade_chain}[{b_out_tag}];"
    )
    broll_overlay = (
        f"{v_current}[{b_out_tag}]overlay=x=(W-w)/2:y={b_y}:"
        f"enable='between(t,{b_st_s:.3f},{en_end_s:.3f})':eof_action=repeat{v_next};"
    )
    return f"{broll_prep}{broll_overlay}", v_next


@dataclass(frozen=True, slots=True)
class CinemaMotionPlan:
    """Sub-pixel floating-point camera motion & editorial color grade plan (D-370 / D-372)."""

    filter_str: str
    jump_cuts_ms: tuple[int, ...]
    beats: tuple[tuple[int, int, float, float], ...]


def build_cinema_motion_filter(
    duration_ms: int,
    *,
    shot_cuts_ms: Sequence[int] = (),
    jump_cuts_ms: Sequence[int] = (),
    excitement_intervals_ms: Sequence[tuple[int, int]] = (),
    payoff_at_ms: int | None = None,
    fps: float = 25.0,
    width: int = VERTICAL_WIDTH,
    height: int = VERTICAL_HEIGHT,
    anchor_y: float = 0.34,
    cinema_grade: bool = True,
) -> CinemaMotionPlan:
    """Build a silky sub-pixel FFmpeg ``zoompan`` director motion filter + studio grade (D-370).

    Unlike integer ``sendcmd crop`` (which rounds crop dimensions to even pixels and strobes),
    ``zoompan=d=1`` evaluates floating-point zoom and motorized-slider gimbal offsets per frame
    with exact 0.000 ms AV sync and zero even/odd strobe:

    - Beat 0 (0..~4-5 s hook): smooth ``1.00x -> 1.11x`` push-in pulling into the speaker's eyes.
    - Silence/filler jump-cuts & long-hold beats (> 5.5 s): crisp ``1.00x <-> 1.12x`` A/B cam
      scale toggles masking jump-cuts like a two-camera studio switch.
    - Source camera cuts: alternating smooth push-ins (``1.00 -> 1.10x``) and breathing pull-backs
      (``1.10 -> 1.01x``).
    - Payoff beat: tight ``1.12 -> 1.15x`` dramatic lock-in anchored to the speaker's real face
      vertical centre (``anchor_y`` clamped to ``[0.24, 0.46]``) with subtle motorized-slider drift.
    """
    if duration_ms <= 0:
        raise ValueError(f"duration_ms must be positive, got {duration_ms}")
    if fps <= 0:
        raise ValueError(f"fps must be positive, got {fps}")
    eff_anchor_y = max(0.24, min(0.46, float(anchor_y)))

    min_edge_ms = 1_500
    max_edge_ms = duration_ms - 1_200
    raw_edges: list[tuple[int, str]] = []
    for t in shot_cuts_ms:
        if min_edge_ms < t < max_edge_ms:
            raw_edges.append((int(t), "shot"))
    for t in jump_cuts_ms:
        if min_edge_ms < t < max_edge_ms:
            raw_edges.append((int(t), "jump"))
    raw_edges.sort(key=lambda item: (item[0], 0 if item[1] == "shot" else 1))

    # Deduplicate boundaries closer than 1.8 s so the camera never stutters on adjacent cuts.
    merged_edges: list[tuple[int, str]] = []
    for t, kind in raw_edges:
        if not merged_edges or (t - merged_edges[-1][0]) >= 1_800:
            merged_edges.append((t, kind))
        elif kind == "shot" and merged_edges[-1][1] != "shot":
            merged_edges[-1] = (t, kind)

    # Subdivide any static hold longer than 5.5 s into ~4-5 s director beats aligned to
    # vocal excitement or payoff moments when available.
    split_points: list[tuple[int, str]] = [(0, "hook"), *merged_edges]
    final_edges: list[tuple[int, str]] = []
    for idx, (seg_start, seg_kind) in enumerate(split_points):
        seg_end = split_points[idx + 1][0] if idx + 1 < len(split_points) else duration_ms
        final_edges.append((seg_start, seg_kind))
        span = seg_end - seg_start
        if span > 5_500:
            preferred: list[int] = [
                int(ex_s)
                for ex_s, _ in excitement_intervals_ms
                if seg_start + 2_200 <= ex_s <= seg_end - 2_000
            ]
            if payoff_at_ms is not None and seg_start + 2_200 <= payoff_at_ms <= seg_end - 2_000:
                preferred.append(int(payoff_at_ms))
            cursor = seg_start
            while seg_end - cursor > 5_500:
                window_lo = cursor + 2_500
                window_hi = min(seg_end - 2_000, cursor + 5_200)
                cands = [p for p in preferred if window_lo <= p <= window_hi]
                if cands:
                    cut_t = cands[0]
                else:
                    remaining = seg_end - cursor
                    n_chunks = max(2, math.ceil(remaining / 4_800))
                    cut_t = cursor + remaining // n_chunks
                if cut_t <= cursor + 1_500 or cut_t >= seg_end - 1_500:
                    break
                final_edges.append((cut_t, "director"))
                cursor = cut_t

    beats: list[tuple[int, int, float, float]] = []
    planned_jumps: list[int] = []
    for idx, (b_start, b_kind) in enumerate(final_edges):
        b_end = final_edges[idx + 1][0] if idx + 1 < len(final_edges) else duration_ms
        if b_end <= b_start:
            continue
        is_payoff = payoff_at_ms is not None and b_start <= payoff_at_ms < b_end
        if idx == 0:
            z0, z1 = 1.00, 1.14
        else:
            prev_end = beats[-1][3]
            if is_payoff and b_end - b_start >= 1_800:
                z0, z1 = (1.14, 1.19) if prev_end < 1.10 else (1.02, 1.15)
            elif b_kind in ("jump", "director"):
                if prev_end >= 1.10:
                    z0, z1 = 1.00, 1.09
                else:
                    z0, z1 = 1.14, 1.18
            else:
                if prev_end >= 1.10 and idx % 2 == 1:
                    z0, z1 = 1.12, 1.01
                else:
                    z0, z1 = 1.00, 1.12
            if abs(z0 - prev_end) >= 0.05:
                planned_jumps.append(b_start)
        z0 = max(1.00, min(1.20, z0))
        z1 = max(1.00, min(1.20, z1))
        beats.append((b_start, b_end, z0, z1))

    if not beats:
        beats = [(0, duration_ms, 1.00, 1.12)]

    beat_exprs: list[str] = []
    beat_end_frames: list[int] = []
    for b_start, b_end, z0, z1 in beats:
        f0 = round(b_start * fps / 1000.0)
        f1 = max(f0 + 1, round(b_end * fps / 1000.0))
        span_f = f1 - f0
        dz = z1 - z0
        if abs(dz) < 1e-4:
            expr = f"{z0:.4f}"
        else:
            sign = "+" if dz >= 0 else "-"
            # D-374: Cosine ease-in-out S-curve (0 -> 1 with zero start/stop velocity)
            # eliminates robotic linear zoom stops while staying 100% sub-pixel silky.
            expr = f"{z0:.4f}{sign}{abs(dz):.4f}*(0.5-0.5*cos(PI*min(1,max(0,(in-{f0})/{span_f}))))"
        beat_exprs.append(expr)
        beat_end_frames.append(f1)

    z_expr = beat_exprs[-1]
    for f1, expr in reversed(list(zip(beat_end_frames[:-1], beat_exprs[:-1], strict=True))):
        z_expr = f"if(lt(in,{f1}),{expr},{z_expr})"

    zp = (
        f"zoompan=z='{z_expr}'"
        f":x='iw/2-(iw/zoom/2)+(iw-iw/zoom)*0.08*sin(in*0.022)'"
        f":y='ih*{eff_anchor_y:.3f}-(ih/zoom*{eff_anchor_y:.3f})'"
        f":d=1:s={width}x{height}:fps={fps:g},setsar=1"
    )
    if cinema_grade:
        zp = (
            f"{zp},eq=contrast=1.05:saturation=1.09:brightness=0.01,"
            f"unsharp=3:3:0.35:3:3:0.0,vignette=PI/7:eval=init"
        )

    return CinemaMotionPlan(
        filter_str=zp,
        jump_cuts_ms=tuple(planned_jumps),
        beats=tuple(beats),
    )


def render_clip(
    clip: Clip,
    source: Path,
    ass_path: Path,
    fonts_dir: Path,
    output: Path,
    source_width: int,
    source_height: int,
    encoder: Encoder = Encoder.X264,
    focus_x: int | None = None,
    focus_points: Sequence[tuple[int, int]] = (),
    ffmpeg: Path | None = None,
    crf: int = 20,
    reframe: Reframe | None = None,
    *,
    face_center_y: int | None = None,
    face_height: int | None = None,
    punch_ins: Sequence[tuple[int, float]] = (),
    fps: float | None = None,
    deliverable: bool = False,
    speech_chain: bool | None = None,
    two_pass_loudness: bool = False,
    silence_plan: SilencePlan | None = None,
    split_crops: tuple[tuple[int, int, int, int], tuple[int, int, int, int]] | None = None,
    brand_kit: BrandKit | None = None,
    music_bed_path: Path | None = None,
    music_ducking_volume: float = 0.25,
    b_roll: Sequence[BRollItem] = (),
    for_review: bool = False,
    assembly_spans: Sequence[AssemblySpan] | None = None,
    plan: VisualEditPlan | None = None,
    per_shot_boxes: Sequence[tuple[int, int, int | None, int | None]] = (),
    target_face_height_share: float = TARGET_FACE_HEIGHT_SHARE,
    cinema_motion: str | None = None,
    cinema_sfx_events_ms: Sequence[int] | None = None,
    cinema_broll_events_ms: Sequence[int] = (),
    cinema_pop_events_ms: Sequence[int] = (),
    cinema_music_mood: str = "none",
    cinema_music_stem_path: Path | None = None,
    cinema_speech_intervals_ms: Sequence[tuple[int, int]] = (),
    subtitle_overlay_path: Path | None = None,
    burn_subtitles: bool = True,
    assembly_crossfade_ms: int = 0,
    seamless_audio_wav: Path | None = None,
    split_screen_windows: Sequence[
        tuple[int, int, tuple[int, int, int, int], tuple[int, int, int, int]]
    ] = (),
    cinema_riser_events_ms: Sequence[int] = (),
    target_width: int = VERTICAL_WIDTH,
    target_height: int = VERTICAL_HEIGHT,
    hwdecode: Literal["auto", "cuda", "off"] = "auto",
    lut_path: Path | None = None,
    lut_interp: str = "tetrahedral",
    cached_loudness: LoudnessStats | None = None,
    encode_semaphore: AbstractContextManager[Any] | None = None,
    gpu_index: int | None = None,
) -> RenderResult:
    """Cut, reframe, burn in Kurdish captions and encode one clip.

    The clip's own gate runs first: `assert_renderable()` covers Kurdish invariant #2 and §2's
    QC-before-output rule, so a rejected clip cannot reach an encoder through this function.

    Raises:
        BoundaryInvariantViolated: Kurdish invariant #2 fails for this clip.
        ValueError: the clip has not cleared QC, or has no editorial/output block.
        MissingRtlStack: this ffmpeg cannot shape Arabic script (§4.3.2).
        RenderError: no ffmpeg, the requested encoder is absent, or the encode failed.
    """
    clip.assert_renderable(for_review=for_review)
    _validate_gpu_index(gpu_index)
    if hwdecode not in ("auto", "cuda", "off"):
        raise ValueError(f"hwdecode must be 'auto', 'cuda', or 'off', got {hwdecode!r}")
    if brand_kit is not None:
        brand_kit.assert_valid()
        if brand_kit.logo_path is not None:
            assert_asset_provenance(brand_kit.logo_path)

    effective_lut_path: Path | None = (
        lut_path
        if lut_path is not None
        else (brand_kit.lut_path if brand_kit is not None else None)
    )
    effective_lut_interp = (
        lut_interp
        if lut_path is not None
        else (
            brand_kit.lut_interp
            if (brand_kit is not None and brand_kit.lut_path is not None)
            else lut_interp
        )
    )
    brand_lut_f: str | None = None
    if effective_lut_path is not None:
        from hawedit.v8.color_harmony import ColorHarmonyError, build_ffmpeg_lut3d_filter

        assert_asset_provenance(effective_lut_path)
        try:
            brand_lut_f = build_ffmpeg_lut3d_filter(effective_lut_path, interp=effective_lut_interp)
        except (ColorHarmonyError, ValueError) as exc:
            raise RenderError(f"Invalid brand look LUT {effective_lut_path}: {exc}") from exc

    if music_bed_path is not None:
        if deliverable:
            raise ProvenanceViolation("production profile forbids unvetted background music bed")
        assert_asset_provenance(music_bed_path)

    if cinema_music_stem_path is not None:
        assert_asset_provenance(cinema_music_stem_path)

    for b_item in b_roll:
        assert_asset_provenance(b_item.path)

    if plan is not None:
        if plan.clip_id != clip.clip_id:
            raise ValueError(f"plan clip_id {plan.clip_id!r} does not match clip {clip.clip_id!r}")
        if assembly_spans:
            for sp in assembly_spans:
                if (
                    sp.source_in_ms < plan.time_mapping.clip_in_ms
                    or sp.source_out_ms > plan.time_mapping.clip_out_ms
                ):
                    raise ValueError(
                        "assembly_spans interval lies outside plan time_mapping interval"
                    )
        elif (
            plan.time_mapping.clip_in_ms != clip.in_ms
            or plan.time_mapping.clip_out_ms != clip.out_ms
        ):
            raise ValueError("plan time_mapping interval does not match clip interval")

    effective_reframe = (
        (Reframe.FACE_TRACKED if focus_points else Reframe.STATIC_CENTRE)
        if reframe is None
        else reframe
    )
    if not isinstance(effective_reframe, Reframe):
        raise TypeError("reframe must be a Reframe value")
    if effective_reframe is Reframe.STATIC_CENTRE and focus_points:
        raise ValueError("static reframe mode cannot carry focus points")
    if effective_reframe is Reframe.BLURRED_FILL and focus_points:
        raise ValueError("blurred_fill reframe mode cannot carry focus points")
    if effective_reframe is Reframe.TWO_PERSON_SPLIT and focus_points:
        raise ValueError("two_person_split reframe mode cannot carry focus points")
    if effective_reframe is Reframe.TWO_PERSON_SPLIT and not split_crops:
        raise ValueError("two_person_split reframe mode requires split_crops")
    if effective_reframe is not Reframe.TWO_PERSON_SPLIT and split_crops:
        raise ValueError("split_crops can only be passed when reframe is TWO_PERSON_SPLIT")
    if (
        effective_reframe
        not in (Reframe.STATIC_CENTRE, Reframe.BLURRED_FILL, Reframe.TWO_PERSON_SPLIT)
        and not focus_points
    ):
        raise ValueError("dynamic reframe mode needs focus points")

    # The final name is a write-once publication target, never ffmpeg's working file. Checking
    # before the expensive probes/encode gives deterministic reruns, while the atomic link at
    # publication time closes the race with another worker that passes this same preflight.
    if os.path.lexists(output):
        raise RenderError(
            f"refusing to overwrite render artifact {output}; choose a new clip/run id"
        )

    binary = ffmpeg or find_ffmpeg()
    if binary is None:
        raise RenderError("no ffmpeg available — run hawedit-ffmpeg-setup or set HAWEDIT_FFMPEG")

    version, buildconf = _probe_ffmpeg_version_and_buildconf(binary)
    # §4.3.2: a build that accepts shaping=complex may still lack HarfBuzz, and the failure is
    # invisible until a client sees the captions. Checked here, not only in the golden test.
    assert_rtl_stack(buildconf, linked_libraries(binary))

    encoder_ok = (
        encoder_available(encoder, binary, gpu_index=gpu_index)
        if gpu_index is not None
        else encoder_available(encoder, binary)
    )
    if not encoder_ok:
        raise RenderError(
            f"{binary} has no {encoder.value} encoder. §6 puts NVENC on hawapc01; falling back "
            f"to x264 here would make any throughput figure a measurement of the wrong encoder."
        )

    duration_ms = clip.out_ms - clip.in_ms
    has_assembly = assembly_spans is not None and len(assembly_spans) > 0
    effective_duration_ms = (
        sum(sp.source_out_ms - sp.source_in_ms for sp in assembly_spans)
        if (has_assembly and assembly_spans is not None)
        else (
            (duration_ms - silence_plan.total_removed_ms)
            if (silence_plan is not None and silence_plan.total_removed_ms > 0)
            else duration_ms
        )
    )
    if burn_subtitles and subtitle_overlay_path is None:
        if not ass_path.exists():
            raise RenderError(f"no subtitle file at {ass_path} — §4.3 captions are not optional")
        try:
            ass_text = ass_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise RenderError(f"cannot read subtitle file {ass_path}: {exc}") from exc
        # Subtitles are burned into a stream ffmpeg has already cut, so t=0 is the start of the
        # clip. A file carrying source-absolute stamps draws nothing and ships a caption-free MP4;
        # checked here on whatever file arrives, not only where `build_ass` writes one.
        assert_captions_within_clip(ass_text, effective_duration_ms)
        _assert_fonts_dir_provenance(fonts_dir)
        try:
            assert_ass_fonts_cover_kurdish(ass_text, fonts_dir)
        except FontCoverageError as exc:
            raise RenderError(str(exc)) from exc
    # Measured on the real fixture: asking for 0..8000 ms of a 4162 ms source makes ffmpeg
    # exit 0 and write 4180 ms. Nothing in the numbers is wrong — the clip is internally
    # consistent — so the only place to catch it is against the media itself, before encoding.
    source_ms = _cached_probe_duration_ms(source, binary)
    if has_assembly:
        assert assembly_spans is not None
        for span in assembly_spans:
            if span.source_out_ms > source_ms:
                raise RenderError(
                    f"assembled span ends at {span.source_out_ms} ms but {source.name} "
                    f"is {source_ms} ms. ffmpeg would encode this successfully and truncate it."
                )
    elif clip.out_ms > source_ms:
        raise RenderError(
            f"clip {clip.clip_id} ends at {clip.out_ms} ms but {source.name} is {source_ms} ms. "
            f"ffmpeg would encode this successfully and truncate it, and the shipped clip would "
            f"end {clip.out_ms - source_ms} ms before its own final_out — mid-sentence, which "
            f"§8.3 asserts against on every shipped clip."
        )
    if target_width < 2 or target_height < 2 or target_width % 2 != 0 or target_height % 2 != 0:
        raise ValueError(
            f"target_width and target_height must be even integers >= 2, got "
            f"{target_width}x{target_height}"
        )
    output.parent.mkdir(parents=True, exist_ok=True)
    effective_cinema_motion = cinema_motion
    has_vignette = False
    if effective_cinema_motion:
        if "vignette=PI/6.5:eval=init" in effective_cinema_motion:
            effective_cinema_motion = (
                effective_cinema_motion.replace(",vignette=PI/6.5:eval=init", "")
                .replace("vignette=PI/6.5:eval=init,", "")
                .replace("vignette=PI/6.5:eval=init", "")
            )
            has_vignette = True
        elif (
            "eq=contrast=1.07:" in effective_cinema_motion
            and "vignette=" not in effective_cinema_motion
        ):
            has_vignette = True
    cinema_has_unsharp = bool(effective_cinema_motion and "unsharp=" in effective_cinema_motion)
    apply_reframe_unsharp = deliverable and not cinema_has_unsharp

    if effective_reframe is Reframe.BLURRED_FILL:
        video_filter = blurred_fill_filter(
            source_width,
            source_height,
            target_width=target_width,
            target_height=target_height,
            lanczos=deliverable,
            unsharp=apply_reframe_unsharp,
        )
    elif effective_reframe is Reframe.TWO_PERSON_SPLIT:
        assert split_crops is not None
        video_filter = two_person_split_filter(
            source_width,
            source_height,
            split_crops[0],
            split_crops[1],
            target_width=target_width,
            target_height=target_height,
            lanczos=deliverable,
            unsharp=apply_reframe_unsharp,
        )
    else:
        video_filter = crop_filter(
            source_width,
            source_height,
            focus_x,
            focus_points=focus_points,
            face_center_y=face_center_y,
            face_height=face_height,
            punch_ins=punch_ins,
            per_shot_boxes=per_shot_boxes,
            clip_in_ms=clip.in_ms,
            target_width=target_width,
            target_height=target_height,
            lanczos=deliverable,
            unsharp=deliverable,
            cinema_grade=cinema_has_unsharp,
            target_face_height_share=target_face_height_share,
        )

    # Keep the container suffix: ffmpeg infers its muxer from the path. NamedTemporaryFile is
    # closed before ffmpeg starts so Windows can replace its empty placeholder with the encode.
    with tempfile.NamedTemporaryFile(
        dir=output.parent,
        prefix=f".{output.stem}.",
        suffix=output.suffix,
        delete=False,
    ) as staging_file:
        staging = Path(staging_file.name)

    filter_script: Path | None = None
    sfx_wav_path: Path | None = None
    pip_mask_paths: list[Path] = []
    try:
        decode_threads = [] if (deliverable or has_assembly) else ["-threads", "1"]
        hwdecode_args: list[str] = []
        if hwdecode != "off":
            from hawedit.v8.episode_proxy import probe_cuda_hwdecode_supported

            source_codec = ""
            try:
                source_codec = (
                    _cached_probe_stream(source, "stream=codec_name", binary, video_only=True)
                    .strip()
                    .lower()
                )
            except IngestError:
                source_codec = ""
            if source_codec and probe_cuda_hwdecode_supported(binary, source_codec):
                hwdecode_args = (
                    ["-hwaccel", "cuda", "-hwaccel_device", str(gpu_index)]
                    if gpu_index is not None
                    else ["-hwaccel", "cuda"]
                )
            elif hwdecode == "cuda":
                raise RenderError(
                    f"hwdecode='cuda' requested but CUDA hardware decode is unsupported for "
                    f"codec {source_codec or 'unknown'!r} on {binary} (strict fail-stop)"
                )
        color_metadata = list(DELIVERY_COLOR_ARGS) if deliverable else []
        clip_fps = fps if fps is not None else frame_rate(source, binary)
        if (
            isinstance(clip_fps, bool)
            or not math.isfinite(clip_fps)
            or not (_MIN_FRAME_RATE_FPS <= clip_fps <= _MAX_FRAME_RATE_FPS)
        ):
            raise RenderError(
                f"invalid frame rate {clip_fps!r} fps "
                f"(expected {_MIN_FRAME_RATE_FPS:g}..{_MAX_FRAME_RATE_FPS:g})"
            )
        video_args = deliverable_video_args(
            encoder, crf, fps=clip_fps, deliverable=deliverable, gpu_index=gpu_index
        )

        loudness_p1: LoudnessStats | None = None
        loudness_p2: LoudnessStats | None = None
        use_speech_chain = deliverable if speech_chain is None else speech_chain
        use_two_pass = deliverable or two_pass_loudness
        fade_cfg = (15, 60) if use_speech_chain and effective_duration_ms >= 500 else None
        if use_two_pass:
            if cached_loudness is not None:
                loudness_p1 = cached_loudness
            elif seamless_audio_wav is not None:
                if not seamless_audio_wav.is_file():
                    raise RenderError(f"seamless audio WAV not found: {seamless_audio_wav}")
                loudness_p1 = measure_audio_loudness(
                    source=seamless_audio_wav,
                    in_ms=0,
                    duration_ms=effective_duration_ms,
                    binary=binary,
                    speech_chain=use_speech_chain,
                    retained_intervals_ms=(),
                    assembly_spans=None,
                )
            else:
                loudness_p1 = measure_audio_loudness(
                    source=source,
                    in_ms=clip.in_ms,
                    duration_ms=duration_ms,
                    binary=binary,
                    speech_chain=use_speech_chain,
                    retained_intervals_ms=(
                        silence_plan.retained_intervals_ms
                        if (silence_plan is not None and silence_plan.total_removed_ms > 0)
                        else ()
                    ),
                    assembly_spans=assembly_spans if has_assembly else None,
                )
            af_chain = audio_filter(
                measured=loudness_p1,
                linear=True,
                speech_chain=use_speech_chain,
                boundary_fade_ms=fade_cfg,
                duration_ms=effective_duration_ms,
            )
            loglevel_args = ["-loglevel", "info"]
        else:
            af_chain = audio_filter(
                speech_chain=use_speech_chain,
                boundary_fade_ms=fade_cfg,
                duration_ms=effective_duration_ms,
            )
            loglevel_args = ["-loglevel", "error"]

        has_pb = brand_kit is not None and brand_kit.progress_bar.enabled
        sub_f = subtitle_filter(ass_path, fonts_dir) if burn_subtitles else "null"
        extra_inputs: list[str] = []
        has_logo = brand_kit is not None and brand_kit.logo_path is not None
        has_b_roll = len(b_roll) > 0
        has_silence = silence_plan is not None and silence_plan.total_removed_ms > 0
        has_music = music_bed_path is not None
        has_sfx = (
            (
                cinema_sfx_events_ms is not None
                or bool(cinema_broll_events_ms)
                or bool(cinema_riser_events_ms)
                or cinema_music_mood != "none"
                or cinema_music_stem_path is not None
            )
            and not has_music
            and effective_duration_ms >= 3_000
        )
        has_assembly = assembly_spans is not None and len(assembly_spans) > 0
        assembly_input_args: list[str] = []
        assembly_span_indices: tuple[int, ...] = ()
        assembly_span_offsets: tuple[int, ...] = ()
        if has_assembly and assembly_spans is not None:
            from hawedit.assembly import clustered_span_input_args

            assembly_input_args, assembly_span_indices, assembly_span_offsets = (
                clustered_span_input_args(assembly_spans, source)
            )
            current_input_idx = max(assembly_span_indices) + 1
        else:
            current_input_idx = 1
        has_sub_overlay = burn_subtitles and subtitle_overlay_path is not None
        has_split_windows = len(split_screen_windows) > 0
        logo_input_idx: int | None = None
        if has_logo and brand_kit is not None and brand_kit.logo_path is not None:
            extra_inputs.extend(["-i", str(brand_kit.logo_path)])
            logo_input_idx = current_input_idx
            current_input_idx += 1

        b_roll_inputs: list[tuple[int, BRollItem, int | None]] = []
        if has_b_roll:
            from hawedit.v8.color_harmony import ensure_rounded_rect_alpha_mask_png

            pip_mask_idx_by_geom: dict[tuple[int, int, int], int] = {}
            for b_item in b_roll:
                extra_inputs.extend(["-i", str(b_item.path)])
                b_in_idx = current_input_idx
                current_input_idx += 1
                mask_in_idx: int | None = None
                if b_item.position == "top_pip":
                    pip_w, pip_h, pip_r, _ = _top_pip_geometry(b_item, target_width, target_height)
                    geom_key = (pip_w + 6, pip_h + 6, pip_r)
                    cached_idx = pip_mask_idx_by_geom.get(geom_key)
                    if cached_idx is None:
                        mask_p = staging.with_name(
                            f".{staging.stem}.pipmask_{geom_key[0]}x{geom_key[1]}_r{geom_key[2]}.png"
                        )
                        ensure_rounded_rect_alpha_mask_png(
                            geom_key[0], geom_key[1], geom_key[2], mask_p
                        )
                        pip_mask_paths.append(mask_p)
                        extra_inputs.extend(["-i", str(mask_p)])
                        cached_idx = current_input_idx
                        current_input_idx += 1
                        pip_mask_idx_by_geom[geom_key] = cached_idx
                    mask_in_idx = cached_idx
                b_roll_inputs.append((b_in_idx, b_item, mask_in_idx))

        music_input_idx: int | None = None
        if has_music and music_bed_path is not None:
            if not music_bed_path.is_file():
                raise FileNotFoundError(f"music bed file not found: {music_bed_path}")
            extra_inputs.extend(["-i", str(music_bed_path)])
            music_input_idx = current_input_idx
            current_input_idx += 1

        sfx_input_idx: int | None = None
        if has_sfx:
            sfx_wav_path = staging.with_suffix(".sfx.wav")
            mood_val: MusicMood = (
                cinema_music_mood  # type: ignore[assignment]
                if cinema_music_mood in ("none", "curious", "cinematic", "energetic")
                else "none"
            )
            write_cinema_sfx_wav(
                sfx_wav_path,
                effective_duration_ms,
                transition_ms=cinema_sfx_events_ms or (),
                broll_events_ms=cinema_broll_events_ms,
                pop_ms=cinema_pop_events_ms,
                riser_ms=cinema_riser_events_ms,
                sample_rate=DELIVERY_AUDIO_RATE,
                music_mood=mood_val,
                speech_intervals_ms=cinema_speech_intervals_ms,
                music_stem_path=cinema_music_stem_path,
            )
            extra_inputs.extend(["-i", str(sfx_wav_path)])
            sfx_input_idx = current_input_idx
            current_input_idx += 1

        seamless_audio_input_idx: int | None = None
        if seamless_audio_wav is not None:
            if not seamless_audio_wav.is_file():
                raise RenderError(f"seamless audio WAV not found: {seamless_audio_wav}")
            extra_inputs.extend(["-i", str(seamless_audio_wav)])
            seamless_audio_input_idx = current_input_idx
            current_input_idx += 1

        sub_overlay_input_idx: int | None = None
        if has_sub_overlay and subtitle_overlay_path is not None:
            if not subtitle_overlay_path.is_file():
                raise RenderError(f"subtitle overlay file not found: {subtitle_overlay_path}")
            extra_inputs.extend(["-i", str(subtitle_overlay_path)])
            sub_overlay_input_idx = current_input_idx
            current_input_idx += 1

        vignette_input_idx: int | None = None
        if has_vignette:
            vignette_png = get_or_create_vignette_png(target_width, target_height)
            extra_inputs.extend(["-i", str(vignette_png)])
            vignette_input_idx = current_input_idx
            current_input_idx += 1

        filter_script_content: str | None = None
        if (
            has_logo
            or has_pb
            or has_silence
            or has_music
            or has_sfx
            or has_assembly
            or has_b_roll
            or has_sub_overlay
            or has_split_windows
            or has_vignette
            or seamless_audio_input_idx is not None
        ):
            framed_before_silence = False
            if has_assembly and assembly_spans is not None:
                from hawedit.assembly import assembled_splice_filter

                # Enforce >= 12 ms seam fade on multi-cut crossfades (0 uses 30 ms default).
                effective_crossfade_ms = (
                    max(_MIN_ASSEMBLY_SEAM_FADE_MS, assembly_crossfade_ms)
                    if (len(assembly_spans) > 1 and assembly_crossfade_ms > 0)
                    else assembly_crossfade_ms
                )
                # Keep v=1:a=1 in concat even when seamless_audio_wav replaces the audible track:
                # FFmpeg concat anchors each segment end to max(video_dur, audio_dur), so v=1:a=0
                # accumulates per-span frame truncation drift ahead of the proxy camera_plan.
                concat_fade_ms = (
                    0 if seamless_audio_input_idx is not None else effective_crossfade_ms
                )
                splice_str = assembled_splice_filter(
                    assembly_spans,
                    crossfade_ms=concat_fade_ms,
                    input_offsets_ms=assembly_span_offsets,
                    input_indices=assembly_span_indices,
                    fps=clip_fps,
                )
                # Resample concatenated (or pre-spliced seamless) audio to DELIVERY_AUDIO_RATE
                # before loudnorm so FFmpeg's loudnorm does not truncate spliced streams.
                if seamless_audio_input_idx is not None:
                    trim_prefix = (
                        f"{splice_str};[a_concat]anullsink;"
                        f"[v_concat]fps={clip_fps}[v_cfr];"
                        f"[{seamless_audio_input_idx}:a]aresample={DELIVERY_AUDIO_RATE}[a_cfr];"
                    )
                else:
                    trim_prefix = (
                        f"{splice_str};[v_concat]fps={clip_fps}[v_cfr];"
                        f"[a_concat]aresample={DELIVERY_AUDIO_RATE}[a_cfr];"
                    )
                v_in = "[v_cfr]"
                a_in = "[a_cfr]"
            elif has_silence and silence_plan is not None:
                # Frame on the native pre-trim PTS timeline BEFORE silence_trim_filter resets
                # per-segment PTS via setpts=PTS-STARTPTS. Otherwise fractional -ss offsets and
                # concat frame rounding shift camera cuts by up to 1 frame relative to crop_filter,
                # producing 1-frame double-cut flashes on every source shot boundary.
                stf = silence_trim_filter(
                    silence_plan.retained_intervals_ms,
                    video_in="[v_framed]",
                    clip_duration_ms=duration_ms,
                )
                if not stf:
                    raise RenderError(
                        f"silence plan removed {silence_plan.total_removed_ms} ms "
                        "but produced an empty trim filter"
                    )
                if seamless_audio_input_idx is not None:
                    trim_prefix = (
                        f"[0:v]{video_filter}[v_framed];{stf};[a_tightened]anullsink;"
                        f"[v_tightened]fps={clip_fps}[v_cfr];"
                        f"[{seamless_audio_input_idx}:a]aresample={DELIVERY_AUDIO_RATE}[a_cfr];"
                    )
                else:
                    trim_prefix = (
                        f"[0:v]{video_filter}[v_framed];{stf};[v_tightened]fps={clip_fps}[v_cfr];"
                        f"[a_tightened]aresample={DELIVERY_AUDIO_RATE}[a_cfr];"
                    )
                v_in = "[v_cfr]"
                a_in = "[a_cfr]"
                framed_before_silence = True
            else:
                trim_prefix = ""
                v_in = "[0:v]"
                a_in = (
                    f"[{seamless_audio_input_idx}:a]"
                    if seamless_audio_input_idx is not None
                    else "[0:a]"
                )

            # Optional per-window 50/50 banter split-screen overlay (V10.2 D-394, V18 D-397):
            # apply any zoompan cinema_motion ONLY to the single-speaker base stream BEFORE
            # compositing split-screen overlays so digital zoom cannot warp the divider or faces.
            applied_cinema_before_split = False
            if has_split_windows:
                if framed_before_silence:
                    raise ValueError(
                        "split_screen_windows cannot be combined with silence trimming "
                        "(framed_before_silence=True)"
                    )
                for w_idx, (sw_s, sw_e, top_c, bot_c) in enumerate(split_screen_windows):
                    if sw_s < 0 or sw_e <= sw_s:
                        raise ValueError(
                            f"split_screen_windows[{w_idx}] has invalid interval ({sw_s}, {sw_e})"
                        )
                    for pane_name, (cx, cy, cw, ch) in (("top", top_c), ("bottom", bot_c)):
                        if cw <= 0 or ch <= 0:
                            raise ValueError(
                                f"split_screen_windows[{w_idx}] {pane_name} crop dimensions must "
                                f"be positive, got {cw}x{ch}"
                            )
                        if cx < 0 or cy < 0:
                            raise ValueError(
                                f"split_screen_windows[{w_idx}] {pane_name} crop coordinates must "
                                f"be non-negative, got ({cx}, {cy})"
                            )
                        if cx + cw > source_width or cy + ch > source_height:
                            raise ValueError(
                                f"split_screen_windows[{w_idx}] {pane_name} crop box "
                                f"({cx}, {cy}, {cw}, {ch}) exceeds source dimensions "
                                f"{source_width}x{source_height}"
                            )
                split_clauses: list[str] = [
                    f"{v_in}split={len(split_screen_windows) + 1}[v_sp_main]"
                ]
                split_src_tags = [f"[v_sp_src_{i}]" for i in range(len(split_screen_windows))]
                split_clauses[0] += "".join(split_src_tags)
                if effective_cinema_motion and "zoompan" in effective_cinema_motion:
                    if effective_reframe in (Reframe.BLURRED_FILL, Reframe.TWO_PERSON_SPLIT):
                        split_clauses.append(
                            f"[v_sp_main]{video_filter}[v_sp_pre_cm];"
                            f"[v_sp_pre_cm]{effective_cinema_motion}[v_sp_cur_0]"
                        )
                    else:
                        split_clauses.append(
                            f"[v_sp_main]{video_filter},{effective_cinema_motion}[v_sp_cur_0]"
                        )
                    applied_cinema_before_split = True
                else:
                    split_clauses.append(f"[v_sp_main]{video_filter}[v_sp_cur_0]")
                pane_h = target_height // 2
                scale_flags = ":flags=lanczos" if deliverable else ""
                clip_dur_s = effective_duration_ms / 1000.0
                pre_cap_s = max(0.0, clip_dur_s - 0.1)
                for w_idx, (sw_s, sw_e, top_c, bot_c) in enumerate(split_screen_windows):
                    tx, ty, tw, th = top_c
                    bx, by, bw, bh = bot_c
                    s_s = sw_s / 1000.0
                    e_s = max(s_s + 0.01, (sw_e - 5) / 1000.0)
                    cur_tag = f"[v_sp_cur_{w_idx}]"
                    nxt_tag = f"[v_sp_cur_{w_idx + 1}]"
                    # Guard each split branch with trim so 4K Lanczos scalers only process active
                    # window frames (+0.100s EOF cushion), with a 10 fps black pre-pad before s_s
                    # so overlay framesync avoids multi-GB main-branch buffering while preserving
                    # bit-identical output across 23.976..60 fps.
                    pre_frames = int(math.floor(min(s_s, pre_cap_s) * 10.0))
                    trim_start = pre_frames / 10.0
                    trim_end = e_s + 0.100
                    if pre_frames > 0:
                        split_clauses.append(
                            f"color=c=black:s={target_width}x{target_height}:r=10,"
                            f"trim=end_frame={pre_frames},setsar=1,format=yuv420p"
                            f"[sp_pre_{w_idx}];"
                            f"[v_sp_src_{w_idx}]trim=start={trim_start:.1f}:end={trim_end:.3f},"
                            f"setpts=PTS-STARTPTS,split=2[sp_t_{w_idx}][sp_b_{w_idx}];"
                            f"[sp_t_{w_idx}]crop={tw}:{th}:{tx}:{ty},"
                            f"scale={target_width}:{pane_h}{scale_flags}[sp_tp_{w_idx}];"
                            f"[sp_b_{w_idx}]crop={bw}:{bh}:{bx}:{by},"
                            f"scale={target_width}:{pane_h}{scale_flags}[sp_bp_{w_idx}];"
                            f"[sp_tp_{w_idx}][sp_bp_{w_idx}]vstack=inputs=2,"
                            f"drawbox=x=0:y={pane_h - 2}:w={target_width}:h=4:"
                            f"color=0xFFD700@0.95:t=fill,setsar=1,format=yuv420p"
                            f"[sp_act_{w_idx}];"
                            f"[sp_pre_{w_idx}][sp_act_{w_idx}]concat=n=2:v=1:a=0"
                            f"[sp_comp_{w_idx}];"
                            f"{cur_tag}[sp_comp_{w_idx}]overlay=0:0:"
                            f"enable='gte(t,{s_s:.3f})*lt(t,{e_s:.3f})':eof_action=repeat"
                            f"{nxt_tag}"
                        )
                    else:
                        split_clauses.append(
                            f"[v_sp_src_{w_idx}]trim=start=0.000:end={trim_end:.3f},"
                            f"split=2[sp_t_{w_idx}][sp_b_{w_idx}];"
                            f"[sp_t_{w_idx}]crop={tw}:{th}:{tx}:{ty},"
                            f"scale={target_width}:{pane_h}{scale_flags}[sp_tp_{w_idx}];"
                            f"[sp_b_{w_idx}]crop={bw}:{bh}:{bx}:{by},"
                            f"scale={target_width}:{pane_h}{scale_flags}[sp_bp_{w_idx}];"
                            f"[sp_tp_{w_idx}][sp_bp_{w_idx}]vstack=inputs=2,"
                            f"drawbox=x=0:y={pane_h - 2}:w={target_width}:h=4:"
                            f"color=0xFFD700@0.95:t=fill[sp_comp_{w_idx}];"
                            f"{cur_tag}[sp_comp_{w_idx}]overlay=0:0:"
                            f"enable='gte(t,{s_s:.3f})*lt(t,{e_s:.3f})':eof_action=repeat"
                            f"{nxt_tag}"
                        )
                trim_prefix += ";".join(split_clauses) + ";"
                v_in = f"[v_sp_cur_{len(split_screen_windows)}]"
                framed_before_silence = True
            post_cinema_motion = None if applied_cinema_before_split else effective_cinema_motion

            sub_ov_scale = ""
            sub_ov_y = 0
            if has_sub_overlay and subtitle_overlay_path is not None:
                from hawedit.v8.tiktok_subs import read_overlay_band_metadata

                ov_band = read_overlay_band_metadata(subtitle_overlay_path)
                if ov_band is not None and ov_band.cropped:
                    if (
                        target_width != ov_band.canvas_width
                        or target_height != ov_band.canvas_height
                    ):
                        scaled_band_h = max(
                            2,
                            int(
                                round(
                                    ov_band.band_height_px * target_height / ov_band.canvas_height
                                )
                            )
                            // 2
                            * 2,
                        )
                        sub_ov_scale = f"scale={target_width}:{scaled_band_h}:flags=lanczos,"
                        sub_ov_y = int(
                            round(
                                ov_band.overlay_y_offset_px * target_height / ov_band.canvas_height
                            )
                        )
                    else:
                        sub_ov_scale = ""
                        sub_ov_y = ov_band.overlay_y_offset_px
                elif target_width != VERTICAL_WIDTH or target_height != VERTICAL_HEIGHT:
                    sub_ov_scale = f"scale={target_width}:{target_height}:flags=lanczos,"

            if has_b_roll or has_vignette:
                if framed_before_silence:
                    if post_cinema_motion:
                        v_base = f"{v_in}{post_cinema_motion}[v_cinema];"
                        v_current = "[v_cinema]"
                    else:
                        v_base = ""
                        v_current = v_in
                else:
                    if post_cinema_motion:
                        if effective_reframe in (Reframe.BLURRED_FILL, Reframe.TWO_PERSON_SPLIT):
                            v_base = (
                                f"{v_in}{video_filter}[v_pre_cm];"
                                f"[v_pre_cm]{post_cinema_motion}[v_cut];"
                            )
                        else:
                            v_base = f"{v_in}{video_filter},{post_cinema_motion}[v_cut];"
                    else:
                        v_base = f"{v_in}{video_filter}[v_cut];"
                    v_current = "[v_cut]"
                vig_step = ""
                if has_vignette and vignette_input_idx is not None:
                    vig_step = (
                        f"[{vignette_input_idx}:v]format=rgba[v_vig];"
                        f"{v_current}[v_vig]overlay=0:0:eof_action=repeat[v_vignetted];"
                    )
                    v_current = "[v_vignetted]"
                broll_steps = ""
                for idx, (b_in_idx, b_item, mask_in_idx) in enumerate(b_roll_inputs):
                    clause, v_current = build_broll_overlay_clause(
                        b_in_idx,
                        b_item,
                        idx,
                        v_current,
                        fps=clip_fps,
                        target_width=target_width,
                        target_height=target_height,
                        alpha_mask_input_idx=mask_in_idx,
                        lut_interp=effective_lut_interp,
                    )
                    broll_steps += clause
                lut_step = ""
                if brand_lut_f is not None:
                    lut_step = f"{v_current}{brand_lut_f}[v_lut];"
                    v_current = "[v_lut]"
                if has_sub_overlay and sub_overlay_input_idx is not None:
                    v_sub_chain = (
                        f"[{sub_overlay_input_idx}:v]{sub_ov_scale}format=rgba[v_sub_ov];"
                        f"{v_current}[v_sub_ov]overlay=0:{sub_ov_y}:eof_action=pass:shortest=0[v_sub]"
                    )
                else:
                    v_sub_chain = f"{v_current}{sub_f}[v_sub]"
                full_video = f"{v_base}{vig_step}{broll_steps}{lut_step}{v_sub_chain}"
            else:
                lut_suffix = f",{brand_lut_f}" if brand_lut_f is not None else ""
                if has_sub_overlay and sub_overlay_input_idx is not None:
                    ov_prep = f"[{sub_overlay_input_idx}:v]{sub_ov_scale}format=rgba[v_sub_ov];"
                    ov_op = f"[v_sub_ov]overlay=0:{sub_ov_y}:eof_action=pass:shortest=0[v_sub]"
                    ov_end = f"[v_pre_sub]{ov_op}"
                    if framed_before_silence:
                        if post_cinema_motion:
                            v_base = (
                                f"{v_in}{post_cinema_motion}{lut_suffix}[v_pre_sub];"
                                f"{ov_prep}{ov_end}"
                            )
                        elif brand_lut_f is not None:
                            v_base = f"{v_in}{brand_lut_f}[v_pre_sub];{ov_prep}{ov_end}"
                        else:
                            v_base = f"{ov_prep}{v_in}{ov_op}"
                    elif effective_reframe in (Reframe.BLURRED_FILL, Reframe.TWO_PERSON_SPLIT):
                        if post_cinema_motion:
                            v_base = (
                                f"{v_in}{video_filter}[v_split];"
                                f"[v_split]{post_cinema_motion}{lut_suffix}[v_pre_sub];"
                                f"{ov_prep}{ov_end}"
                            )
                        elif brand_lut_f is not None:
                            v_base = (
                                f"{v_in}{video_filter}[v_split];"
                                f"[v_split]{brand_lut_f}[v_pre_sub];{ov_prep}{ov_end}"
                            )
                        else:
                            v_base = f"{v_in}{video_filter}[v_split];{ov_prep}[v_split]{ov_op}"
                    else:
                        v_base = (
                            f"{v_in}{video_filter},{post_cinema_motion}{lut_suffix}[v_pre_sub];"
                            f"{ov_prep}{ov_end}"
                            if post_cinema_motion
                            else f"{v_in}{video_filter}{lut_suffix}[v_pre_sub];{ov_prep}{ov_end}"
                        )
                elif framed_before_silence:
                    if post_cinema_motion:
                        v_base = f"{v_in}{post_cinema_motion}{lut_suffix},{sub_f}[v_sub]"
                    elif brand_lut_f is not None:
                        v_base = f"{v_in}{brand_lut_f},{sub_f}[v_sub]"
                    else:
                        v_base = f"{v_in}{sub_f}[v_sub]"
                elif effective_reframe in (Reframe.BLURRED_FILL, Reframe.TWO_PERSON_SPLIT):
                    if post_cinema_motion:
                        v_base = (
                            f"{v_in}{video_filter}[v_split];"
                            f"[v_split]{post_cinema_motion}{lut_suffix},{sub_f}[v_sub]"
                        )
                    elif brand_lut_f is not None:
                        v_base = (
                            f"{v_in}{video_filter}[v_split];[v_split]{brand_lut_f},{sub_f}[v_sub]"
                        )
                    else:
                        v_base = f"{v_in}{video_filter}[v_split];[v_split]{sub_f}[v_sub]"
                else:
                    v_base = (
                        f"{v_in}{video_filter},{post_cinema_motion}{lut_suffix},{sub_f}[v_sub]"
                        if post_cinema_motion
                        else f"{v_in}{video_filter}{lut_suffix},{sub_f}[v_sub]"
                    )
                full_video = v_base

            v_current = "[v_sub]"
            logo_steps = ""
            if has_logo and brand_kit is not None and brand_kit.logo_path is not None:
                assert logo_input_idx is not None
                logo_x, logo_y = logo_overlay_coordinates(
                    brand_kit.logo_position, brand_kit.logo_margin
                )
                logo_prep = (
                    f"[{logo_input_idx}:v]scale={brand_kit.logo_width}:-2,format=rgba,"
                    f"colorchannelmixer=aa={brand_kit.logo_opacity:.2f}[logo];"
                )
                logo_overlay = (
                    f"{v_current}[logo]overlay={logo_x}:{logo_y}:eof_action=repeat[v_branded];"
                )
                logo_steps = f"{logo_prep}{logo_overlay}"
                v_current = "[v_branded]"

            if has_pb and brand_kit is not None:
                pb_dur_s = max(0.05, effective_duration_ms / 1000.0)
                pb_h = brand_kit.progress_bar.height_px
                pb_y = target_height - pb_h if brand_kit.progress_bar.position == "bottom" else 0
                pb_c = brand_kit.progress_bar.color
                _validate_ffmpeg_color(pb_c)
                v_pb = (
                    f"color=c={pb_c}:s={target_width}x{pb_h}:r={clip_fps:g}"
                    f":d={pb_dur_s + 1.0:.3f}[pb_bar];"
                    f"{v_current}[pb_bar]overlay=x='-W+W*min(t/{pb_dur_s:.3f},1.0)'"
                    f":y={pb_y}:eof_action=repeat[v_out]"
                )
            else:
                v_pb = f"{v_current}null[v_out]"
            outer_span_ms = (
                sum(sp.source_out_ms - sp.source_in_ms for sp in assembly_spans)
                if (has_assembly and assembly_spans is not None)
                else effective_duration_ms
            )
            outer_fades = ",".join(
                audio_cut_fade_filters(outer_span_ms, fade_in=True, fade_out=True)
            )
            speech_af = f"{af_chain},{outer_fades}" if outer_fades else af_chain

            if has_music:
                assert music_input_idx is not None
                dur_s = effective_duration_ms / 1000.0
                sc_filter = "sidechaincompress=threshold=0.03:ratio=6:attack=80:release=400"
                mix_filter = "amix=inputs=2:duration=first:dropout_transition=2:normalize=0"
                post_mix = (
                    f"{speech_af},{PRE_AAC_TRUE_PEAK_LIMITER}"
                    if speech_af
                    else PRE_AAC_TRUE_PEAK_LIMITER
                )
                a_chain = (
                    f"[{music_input_idx}:a]aloop=loop=-1:size=2e+09,atrim=0:{dur_s:.3f},"
                    f"asetpts=PTS-STARTPTS,volume={music_ducking_volume:.2f}[music_in];"
                    f"{a_in}asplit=2[dia_mix][dia_sc];"
                    f"[music_in][dia_sc]{sc_filter}[ducked_music];"
                    f"[dia_mix][ducked_music]{mix_filter}[a_mixed];"
                    f"[a_mixed]{post_mix}[a_out]"
                )
            elif has_sfx and sfx_input_idx is not None:
                dia_chain = (
                    f"aformat=channel_layouts=stereo,{speech_af}"
                    if speech_af
                    else "aformat=channel_layouts=stereo"
                )
                a_chain = (
                    f"[{sfx_input_idx}:a]aformat=channel_layouts=stereo[sfx_st];"
                    f"{a_in}{dia_chain}[dia_norm];"
                    f"[dia_norm][sfx_st]amix=inputs=2:duration=first:"
                    f"dropout_transition=0:normalize=0,"
                    f"{PRE_AAC_TRUE_PEAK_LIMITER}[a_out]"
                )
            else:
                final_speech_af = (
                    f"{speech_af},{PRE_AAC_TRUE_PEAK_LIMITER}"
                    if speech_af
                    else PRE_AAC_TRUE_PEAK_LIMITER
                )
                a_chain = f"{a_in}{final_speech_af}[a_out]"

            full_complex = f"{trim_prefix}{full_video};{logo_steps}{v_pb};{a_chain}"
            if len(full_complex) > 8_000:
                filter_script = staging.with_suffix(".filtergraph.txt")
                filter_script_content = full_complex
                stream_filter_args = [
                    "-filter_complex_script",
                    str(filter_script),
                    "-map",
                    "[v_out]",
                    "-map",
                    "[a_out]",
                ]
            else:
                stream_filter_args = [
                    "-filter_complex",
                    full_complex,
                    "-map",
                    "[v_out]",
                    "-map",
                    "[a_out]",
                ]
        else:
            v_filters = [video_filter]
            if effective_cinema_motion:
                v_filters.append(effective_cinema_motion)
            if brand_lut_f is not None:
                v_filters.append(brand_lut_f)
            v_filters.append(sub_f)
            outer_fades = ",".join(
                audio_cut_fade_filters(effective_duration_ms, fade_in=True, fade_out=True)
            )
            speech_af = f"{af_chain},{outer_fades}" if outer_fades else af_chain
            speech_af = (
                f"{speech_af},{PRE_AAC_TRUE_PEAK_LIMITER}"
                if speech_af
                else PRE_AAC_TRUE_PEAK_LIMITER
            )
            vf_chain = ",".join(v_filters)
            if len(vf_chain) > 8_000:
                filter_script = staging.with_suffix(".filtergraph.txt")
                filter_script_content = vf_chain
                stream_filter_args = [
                    "-filter_script:v",
                    str(filter_script),
                    "-af",
                    speech_af,
                ]
            else:
                stream_filter_args = [
                    "-vf",
                    vf_chain,
                    "-af",
                    speech_af,
                ]

        timeout_s = max(60.0, (duration_ms / 1000.0) * 10.0)
        if filter_script is not None and filter_script_content is not None:
            filter_script.write_text(filter_script_content, encoding="utf-8")
        try:
            if has_assembly:
                if hwdecode_args:
                    source_input_args = []
                    for tok in assembly_input_args:
                        if tok == "-i":
                            source_input_args.extend(hwdecode_args)
                        source_input_args.append(tok)
                else:
                    source_input_args = assembly_input_args
            else:
                input_cut_args = [
                    "-ss",
                    f"{clip.in_ms / 1000:.3f}",
                    "-t",
                    f"{duration_ms / 1000:.3f}",
                ]
                source_input_args = [*hwdecode_args, *input_cut_args, "-i", str(source)]
            encode_gate: AbstractContextManager[Any] = (
                encode_semaphore if encode_semaphore is not None else nullcontext()
            )
            with encode_gate:
                result = subprocess.run(
                    [
                        str(binary),
                        "-hide_banner",
                        *loglevel_args,
                        *decode_threads,
                        *source_input_args,
                        *extra_inputs,
                        *stream_filter_args,
                        "-c:v",
                        encoder.value,
                        *video_args,
                        "-pix_fmt",
                        "yuv420p",
                        *color_metadata,
                        "-c:a",
                        "aac",
                        "-b:a",
                        DELIVERY_AUDIO_BITRATE,
                        *DELIVERY_AAC_ENCODER_ARGS,
                        "-ar",
                        str(DELIVERY_AUDIO_RATE),
                        "-ac",
                        "2",
                        # The moov atom belongs at the front of a file that will be streamed.
                        # Without this it is written last, so a player must fetch the end of
                        # the file first — which for delivery is the whole point of the format.
                        "-movflags",
                        "+faststart",
                        # A second, output-side duration. The input-side `-t` above bounds what is
                        # decoded; this bounds what is written. Without it the AAC encoder pads its
                        # final frame and the 48 kHz resample rounds up, and the container comes
                        # out 38 ms long on the real fixture — inside `assert_encoded_span`'s
                        # one-frame tolerance, but 38 ms of source that no one reviewed. With it
                        # the artifact is exactly the span §8.3 says it is (4162 ms).
                        "-t",
                        f"{effective_duration_ms / 1000:.3f}",
                        "-y",
                        str(staging),
                    ],
                    capture_output=True,
                    check=False,
                    timeout=timeout_s,
                )
        except subprocess.TimeoutExpired as exc:
            raise RenderError(
                f"encode timed out after {timeout_s:.1f}s: ffmpeg did not finish in time"
            ) from exc
        if result.returncode != 0 or not staging.exists() or staging.stat().st_size == 0:
            raise RenderError(
                f"encode failed ({result.returncode}): "
                f"{result.stderr.decode('utf-8', 'replace')[-800:]}"
            )

        if use_two_pass and loudness_p1 is not None:
            stderr_text = result.stderr.decode("utf-8", "replace")
            try:
                loudness_p2 = _parse_loudnorm_stats(stderr_text, default_norm_type="linear")
            except RenderError:
                loudness_p2 = None

        # Measure before publication. A short/broken file is never visible under the delivery
        # name, even briefly. Probe video stream duration too unless probe_duration_ms was stubbed.
        measured_ms = probe_duration_ms(staging, binary)
        frame_ms = frame_duration_ms(staging, binary)
        video_measured_ms = (
            _probe_video_stream_duration_ms(staging, binary)
            if probe_duration_ms is _REAL_PROBE_DURATION_MS
            else None
        )
        video_requested_ms: int | None = None
        if video_measured_ms is not None and video_measured_ms < effective_duration_ms - frame_ms:
            # Source MP4 AAC audio can outlast its video stream by 1-2 frames at EOF;
            # cap expected video duration by the frames physically present in `source`.
            src_video_ms = _probe_video_stream_duration_ms(source, binary)
            if src_video_ms is not None:
                if has_assembly and assembly_spans is not None:
                    eof_shortfall = sum(
                        max(0, s.source_out_ms - max(s.source_in_ms, src_video_ms))
                        for s in assembly_spans
                    )
                elif has_silence and silence_plan is not None:
                    eof_shortfall = sum(
                        max(0, (clip.in_ms + iv_e) - max(clip.in_ms + iv_s, src_video_ms))
                        for iv_s, iv_e in silence_plan.retained_intervals_ms
                    )
                else:
                    eof_shortfall = max(0, clip.out_ms - max(clip.in_ms, src_video_ms))
                if 0 < eof_shortfall <= max(3 * frame_ms, 150):
                    video_requested_ms = max(0, effective_duration_ms - eof_shortfall)
        assert_encoded_span(
            measured_ms,
            effective_duration_ms,
            frame_ms,
            video_measured_ms=video_measured_ms,
            video_requested_ms=video_requested_ms,
        )

        _publish_render(staging, output)
    finally:
        staging.unlink(missing_ok=True)
        if filter_script is not None:
            filter_script.unlink(missing_ok=True)
        if sfx_wav_path is not None:
            sfx_wav_path.unlink(missing_ok=True)
        for pip_mask_p in pip_mask_paths:
            pip_mask_p.unlink(missing_ok=True)

    return RenderResult(
        clip_id=clip.clip_id,
        path=str(output),
        width=target_width,
        height=target_height,
        requested_duration_ms=effective_duration_ms,
        measured_duration_ms=measured_ms,
        # The explicit mode was validated against the crop evidence before any encode work,
        # so the artifact cannot claim speaker/face tracking without time-varying points.
        reframe=effective_reframe,
        encoder=encoder,
        captions_burned_in=burn_subtitles,
        ffmpeg_version=version,
        loudness_pass1=loudness_p1,
        loudness_pass2=loudness_p2,
        brand_kit=brand_kit,
    )
