"""HawEdit Color Harmony — Reinhard CIE-LAB 3D LUT generator & AA alpha mask cache.

Pure NumPy + stdlib PNG/atomic-fs + OpenCV keyframe sampler (zero new dependencies):
1. ``generate_reinhard_match_cube_lut``: Reinhard et al. (IEEE CG&A 2001) CIE-LAB
   luminance/color transfer with conservative blend ``alpha`` and clamped std ratios,
   emitting an Adobe ``.cube`` 3D LUT (R-fastest lattice) atomically in < 5 ms.
2. ``sample_video_rgb_keyframes``: fail-stop OpenCV keyframe/image RGB sampler.
3. ``build_ffmpeg_lut3d_filter``: Windows-safe FFmpeg ``lut3d`` filter string builder.
4. ``ensure_rounded_rect_alpha_mask_png``: cached pure-NumPy signed-distance-field
   antialiased grayscale PNG alpha mask for zero-``geq`` ``alphamerge`` PiP overlays.
"""

from __future__ import annotations

import math
import struct
import zlib
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from hawedit.atomic_fs import write_bytes_atomic, write_text_atomic
from hawedit.captions import _escape_filter_path

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

__all__ = [
    "DEFAULT_LUT_ALPHA",
    "DEFAULT_LUT_INTERP",
    "DEFAULT_LUT_SIZE",
    "DEFAULT_STD_RATIO_CLAMP",
    "VALID_LUT_INTERPS",
    "ColorHarmonyError",
    "build_ffmpeg_lut3d_filter",
    "ensure_rounded_rect_alpha_mask_png",
    "generate_reinhard_match_cube_lut",
    "sample_video_rgb_keyframes",
]

DEFAULT_LUT_SIZE: Final[int] = 17
DEFAULT_LUT_ALPHA: Final[float] = 0.45
DEFAULT_STD_RATIO_CLAMP: Final[tuple[float, float]] = (0.75, 1.35)
DEFAULT_LUT_INTERP: Final[str] = "tetrahedral"
VALID_LUT_INTERPS: Final[frozenset[str]] = frozenset(
    {"nearest", "trilinear", "tetrahedral", "prism", "pyramid"}
)

_IMAGE_EXTS: Final[frozenset[str]] = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp"})
_PNG_SIG: Final[bytes] = b"\x89PNG\r\n\x1a\n"
_MAX_SAMPLE_PIXELS_PER_FRAME: Final[int] = 1_024

# CIE D65 white point (2-degree observer) and sRGB <-> XYZ linear transforms.
_D65_XN: Final[float] = 0.95047
_D65_YN: Final[float] = 1.00000
_D65_ZN: Final[float] = 1.08883
_LAB_DELTA: Final[float] = 6.0 / 29.0
_LAB_EPSILON: Final[float] = _LAB_DELTA**3
_LAB_KAPPA: Final[float] = 1.0 / (3.0 * (_LAB_DELTA**2))
_LAB_OFFSET: Final[float] = 4.0 / 29.0


class ColorHarmonyError(RuntimeError):
    """Strict fail-stop error for LUT generation, media sampling, or alpha mask caching."""


def _normalize_rgb_samples(
    samples: Sequence[Any] | NDArray[Any], *, label: str
) -> NDArray[np.float64]:
    """Flatten RGB frame/pixel samples into a finite ``(N, 3)`` sRGB array in ``[0.0, 1.0]``."""
    import numpy as np

    if isinstance(samples, np.ndarray):
        items: list[Any] = [samples]
    else:
        items = list(samples)
    if not items:
        raise ColorHarmonyError(f"{label} must contain at least one RGB sample array")

    chunks: list[NDArray[np.float64]] = []
    for idx, raw in enumerate(items):
        arr = np.asarray(raw)
        if arr.size == 0:
            raise ColorHarmonyError(f"{label}[{idx}] is empty")
        flat: NDArray[Any]
        if arr.ndim == 3:
            if arr.shape[2] != 3:
                raise ColorHarmonyError(
                    f"{label}[{idx}] must have 3 RGB channels, got shape {arr.shape}"
                )
            h, w = int(arr.shape[0]), int(arr.shape[1])
            n_px = h * w
            if n_px > _MAX_SAMPLE_PIXELS_PER_FRAME:
                step = max(1, int(math.sqrt(n_px / float(_MAX_SAMPLE_PIXELS_PER_FRAME))))
                arr = arr[::step, ::step, :]
            flat = arr.reshape(-1, 3)
        elif arr.ndim == 2:
            if arr.shape[1] != 3:
                raise ColorHarmonyError(f"{label}[{idx}] must have shape (N, 3), got {arr.shape}")
            flat = arr
            if flat.shape[0] > _MAX_SAMPLE_PIXELS_PER_FRAME:
                step = max(1, flat.shape[0] // _MAX_SAMPLE_PIXELS_PER_FRAME)
                flat = flat[::step, :]
        else:
            raise ColorHarmonyError(
                f"{label}[{idx}] must be 2D (N, 3) or 3D (H, W, 3), got ndim={arr.ndim}"
            )

        if np.issubdtype(flat.dtype, np.integer):
            scaled = flat.astype(np.float64) / 255.0
        else:
            scaled = flat.astype(np.float64)
            if not bool(np.all(np.isfinite(scaled))):
                raise ColorHarmonyError(f"{label}[{idx}] contains non-finite values")
            if float(np.max(scaled)) > 1.0 + 1e-6:
                scaled = scaled / 255.0
        chunks.append(np.clip(scaled, 0.0, 1.0))

    return np.concatenate(chunks, axis=0)


def _srgb_to_lab(rgb: NDArray[np.float64]) -> NDArray[np.float64]:
    """Convert ``(N, 3)`` sRGB in ``[0, 1]`` to CIE L*a*b* (D65) in vectorized NumPy."""
    import numpy as np

    lin = np.where(rgb <= 0.04045, rgb / 12.92, np.power((rgb + 0.055) / 1.055, 2.4))
    r = lin[:, 0]
    g = lin[:, 1]
    b = lin[:, 2]

    x = (0.4124564 * r + 0.3575761 * g + 0.1804375 * b) / _D65_XN
    y = (0.2126729 * r + 0.7151522 * g + 0.0721750 * b) / _D65_YN
    z = (0.0193339 * r + 0.1191920 * g + 0.9503041 * b) / _D65_ZN

    def _f(t: NDArray[Any]) -> NDArray[np.float64]:
        arr = np.asarray(t, dtype=np.float64)
        return np.where(
            arr > _LAB_EPSILON, np.cbrt(np.maximum(arr, 0.0)), _LAB_KAPPA * arr + _LAB_OFFSET
        )

    fx = _f(x)
    fy = _f(y)
    fz = _f(z)

    l_star = 116.0 * fy - 16.0
    a_star = 500.0 * (fx - fy)
    b_star = 200.0 * (fy - fz)
    return np.stack((l_star, a_star, b_star), axis=-1)


def _lab_to_srgb(lab: NDArray[np.float64]) -> NDArray[np.float64]:
    """Convert ``(N, 3)`` CIE L*a*b* (D65) back to clipped ``[0, 1]`` sRGB."""
    import numpy as np

    l_star = np.clip(lab[:, 0], 0.0, 100.0)
    a_star = lab[:, 1]
    b_star = lab[:, 2]

    fy = (l_star + 16.0) / 116.0
    fx = fy + a_star / 500.0
    fz = fy - b_star / 200.0

    def _finv(f: NDArray[Any]) -> NDArray[np.float64]:
        arr = np.asarray(f, dtype=np.float64)
        return np.where(arr > _LAB_DELTA, arr * arr * arr, (arr - _LAB_OFFSET) / _LAB_KAPPA)

    x = _finv(fx) * _D65_XN
    y = _finv(fy) * _D65_YN
    z = _finv(fz) * _D65_ZN

    r_lin = 3.2404542 * x - 1.5371385 * y - 0.4985314 * z
    g_lin = -0.9692660 * x + 1.8760108 * y + 0.0415560 * z
    b_lin = 0.0556434 * x - 0.2040259 * y + 1.0572252 * z
    lin = np.clip(np.stack((r_lin, g_lin, b_lin), axis=-1), 0.0, 1.0)

    srgb = np.where(lin <= 0.0031308, 12.92 * lin, 1.055 * np.power(lin, 1.0 / 2.4) - 0.055)
    return np.clip(srgb, 0.0, 1.0)


@lru_cache(maxsize=8)
def _cached_lattice(
    lut_size: int,
) -> tuple[NDArray[np.float64], NDArray[np.float64], str]:
    """Return cached Adobe R-fastest ``(lattice_rgb, lattice_lab, row_format_str)``."""
    import numpy as np

    axis = np.linspace(0.0, 1.0, lut_size, dtype=np.float64)
    b_grid, g_grid, r_grid = np.meshgrid(axis, axis, axis, indexing="ij")
    lattice_rgb = np.stack((r_grid.ravel(), g_grid.ravel(), b_grid.ravel()), axis=-1)
    lattice_lab = _srgb_to_lab(lattice_rgb)
    row_fmt = "%.6f %.6f %.6f\n" * lattice_rgb.shape[0]
    return lattice_rgb, lattice_lab, row_fmt


def generate_reinhard_match_cube_lut(
    broll_rgb_samples: Sequence[NDArray[Any]] | NDArray[Any],
    studio_rgb_samples: Sequence[NDArray[Any]] | NDArray[Any],
    dest_cube_path: Path,
    *,
    lut_size: int = DEFAULT_LUT_SIZE,
    alpha: float = DEFAULT_LUT_ALPHA,
    std_ratio_clamp: tuple[float, float] = DEFAULT_STD_RATIO_CLAMP,
) -> Path:
    """Build an Adobe ``.cube`` 3D LUT matching B-roll color/luminance to studio keyframes.

    Implements Reinhard et al. (IEEE CG&A 2001) CIE-LAB mean/std transfer blended at
    conservative strength ``alpha`` with clamped std-deviation gain ratios so shadows and
    highlights never clip or invert. Written atomically in R-fastest Adobe ``.cube`` order.
    """
    import numpy as np

    if isinstance(lut_size, bool) or not isinstance(lut_size, int) or not (2 <= lut_size <= 65):
        raise ValueError(f"lut_size must be an int in [2, 65], got {lut_size!r}")
    if (
        isinstance(alpha, bool)
        or not isinstance(alpha, int | float)
        or not math.isfinite(alpha)
        or not (0.0 <= float(alpha) <= 1.0)
    ):
        raise ValueError(f"alpha must be finite in [0.0, 1.0], got {alpha!r}")
    if len(std_ratio_clamp) != 2:
        raise ValueError(f"std_ratio_clamp must be a (lo, hi) pair, got {std_ratio_clamp!r}")
    lo_r, hi_r = float(std_ratio_clamp[0]), float(std_ratio_clamp[1])
    if not (math.isfinite(lo_r) and math.isfinite(hi_r) and 0.0 < lo_r <= hi_r):
        raise ValueError(f"std_ratio_clamp must satisfy 0 < lo <= hi, got {std_ratio_clamp!r}")

    src_rgb = _normalize_rgb_samples(broll_rgb_samples, label="broll_rgb_samples")
    tgt_rgb = _normalize_rgb_samples(studio_rgb_samples, label="studio_rgb_samples")

    src_lab = _srgb_to_lab(src_rgb)
    tgt_lab = _srgb_to_lab(tgt_rgb)

    mu_s = np.mean(src_lab, axis=0)
    std_s = np.std(src_lab, axis=0)
    mu_t = np.mean(tgt_lab, axis=0)
    std_t = np.std(tgt_lab, axis=0)

    ratios = np.ones(3, dtype=np.float64)
    for ch in range(3):
        if float(std_s[ch]) > 1e-6:
            ratios[ch] = min(hi_r, max(lo_r, float(std_t[ch]) / float(std_s[ch])))

    # Adobe .cube 3D LUT lattice: R varies fastest, then G, then B slowest.
    lattice_rgb, lattice_lab, row_fmt = _cached_lattice(lut_size)

    alpha_f = float(alpha)
    if alpha_f == 0.0:
        out_rgb = lattice_rgb
    else:
        matched_lab = (lattice_lab - mu_s[np.newaxis, :]) * ratios[np.newaxis, :] + mu_t[
            np.newaxis, :
        ]
        blended_lab = (1.0 - alpha_f) * lattice_lab + alpha_f * matched_lab
        out_rgb = _lab_to_srgb(blended_lab)

    header = (
        'TITLE "HawEdit Reinhard LAB Match"\n'
        "DOMAIN_MIN 0.0 0.0 0.0\n"
        "DOMAIN_MAX 1.0 1.0 1.0\n"
        f"LUT_3D_SIZE {lut_size}\n"
    )
    body = row_fmt % tuple(out_rgb.ravel().tolist())
    dest = Path(dest_cube_path)
    write_text_atomic(dest, header + body)
    return dest


def sample_video_rgb_keyframes(
    video_path: Path,
    *,
    count: int = 3,
) -> list[NDArray[np.uint8]]:
    """Sample ``count`` evenly spaced RGB uint8 keyframes from a video or image (fail-stop)."""
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ValueError(f"count must be an int >= 1, got {count!r}")
    src = Path(video_path)
    if not src.is_file() or src.stat().st_size == 0:
        raise ColorHarmonyError(f"Media file missing or empty: {src}")

    import cv2
    import numpy as np

    if src.suffix.lower() in _IMAGE_EXTS:
        try:
            raw_bytes = src.read_bytes()
        except OSError as exc:
            raise ColorHarmonyError(f"Could not read image bytes: {src}: {exc}") from exc
        buf = np.frombuffer(raw_bytes, dtype=np.uint8)
        bgr = cv2.imdecode(buf, cv2.IMREAD_COLOR) if buf.size > 0 else None
        if bgr is None or bgr.size == 0:
            raise ColorHarmonyError(f"OpenCV could not decode image: {src}")
        rgb: NDArray[np.uint8] = np.asarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB), dtype=np.uint8)
        return [rgb]

    cap = cv2.VideoCapture(str(src))
    if not cap.isOpened():
        cap.release()
        raise ColorHarmonyError(f"OpenCV could not open media for keyframe sampling: {src}")

    frames: list[NDArray[np.uint8]] = []
    try:
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if total_frames > 0:
            n_samples = min(count, total_frames)
            indices = [
                min(total_frames - 1, max(0, int(round((idx + 0.5) * total_frames / n_samples))))
                for idx in range(n_samples)
            ]
            seen: set[int] = set()
            for f_idx in indices:
                if f_idx in seen:
                    continue
                seen.add(f_idx)
                cap.set(cv2.CAP_PROP_POS_FRAMES, float(f_idx))
                ok, bgr_frame = cap.read()
                if ok and bgr_frame is not None and bgr_frame.size > 0:
                    frames.append(
                        np.asarray(cv2.cvtColor(bgr_frame, cv2.COLOR_BGR2RGB), dtype=np.uint8)
                    )
        else:
            for _ in range(count):
                ok, bgr_frame = cap.read()
                if not ok or bgr_frame is None or bgr_frame.size == 0:
                    break
                frames.append(
                    np.asarray(cv2.cvtColor(bgr_frame, cv2.COLOR_BGR2RGB), dtype=np.uint8)
                )
    finally:
        cap.release()

    if not frames:
        raise ColorHarmonyError(f"Zero readable RGB keyframes extracted from media: {src}")
    return frames


def build_ffmpeg_lut3d_filter(
    cube_path: Path,
    *,
    interp: str = DEFAULT_LUT_INTERP,
) -> str:
    """Build a Windows/POSIX-safe FFmpeg ``lut3d`` filter string via ``_escape_filter_path``."""
    if not isinstance(interp, str) or interp not in VALID_LUT_INTERPS:
        raise ValueError(f"lut interp must be one of {sorted(VALID_LUT_INTERPS)}, got {interp!r}")
    raw_str = str(cube_path)
    if not raw_str or not raw_str.strip():
        raise ValueError("cube_path must be non-empty")
    return f"lut3d=file={_escape_filter_path(cube_path)}:interp={interp}"


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _encode_gray_png(gray_u8: NDArray[np.uint8], *, meta_tag: bytes) -> bytes:
    """Encode an 8-bit grayscale ``(H, W)`` uint8 array to a valid PNG using stdlib zlib."""
    import numpy as np

    h, w = int(gray_u8.shape[0]), int(gray_u8.shape[1])
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0)
    # Prepend filter byte 0 (None) to each scanline in vectorized NumPy.
    scanlines = np.empty((h, w + 1), dtype=np.uint8)
    scanlines[:, 0] = 0
    scanlines[:, 1:] = gray_u8
    compressed = zlib.compress(scanlines.tobytes(), level=6)
    return (
        _PNG_SIG
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"tEXt", meta_tag)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )


def _cached_mask_matches(dest_png: Path, width: int, height: int, meta_tag: bytes) -> bool:
    if not dest_png.is_file():
        return False
    try:
        raw = dest_png.read_bytes()
    except OSError:
        return False
    if len(raw) < 33 or not raw.startswith(_PNG_SIG):
        return False
    pos = len(_PNG_SIG)
    total_len = len(raw)
    saw_ihdr = False
    saw_meta = False
    saw_iend = False
    idat_parts: list[bytes] = []
    while pos + 12 <= total_len:
        chunk_len, chunk_type = struct.unpack(">I4s", raw[pos : pos + 8])
        data_start = pos + 8
        data_end = data_start + chunk_len
        crc_end = data_end + 4
        if crc_end > total_len:
            return False
        data = raw[data_start:data_end]
        stored_crc = struct.unpack(">I", raw[data_end:crc_end])[0]
        if (zlib.crc32(chunk_type + data) & 0xFFFFFFFF) != stored_crc:
            return False
        pos = crc_end
        if not saw_ihdr:
            if chunk_type != b"IHDR" or chunk_len != 13:
                return False
            cached_w, cached_h, bit_depth, color_type = struct.unpack(">IIBB", data[:10])
            if cached_w != width or cached_h != height or bit_depth != 8 or color_type != 0:
                return False
            saw_ihdr = True
        elif chunk_type == b"tEXt" and data == meta_tag:
            saw_meta = True
        elif chunk_type == b"IDAT":
            idat_parts.append(data)
        elif chunk_type == b"IEND":
            if chunk_len != 0 or pos != total_len:
                return False
            saw_iend = True
            break
    if not (saw_ihdr and saw_meta and saw_iend and idat_parts):
        return False
    try:
        decompressed = zlib.decompress(b"".join(idat_parts))
    except zlib.error:
        return False
    return len(decompressed) == height * (width + 1)


def ensure_rounded_rect_alpha_mask_png(
    width: int,
    height: int,
    radius: int,
    dest_png: Path,
) -> Path:
    """Generate (or reuse cached) antialiased SDF rounded-rectangle grayscale alpha mask PNG.

    Designed for Wave 2 ``render.py`` ``alphamerge`` PiP overlays so rounded corners pay zero
    per-frame FFmpeg ``geq`` CPU evaluation overhead.
    """
    import numpy as np

    for label, val, min_v in (("width", width, 2), ("height", height, 2), ("radius", radius, 0)):
        if isinstance(val, bool) or not isinstance(val, int) or val < min_v:
            raise ValueError(f"{label} must be an int >= {min_v}, got {val!r}")

    eff_r = min(radius, min(width, height) // 2)
    meta_tag = f"hawedit_mask\x00{width}x{height}_r{eff_r}".encode("ascii")
    dest = Path(dest_png)
    if _cached_mask_matches(dest, width, height, meta_tag):
        return dest

    xs = np.arange(width, dtype=np.float64)[np.newaxis, :] + 0.5
    ys = np.arange(height, dtype=np.float64)[:, np.newaxis] + 0.5
    hx = width * 0.5
    hy = height * 0.5
    rf = float(eff_r)

    qx = np.abs(xs - hx) - (hx - rf)
    qy = np.abs(ys - hy) - (hy - rf)
    outside = np.hypot(np.maximum(qx, 0.0), np.maximum(qy, 0.0))
    inside = np.minimum(np.maximum(qx, qy), 0.0)
    sdf = outside + inside - rf

    alpha_f = np.clip(0.5 - sdf, 0.0, 1.0)
    alpha_u8: NDArray[np.uint8] = np.rint(alpha_f * 255.0).astype(np.uint8)

    png_bytes = _encode_gray_png(alpha_u8, meta_tag=meta_tag)
    write_bytes_atomic(dest, png_bytes)
    return dest
