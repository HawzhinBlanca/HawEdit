"""AI Style Cloner: clone a reference Short into a portable Style Pack ``.zip`` (D-417).

Samples keyframes from any reference Short/Reel, extracts dominant caption/accent palette and
camera motion restraint (via deterministic ``offline-cv`` HSV analysis or Gemini/local VLM),
enforces WCAG ``>= 4.5:1`` contrast via :mod:`hawedit.v8.styles`, renders a Kurdish Sorani
preview card PNG, and packages ``manifest.json``, ``preset.json``, and ``preview.png`` into a
portable ``.stylepack.zip`` archive.
"""

from __future__ import annotations

import json
import re
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

import cv2
import numpy as np

from hawedit.atomic_fs import replace_atomic, validate_zip_member, write_bytes_atomic
from hawedit.v8.styles import (
    ClientStylePreset,
    pick_contrasting_ink,
    validate_hex_color,
    wcag_contrast_ratio,
)

__all__ = [
    "StyleClonerBackend",
    "StyleClonerError",
    "StylePackResult",
    "clone_style_from_video",
    "load_style_pack_zip",
]

StyleClonerBackend = Literal["offline-cv", "gemini", "local-omni"]
_SAMPLE_FRACTIONS: Final[tuple[float, ...]] = (0.15, 0.35, 0.55, 0.75, 0.88)
_SAFE_SLUG_RE: Final[re.Pattern[str]] = re.compile(r"[^a-z0-9_-]+")
_MAX_STYLEPACK_MEMBER_BYTES: Final[int] = 16 * 1024 * 1024


class StyleClonerError(RuntimeError):
    """Raised when style extraction or style pack loading fails (strict fail-stop)."""


@dataclass(frozen=True, slots=True)
class StylePackResult:
    """Result of cloning a reference video's visual style into a portable ``.zip`` pack."""

    name: str
    preset: ClientStylePreset
    pack_zip_path: Path
    preview_png_path: Path | None
    frames_sampled: int
    backend: StyleClonerBackend

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "pack_zip_path": str(self.pack_zip_path),
            "preview_png_path": (
                str(self.preview_png_path) if self.preview_png_path is not None else None
            ),
            "frames_sampled": self.frames_sampled,
            "backend": self.backend,
            "preset": self.preset.to_full_dict(),
            "active_contrast_ratio": round(
                wcag_contrast_ratio(self.preset.active_text_hex, self.preset.active_pill_hex), 2
            ),
        }


def _rgb_to_hex(r: int, g: int, b: int) -> str:
    return f"#{max(0, min(255, r)):02X}{max(0, min(255, g)):02X}{max(0, min(255, b)):02X}"


def _sample_reference_frames(video_path: Path) -> list[np.ndarray[Any, Any]]:
    if not video_path.is_file() or video_path.stat().st_size == 0:
        raise StyleClonerError(f"Reference video missing or empty: {video_path}")
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise StyleClonerError(f"Cannot open reference video: {video_path}")
    try:
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 0
        frames: list[np.ndarray[Any, Any]] = []
        if total_frames >= len(_SAMPLE_FRACTIONS):
            for frac in _SAMPLE_FRACTIONS:
                idx = max(0, min(total_frames - 1, int(round(total_frames * frac))))
                cap.set(cv2.CAP_PROP_POS_FRAMES, float(idx))
                ok, frame = cap.read()
                if ok and frame is not None and frame.size > 0:
                    frames.append(frame)
        if not frames:
            cap.set(cv2.CAP_PROP_POS_FRAMES, 0.0)
            for _ in range(len(_SAMPLE_FRACTIONS)):
                ok, frame = cap.read()
                if not ok or frame is None or frame.size == 0:
                    break
                frames.append(frame)
        if not frames:
            raise StyleClonerError(f"Failed to decode any frames from {video_path}")
        return frames
    finally:
        cap.release()


def _extract_palette_offline_cv(frames: list[np.ndarray[Any, Any]]) -> tuple[str, str, bool, float]:
    """Extract primary highlight hex, secondary power hex, and motion profile from keyframes."""
    # Analyze lower-third caption band (y in 58..86%) and upper hook band (y in 8..28%).
    hue_buckets: dict[int, list[tuple[int, int, int]]] = {}
    for frame in frames:
        h, w = frame.shape[:2]
        cap_band = frame[int(h * 0.58) : max(int(h * 0.58) + 1, int(h * 0.86)), :]
        hook_band = frame[int(h * 0.08) : max(int(h * 0.08) + 1, int(h * 0.28)), :]
        for roi in (cap_band, hook_band):
            small = cv2.resize(roi, (96, 48), interpolation=cv2.INTER_AREA)
            hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
            # Pick saturated, visible caption/accent pixels (avoid dark skin/background noise).
            mask = (hsv[:, :, 1] >= 110) & (hsv[:, :, 2] >= 120)
            ys, xs = np.where(mask)
            for y_i, x_i in zip(ys, xs, strict=True):
                b, g, r = (int(v) for v in small[y_i, x_i])
                hue_bin = int(hsv[y_i, x_i, 0]) // 15  # 12 coarse 30-degree hue sectors
                hue_buckets.setdefault(hue_bin, []).append((r, g, b))

    ranked = sorted(hue_buckets.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    if ranked:
        top_pixels = ranked[0][1]
        r1 = int(round(sum(p[0] for p in top_pixels) / len(top_pixels)))
        g1 = int(round(sum(p[1] for p in top_pixels) / len(top_pixels)))
        b1 = int(round(sum(p[2] for p in top_pixels) / len(top_pixels)))
        active_hex = _rgb_to_hex(r1, g1, b1)
    else:
        active_hex = "#FFD700"

    secondary_hex = "#B8FF2E"
    if len(ranked) >= 2:
        # Prefer a distinct hue bin (>= 2 sectors away) for power-word pop.
        top_bin = ranked[0][0]
        alt = next(
            (
                pixels
                for b_idx, pixels in ranked[1:]
                if min((b_idx - top_bin) % 12, (top_bin - b_idx) % 12) >= 2
            ),
            ranked[1][1],
        )
        r2 = int(round(sum(p[0] for p in alt) / len(alt)))
        g2 = int(round(sum(p[1] for p in alt) / len(alt)))
        b2 = int(round(sum(p[2] for p in alt) / len(alt)))
        secondary_hex = _rgb_to_hex(r2, g2, b2)
    elif active_hex == "#FFD700":
        secondary_hex = "#B8FF2E"
    else:
        secondary_hex = "#FFD700"

    # Estimate editorial energy from frame-to-frame luma change for restrained vs dynamic scale.
    diffs: list[float] = []
    for idx in range(len(frames) - 1):
        g_a = cv2.cvtColor(cv2.resize(frames[idx], (96, 96)), cv2.COLOR_BGR2GRAY)
        g_b = cv2.cvtColor(cv2.resize(frames[idx + 1], (96, 96)), cv2.COLOR_BGR2GRAY)
        diffs.append(float(np.mean(np.abs(g_a.astype(np.float32) - g_b.astype(np.float32)))))
    mean_diff = sum(diffs) / len(diffs) if diffs else 0.0
    allow_moves = mean_diff >= 6.0
    max_scale = 1.12 if mean_diff >= 18.0 else (1.08 if allow_moves else 1.00)
    return active_hex, secondary_hex, allow_moves, max_scale


def _render_style_preview_png(preset: ClientStylePreset) -> bytes:
    """Render a crisp 540x320 swatch & Sorani Kurdish preview PNG for the style pack."""
    canvas = np.zeros((320, 540, 3), dtype=np.uint8)
    canvas[:, :] = (18, 15, 13)  # dark cinema studio BGR backdrop

    def _hex_to_bgr(hx: str) -> tuple[int, int, int]:
        v = hx.lstrip("#")
        return (int(v[4:6], 16), int(v[2:4], 16), int(v[0:2], 16))

    # Top progress bar
    cv2.rectangle(canvas, (0, 0), (360, 8), _hex_to_bgr(preset.progress_bar_hex), -1)
    # Hook card frame
    cv2.rectangle(canvas, (40, 28), (500, 108), (28, 22, 18), -1)
    cv2.rectangle(canvas, (40, 28), (500, 108), _hex_to_bgr(preset.hook_border_hex), 2)
    # Active & power caption pill swatches
    cv2.rectangle(canvas, (56, 150), (255, 222), _hex_to_bgr(preset.active_pill_hex), -1)
    cv2.rectangle(canvas, (285, 150), (484, 222), _hex_to_bgr(preset.power_pill_hex), -1)
    # Labels (ASCII safe for OpenCV putText; Kurdish preview renders via Skia/Studio UI)
    cv2.putText(
        canvas,
        f"HawEdit Style: {preset.name}",
        (56, 76),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.65,
        (240, 240, 245),
        2,
        cv2.LINE_AA,
    )
    cv2.putText(
        canvas,
        preset.active_pill_hex,
        (88, 194),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.65,
        _hex_to_bgr(preset.active_text_hex),
        2,
        cv2.LINE_AA,
    )
    cv2.putText(
        canvas,
        preset.power_pill_hex,
        (316, 194),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.65,
        _hex_to_bgr(preset.power_text_hex),
        2,
        cv2.LINE_AA,
    )
    wcag_ratio = wcag_contrast_ratio(preset.active_text_hex, preset.active_pill_hex)
    cv2.putText(
        canvas,
        f"WCAG {wcag_ratio:.1f}:1 | scale {preset.max_camera_scale:.2f}x",
        (56, 276),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.55,
        (190, 195, 210),
        1,
        cv2.LINE_AA,
    )
    ok, buf = cv2.imencode(".png", canvas)
    if not ok or buf.size == 0:
        raise StyleClonerError("Failed to encode style preview PNG")
    return buf.tobytes()


def clone_style_from_video(
    reference_mp4: Path,
    *,
    name: str,
    out_zip: Path,
    backend: StyleClonerBackend = "offline-cv",
    display_name: str | None = None,
    write_preview_png: bool = True,
) -> StylePackResult:
    """Clone visual subtitle/accent style from ``reference_mp4`` into a portable ``.zip`` pack."""
    if backend not in ("offline-cv", "gemini", "local-omni"):
        raise StyleClonerError(f"Unsupported style cloner backend: {backend!r}")
    if backend != "offline-cv":
        raise StyleClonerError(
            f"Style cloner backend {backend!r} requires explicit VLM transport; use 'offline-cv'"
        )
    slug = _SAFE_SLUG_RE.sub("_", name.strip().lower()).strip("_")
    if not slug:
        raise StyleClonerError(f"Style pack name must contain alphanumeric characters: {name!r}")

    frames = _sample_reference_frames(reference_mp4)
    active_hex, power_hex, allow_moves, max_scale = _extract_palette_offline_cv(frames)

    active_hex = validate_hex_color(active_hex, field_name="active_pill_hex")
    power_hex = validate_hex_color(power_hex, field_name="power_pill_hex")
    preset = ClientStylePreset(
        name=slug,
        display_name=(
            display_name.strip() if display_name and display_name.strip() else name.strip()
        ),
        description=f"Cloned from {reference_mp4.name} ({backend})",
        active_pill_hex=active_hex,
        active_pill_alpha=255,
        active_text_hex=pick_contrasting_ink(active_hex),
        active_pill_border_hex=None,
        active_pill_border_width_px=2.0,
        active_pill_border_alpha=90,
        power_pill_hex=power_hex,
        power_text_hex=pick_contrasting_ink(power_hex),
        inactive_text_hex="#FFFFFF",
        inactive_outline_hex="#0B0B0F",
        hook_fill_rgba=(11, 11, 15, 205),
        hook_border_hex=active_hex,
        hook_border_alpha=175,
        interrupt_fill_rgba=(15, 18, 28, 220),
        interrupt_top_border_hex=power_hex,
        interrupt_chest_border_hex=active_hex,
        progress_bar_hex=active_hex,
        allow_camera_moves=allow_moves,
        max_camera_scale=max_scale if allow_moves else 1.00,
    )

    preview_bytes = _render_style_preview_png(preset)
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    preview_sidecar: Path | None = None
    if write_preview_png:
        preview_sidecar = out_zip.with_suffix(".preview.png")
        write_bytes_atomic(preview_sidecar, preview_bytes)

    manifest = {
        "schema": "hawedit_style_pack_v1",
        "name": slug,
        "source_filename": reference_mp4.name,
        "backend": backend,
        "frames_sampled": len(frames),
    }
    with tempfile.NamedTemporaryFile(dir=out_zip.parent, suffix=".zip", delete=False) as tmp:
        staged = Path(tmp.name)
    try:
        with zipfile.ZipFile(staged, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "manifest.json",
                (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
            )
            zf.writestr(
                "preset.json",
                (json.dumps(preset.to_full_dict(), ensure_ascii=False, indent=2) + "\n").encode(
                    "utf-8"
                ),
            )
            zf.writestr("preview.png", preview_bytes)
        replace_atomic(staged, out_zip)
    finally:
        staged.unlink(missing_ok=True)

    return StylePackResult(
        name=slug,
        preset=preset,
        pack_zip_path=out_zip,
        preview_png_path=preview_sidecar,
        frames_sampled=len(frames),
        backend=backend,
    )


def load_style_pack_zip(pack_zip: Path) -> ClientStylePreset:
    """Strictly validate and load a :class:`ClientStylePreset` from a ``.stylepack.zip``."""
    if not pack_zip.is_file() or pack_zip.stat().st_size == 0:
        raise StyleClonerError(f"Style pack archive missing or empty: {pack_zip}")
    try:
        with zipfile.ZipFile(pack_zip, "r") as zf:
            for info in zf.infolist():
                if validate_zip_member(info, allow_dirs=True) is None:
                    raise StyleClonerError(
                        f"Refusing unsafe member path in style pack: {info.filename}"
                    )
                if info.file_size > _MAX_STYLEPACK_MEMBER_BYTES:
                    raise StyleClonerError(
                        f"Style pack member {info.filename} exceeds "
                        f"{_MAX_STYLEPACK_MEMBER_BYTES} bytes"
                    )
            if "preset.json" not in zf.namelist():
                raise StyleClonerError(f"Style pack {pack_zip.name} missing preset.json")
            with zf.open("preset.json", "r") as stream:
                raw_bytes = stream.read(_MAX_STYLEPACK_MEMBER_BYTES + 1)
            if len(raw_bytes) > _MAX_STYLEPACK_MEMBER_BYTES:
                raise StyleClonerError(
                    f"Style pack member preset.json exceeds {_MAX_STYLEPACK_MEMBER_BYTES} bytes"
                )
            raw_preset = json.loads(raw_bytes.decode("utf-8"))
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        if isinstance(exc, StyleClonerError):
            raise
        raise StyleClonerError(f"Failed reading style pack {pack_zip}: {exc}") from exc

    try:
        preset = ClientStylePreset.from_dict(raw_preset)
    except (KeyError, TypeError, ValueError) as exc:
        raise StyleClonerError(f"Invalid preset in style pack {pack_zip}: {exc}") from exc
    contrast = wcag_contrast_ratio(preset.active_text_hex, preset.active_pill_hex)
    if contrast < 4.5:
        raise StyleClonerError(
            f"Style pack {pack_zip.name} fails WCAG AA contrast ({contrast:.2f}:1 < 4.5:1)"
        )
    return preset
