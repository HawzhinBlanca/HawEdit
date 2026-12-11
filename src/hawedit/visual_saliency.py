"""Content-aware zero-VRAM visual intelligence and unified 2D overlay solver (D-410).

Provides a strictly fail-stop, zero-GPU-VRAM visual perception and overlay-placement layer
shared across HawEdit Core (``caption_layout``) and V8 (``compiler``, ``tiktok_subs``,
``hyperframes_subs``):

1. **Optional Apache-2.0 CPU-ONNX detectors** (``onnxruntime`` ``CPUExecutionProvider`` only,
   live SHA-256 verification via ``atomic_fs.sha256_file``, zero silent fallbacks):
   - ``PpOcrDetOnnxDetector``: script-agnostic DBNet text/graphic box detection ONLY
     (``PP-OCRv5_mobile_det.onnx``). Explicitly never invokes MSA Arabic recognition, which
     silently drops Sorani Kurdish glyphs (``ڕ ڵ ۆ ێ ە پ چ ژ گ``).
   - ``RtmPoseOnnxDetector``: SimCC / heatmap upper-body & hand/wrist keypoint detector
     (``RTMPose`` / ``RTMW-m``; COCO-17 and COCO-WholeBody-133 compatible; verify training
     dataset provenance against ``D-002`` before pinning external weights).
2. **Tier 0/1 zero-dependency deterministic visual intelligence** (works with 0 external weights):
   - ``compute_landmark_reaction_energy``: YuNet 5-point facial landmark kinematics (smile
     expansion, vertical head nod, roll tilt).
   - ``detect_temporal_graphics_and_overlays``: color-agnostic temporal persistence + 2D
     structured edge/contrast detector for burned-in slides, charts, infographics, and PiP cards
     (rejects moving speakers and plain studio desks/horizontal desk seams).
3. **Unified 2D spatial-temporal overlay & card placement solver**:
   - ``solve_caption_band_layout``: safe-Y caption band solver with 1,500 ms temporal hysteresis,
     zero mid-chunk jumps, Kurdish Invariant #1 text-immutability proof, and explicit
     ``CaptionPlacement.NEEDS_REVIEW`` reporting every colliding region ID.
   - ``resolve_chunk_safe_y_centers``: shared vertical pixel safe-Y resolver with hysteresis for
     both V8 Skia (``tiktok_subs``) and HyperFrames (``hyperframes_subs``).
   - ``solve_overlay_card_placements``: unified ``VisualInterrupt`` card router (``top`` <->
     ``chest`` relocation or explicit suppression when all zones collide with faces, active hand
     gestures, graphics/slides, or dual-speaker split-screen seams).
"""

from __future__ import annotations

import hmac
import importlib
import math
import os
import re
from collections import defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal, Protocol

import cv2
import numpy as np
from numpy.typing import NDArray

from hawedit.atomic_fs import sha256_file
from hawedit.caption_layout import (
    BOTTOM_BAND_BOX,
    MID_UPPER_BAND_BOX,
    TOP_BAND_BOX,
    CaptionLayoutCue,
    CaptionLayoutError,
    CaptionLayoutPlan,
    CaptionPlacement,
)
from hawedit.captions import (
    DEFAULT_MAX_CHARS_PER_LINE,
    DEFAULT_MAX_LINE_WIDTH_PX,
    POPUP_MAX_WORDS,
    chunk_caption_events,
)
from hawedit.placement_optimizer import PLATFORM_UI_EXCLUSIONS, PlatformProfile
from hawedit.shot_plan import ProtectedContentRegion, ProtectedRegionKind
from hawedit.transcripts import Word
from hawedit.v8.face_occlusion import resolve_split_screen_caption_y
from hawedit.v8.schema import VisualInterrupt, VisualInterruptPosition

__all__ = [
    "ALLOWED_ONNX_PROVIDERS",
    "CARD_CHEST_ZONE_BOX",
    "CARD_TOP_ZONE_BOX",
    "DEFAULT_HYSTERESIS_MS",
    "DEFAULT_SAMPLE_STEP_MS",
    "LandmarkReactionSpan",
    "OverlayCardDecision",
    "PoseFrameObservation",
    "PpOcrDetOnnxDetector",
    "RtmPoseOnnxDetector",
    "TextGraphicBox",
    "VisualSaliencyError",
    "VisualSaliencyTimeline",
    "analyze_visual_saliency",
    "compute_landmark_reaction_energy",
    "detect_temporal_graphics_and_overlays",
    "project_regions_to_vertical_boxes",
    "resolve_chunk_safe_y_centers",
    "solve_caption_band_layout",
    "solve_overlay_card_placements",
    "verify_onnx_model_file",
]

ALLOWED_ONNX_PROVIDERS: Final[tuple[str, ...]] = ("CPUExecutionProvider",)
DEFAULT_HYSTERESIS_MS: Final[int] = 1_500
DEFAULT_SAMPLE_STEP_MS: Final[int] = 500

# Normalized 9:16 portrait card zones matching V8 Skia & HyperFrames overlay geometry.
CARD_TOP_ZONE_BOX: Final[tuple[float, float, float, float]] = (0.08, 0.08, 0.92, 0.24)
CARD_CHEST_ZONE_BOX: Final[tuple[float, float, float, float]] = (0.08, 0.48, 0.92, 0.64)

_IMAGENET_MEAN: Final[tuple[float, float, float]] = (0.485, 0.456, 0.406)
_IMAGENET_STD: Final[tuple[float, float, float]] = (0.229, 0.224, 0.225)
_END_CARD_DURATION_MS: Final[int] = 2_600
_CLOSEUP_FACE_SHARE: Final[float] = 0.22

ReactionKind = Literal["smile_reaction", "head_nod", "expressive_shift"]
CardAction = Literal["kept", "relocated", "suppressed"]


class VisualSaliencyError(RuntimeError):
    """Strict fail-stop error for visual saliency verification, decoding, or ONNX inference."""


class _FaceDetectionLike(Protocol):
    @property
    def at_ms(self) -> int: ...

    @property
    def track_id(self) -> int: ...

    @property
    def cx(self) -> float: ...

    @property
    def cy(self) -> float: ...

    @property
    def w(self) -> float: ...

    @property
    def h(self) -> float: ...

    @property
    def landmarks(self) -> tuple[float, ...] | None: ...


class _ChunkLike(Protocol):
    @property
    def start_ms(self) -> int: ...

    @property
    def end_ms(self) -> int: ...


class _ShotProfileLike(Protocol):
    @property
    def start_ms(self) -> int: ...

    @property
    def end_ms(self) -> int: ...

    @property
    def shot_scale(self) -> str: ...

    @property
    def safe_overlay_zone(self) -> str: ...


class _LockedCropLike(Protocol):
    @property
    def start_ms(self) -> int: ...

    @property
    def end_ms(self) -> int: ...

    @property
    def face_center_y_px(self) -> int: ...

    @property
    def face_height_px(self) -> int: ...


@dataclass(frozen=True, slots=True)
class TextGraphicBox:
    """Normalized ``[0, 1]`` bounding box returned by a script-agnostic text/graphic detector."""

    box: tuple[float, float, float, float]
    score: float

    def __post_init__(self) -> None:
        if len(self.box) != 4:
            raise ValueError(f"TextGraphicBox box must have 4 coordinates: {self.box!r}")
        if any(isinstance(c, bool) or not isinstance(c, int | float) for c in self.box):
            raise TypeError(f"TextGraphicBox coordinates must be numeric (not bool): {self.box!r}")
        if isinstance(self.score, bool) or not isinstance(self.score, int | float):
            raise TypeError(f"TextGraphicBox score must be numeric (not bool): {self.score!r}")
        x0, y0, x1, y1 = (float(c) for c in self.box)
        score_f = float(self.score)
        if not all(math.isfinite(c) for c in (x0, y0, x1, y1)):
            raise ValueError(f"TextGraphicBox coordinates must be finite: {self.box!r}")
        if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
            raise ValueError(f"Invalid normalized TextGraphicBox coordinates: {self.box!r}")
        if not math.isfinite(score_f) or not (0.0 <= score_f <= 1.0):
            raise ValueError(f"TextGraphicBox score must be in [0, 1], got {self.score!r}")


@dataclass(frozen=True, slots=True)
class PoseFrameObservation:
    """Upper-body / hand keypoint observation from CPU-ONNX RTMPose / RTMW."""

    at_ms: int
    keypoints_norm: tuple[tuple[float, float, float], ...]
    hand_boxes_norm: tuple[tuple[float, float, float, float], ...]
    gesture_energy: float
    active_gesture: bool


@dataclass(frozen=True, slots=True)
class LandmarkReactionSpan:
    """Sustained facial expression or head-motion reaction extracted from YuNet 5-pt landmarks."""

    start_ms: int
    end_ms: int
    track_id: int
    peak_energy: float
    kind: ReactionKind

    def __post_init__(self) -> None:
        if self.start_ms < 0 or self.end_ms <= self.start_ms:
            raise ValueError(f"Invalid reaction span [{self.start_ms}, {self.end_ms}] ms")
        if not math.isfinite(self.peak_energy) or not (0.0 <= self.peak_energy <= 1.0):
            raise ValueError(f"peak_energy must be in [0, 1], got {self.peak_energy!r}")


@dataclass(frozen=True, slots=True)
class VisualSaliencyTimeline:
    """Unified zero-VRAM visual saliency bundle for a clip or episode segment."""

    protected_regions: tuple[ProtectedContentRegion, ...]
    reaction_spans: tuple[LandmarkReactionSpan, ...]
    pose_observations: tuple[PoseFrameObservation, ...]
    emphasis_peaks_ms: tuple[int, ...]
    backends_used: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "backends_used": list(self.backends_used),
            "protected_regions": [r.to_dict() for r in self.protected_regions],
            "reaction_spans": [
                {
                    "start_ms": s.start_ms,
                    "end_ms": s.end_ms,
                    "track_id": s.track_id,
                    "peak_energy": round(s.peak_energy, 4),
                    "kind": s.kind,
                }
                for s in self.reaction_spans
            ],
            "emphasis_peaks_ms": list(self.emphasis_peaks_ms),
            "pose_frame_count": len(self.pose_observations),
        }


@dataclass(frozen=True, slots=True)
class OverlayCardDecision:
    """Traceable placement decision for one ``VisualInterrupt`` card."""

    original_start_ms: int
    original_end_ms: int
    original_position: VisualInterruptPosition
    final_position: VisualInterruptPosition | None
    action: CardAction
    reason: str
    colliding_regions: tuple[str, ...] = ()


def _boxes_intersect(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    *,
    pad: float = 0.0,
) -> bool:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    return not (ax1 + pad <= bx0 or bx1 + pad <= ax0 or ay1 + pad <= by0 or by1 + pad <= ay0)


def _box_iou(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> float:
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    denom = area_a + area_b - inter
    return inter / denom if denom > 0.0 else 0.0


def _box_containment(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> float:
    """Return ``intersection / min(area(a), area(b))`` to catch wider bands enclosing a face."""
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    denom = min(area_a, area_b)
    return inter / denom if denom > 0.0 else 0.0


def _coalesce_boxes(
    samples: Sequence[tuple[int, int, tuple[float, float, float, float]]],
    *,
    kind: ProtectedRegionKind,
    prefix: str,
    description: str,
    max_gap_ms: int = 1_200,
    iou_merge_thresh: float = 0.25,
) -> tuple[ProtectedContentRegion, ...]:
    """Merge temporally adjacent spatially overlapping box observations into timed regions."""
    if not samples:
        return ()
    ordered = sorted(samples, key=lambda item: (item[0], item[2][1], item[2][0]))
    clusters: list[list[Any]] = []  # [s_ms, e_ms, box]
    for s_ms, e_ms, box in ordered:
        if e_ms <= s_ms:
            continue
        merged = False
        for cl in clusters:
            cl_e = int(cl[1])
            cl_box: tuple[float, float, float, float] = cl[2]
            if s_ms <= cl_e + max_gap_ms and (
                _box_iou(cl_box, box) >= iou_merge_thresh
                or _boxes_intersect(cl_box, box, pad=0.015)
            ):
                cl[1] = max(cl_e, e_ms)
                cl[2] = (
                    min(cl_box[0], box[0]),
                    min(cl_box[1], box[1]),
                    max(cl_box[2], box[2]),
                    max(cl_box[3], box[3]),
                )
                merged = True
                break
        if not merged:
            clusters.append([s_ms, e_ms, box])
    return tuple(
        ProtectedContentRegion(
            region_id=f"{prefix}_{idx:02d}",
            kind=kind,
            box=cl[2],
            description=description,
            start_ms=int(cl[0]),
            end_ms=int(cl[1]),
        )
        for idx, cl in enumerate(clusters)
    )


def verify_onnx_model_file(
    model_path: Path,
    *,
    expected_sha256: str | None = None,
) -> tuple[Path, str]:
    """Verify an ONNX model path exists, is non-empty, and matches ``expected_sha256``.

    Strict fail-stop: never silently proceeds on missing, empty, unreadable, or tampered files.
    """
    if not isinstance(model_path, Path):
        raise TypeError(f"model_path must be a Path, got {type(model_path).__name__}")
    resolved = model_path.resolve()
    if not resolved.is_file():
        raise VisualSaliencyError(f"ONNX model file not found: {resolved}")
    size_bytes = resolved.stat().st_size
    if size_bytes <= 0:
        raise VisualSaliencyError(f"ONNX model file is empty (0 bytes): {resolved}")
    actual_sha = sha256_file(resolved)
    if expected_sha256 is not None:
        if not isinstance(expected_sha256, str):
            raise TypeError(
                f"expected_sha256 must be a str or None, got {type(expected_sha256).__name__}"
            )
        norm = expected_sha256.strip().lower()
        if len(norm) != 64 or any(c not in "0123456789abcdef" for c in norm):
            raise ValueError(
                f"expected_sha256 must be a 64-char lowercase hex digest, got {expected_sha256!r}"
            )
        if not hmac.compare_digest(actual_sha, norm):
            raise VisualSaliencyError(
                f"ONNX SHA-256 mismatch for {resolved.name}: "
                f"expected {norm[:12]}..., got {actual_sha[:12]}..."
            )
    return resolved, actual_sha


def _create_cpu_onnx_session(
    model_path: Path,
    *,
    expected_sha256: str | None = None,
    intra_op_threads: int | None = None,
) -> tuple[Any, Path, str]:
    """Create a strictly CPU-only ``onnxruntime.InferenceSession`` (0 MiB GPU VRAM)."""
    resolved, actual_sha = verify_onnx_model_file(model_path, expected_sha256=expected_sha256)
    try:
        ort = importlib.import_module("onnxruntime")
    except ImportError as exc:
        raise VisualSaliencyError(
            f"onnxruntime is required for CPU-ONNX visual saliency ({resolved.name}): {exc}"
        ) from exc

    threads = (
        intra_op_threads
        if intra_op_threads is not None and intra_op_threads >= 1
        else min(4, max(1, os.cpu_count() or 2))
    )
    try:
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = int(threads)
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        session = ort.InferenceSession(
            str(resolved),
            sess_options=opts,
            providers=list(ALLOWED_ONNX_PROVIDERS),
        )
    except Exception as exc:
        raise VisualSaliencyError(f"Failed to load CPU-ONNX model {resolved.name}: {exc}") from exc

    active_providers = tuple(session.get_providers())
    if active_providers != ALLOWED_ONNX_PROVIDERS:
        raise VisualSaliencyError(
            f"Strict CPU-only ONNX execution required for {resolved.name}; "
            f"active={active_providers!r}"
        )
    return session, resolved, actual_sha


def _extract_focus_point(pt: Any) -> tuple[int, int]:
    """Extract ``(at_ms, center_x)`` from ``FocusPoint``, legacy duck object, or 2-tuple."""
    if hasattr(pt, "at_ms") and hasattr(pt, "center_x"):
        return int(pt.at_ms), int(pt.center_x)
    if hasattr(pt, "t_ms") and hasattr(pt, "x_px"):
        return int(pt.t_ms), int(pt.x_px)
    if isinstance(pt, tuple | list) and len(pt) == 2:
        return int(pt[0]), int(pt[1])
    raise TypeError(
        f"Unsupported focus point entry {pt!r}; expected FocusPoint(at_ms, center_x) or (ms, x)"
    )


_PTS_EPS_MS: Final[float] = 1e-3


def _iter_seek_sampled_frames(
    cap: Any,
    timestamps: Sequence[int],
    *,
    unique_frames: bool = False,
) -> Iterator[tuple[int, NDArray[np.uint8]]]:
    """Yield ``(t_ms, frame_bgr)`` via per-tick ``CAP_PROP_POS_MSEC`` seeking."""
    last_yielded_pts_ms: float | None = None
    prev_frame: NDArray[np.uint8] | None = None
    for t_ms in timestamps:
        cap.set(cv2.CAP_PROP_POS_MSEC, float(t_ms))
        ok, frame = cap.read()
        if not ok or frame is None:
            continue
        frame_u8: NDArray[np.uint8] = frame.astype(np.uint8, copy=False)
        if unique_frames:
            frame_pts = float(cap.get(cv2.CAP_PROP_POS_MSEC))
            if (
                last_yielded_pts_ms is not None
                and math.isfinite(frame_pts)
                and abs(frame_pts - last_yielded_pts_ms) <= _PTS_EPS_MS
                and prev_frame is not None
                and np.array_equal(frame_u8, prev_frame)
            ):
                continue
            last_yielded_pts_ms = frame_pts if math.isfinite(frame_pts) else None
            prev_frame = frame_u8
        yield t_ms, frame_u8


def _seek_cap_to_or_before_pts(
    cap: Any,
    target_ms: float,
    tol_ms: float,
    backoff_step_tol_ms: float,
) -> tuple[bool, float | None]:
    """Seek ``cap`` to ``target_ms``, backing off on VFR overshoot past ``target_ms + tol_ms``."""
    cap.set(cv2.CAP_PROP_POS_MSEC, target_ms)
    if not cap.grab():
        return False, None
    landed_pts = float(cap.get(cv2.CAP_PROP_POS_MSEC))
    if math.isfinite(landed_pts) and landed_pts > target_ms + tol_ms:
        seek_ms = target_ms
        prev_landed = landed_pts
        for attempt in range(8):
            overshoot = landed_pts - target_ms
            step_back = max(overshoot, 1_000.0 * float(1 << attempt))
            if attempt > 0 and landed_pts >= prev_landed - backoff_step_tol_ms:
                seek_ms = min(seek_ms * 0.5, max(0.0, seek_ms - step_back))
            else:
                seek_ms = max(0.0, seek_ms - step_back)
            if seek_ms <= 0.0:
                cap.set(cv2.CAP_PROP_POS_FRAMES, 0.0)
            else:
                cap.set(cv2.CAP_PROP_POS_MSEC, seek_ms)
            if not cap.grab():
                return False, None
            prev_landed = landed_pts
            landed_pts = float(cap.get(cv2.CAP_PROP_POS_MSEC))
            if not math.isfinite(landed_pts) or landed_pts <= target_ms + tol_ms or seek_ms <= 0.0:
                break
        if math.isfinite(landed_pts) and landed_pts > target_ms + tol_ms and seek_ms > 0.0:
            cap.set(cv2.CAP_PROP_POS_FRAMES, 0.0)
            if not cap.grab():
                return False, None
            landed_pts = float(cap.get(cv2.CAP_PROP_POS_MSEC))
    return True, (landed_pts if math.isfinite(landed_pts) else None)


def _iter_sampled_video_frames(
    cap: Any,
    clip_in_ms: int,
    clip_out_ms: int,
    step_ms: int,
    *,
    unique_frames: bool = False,
) -> Iterator[tuple[int, NDArray[np.uint8]]]:
    """Yield ``(t_ms, frame_bgr)`` via PTS-driven sequential ``grab()`` on >= 8 fps streams.

    Avoids O(N * GOP) keyframe re-decodes on long-GOP 4K/1440p broadcast files while tracking real
    demuxer ``CAP_PROP_POS_MSEC`` timestamps so both CFR sub-frame steps (``step_ms < 1000/fps``)
    and VFR streams stay drift-free without truncating clip tails or creating phase dead zones.
    Pass ``unique_frames=True`` for temporal-diff detectors so identical physical frames are never
    yielded consecutively even when ``step_ms`` is shorter than the local VFR frame period.
    """
    timestamps = list(range(clip_in_ms, clip_out_ms, step_ms))
    stream_fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
    use_sequential = (
        math.isfinite(stream_fps)
        and stream_fps >= 8.0
        and step_ms <= 5_000
        and hasattr(cap, "grab")
        and hasattr(cap, "retrieve")
    )
    if not use_sequential:
        yield from _iter_seek_sampled_frames(cap, timestamps, unique_frames=unique_frames)
        return

    cur_pts_ms: float | None = None
    prev_pts_ms: float | None = None
    cur_frame: NDArray[np.uint8] | None = None
    prev_frame: NDArray[np.uint8] | None = None
    last_yielded_pts_ms: float | None = None
    stalled_grabs = 0
    # Half a container frame period (<= 62.5 ms since stream_fps >= 8.0).
    default_tol_ms = 500.0 / stream_fps
    max_tol_ms = max(default_tol_ms, 0.5 * float(step_ms))

    # Guard against VFR seek overshoot: OpenCV's FFmpeg backend estimates seek position from
    # average container FPS and can land >1 s past clip_in_ms on VFR MP4s, causing repeated
    # identical frames if we do not back off to <= clip_in_ms before grabbing forward.
    if clip_in_ms > 0:
        ok_seek, landed_pts = _seek_cap_to_or_before_pts(
            cap,
            float(clip_in_ms),
            default_tol_ms + _PTS_EPS_MS,
            default_tol_ms,
        )
        if not ok_seek:
            return
        if landed_pts is not None:
            cur_pts_ms = landed_pts
        else:
            cap.set(cv2.CAP_PROP_POS_MSEC, float(clip_in_ms))
    else:
        cap.set(cv2.CAP_PROP_POS_MSEC, 0.0)

    for idx, t_ms in enumerate(timestamps):
        tol_ms = (
            min(max_tol_ms, max(4.0, 0.5 * (cur_pts_ms - prev_pts_ms)))
            if cur_pts_ms is not None and prev_pts_ms is not None and cur_pts_ms > prev_pts_ms
            else default_tol_ms
        )
        eof = False
        pts_broken = False
        # Half-open nearest-tick interval (t_ms - tol_ms + eps, t_ms + max_tol_ms + eps]
        # partitions the timeline disjointly when max_tol_ms == 0.5 * step_ms, while _PTS_EPS_MS
        # defeats IEEE-754 float64 ULP rounding on CFR timebases (e.g. 25 fps t % 40 == 20).
        while cur_pts_ms is None or cur_pts_ms <= float(t_ms) - tol_ms + _PTS_EPS_MS:
            if not cap.grab():
                eof = True
                break
            next_pts = float(cap.get(cv2.CAP_PROP_POS_MSEC))
            if not math.isfinite(next_pts) or (cur_pts_ms is not None and next_pts <= cur_pts_ms):
                stalled_grabs += 1
                if stalled_grabs >= 3:
                    pts_broken = True
                    break
            else:
                stalled_grabs = 0
                prev_pts_ms = cur_pts_ms
                prev_frame = cur_frame
                cur_pts_ms = next_pts
                cur_frame = None
                if prev_pts_ms is not None and cur_pts_ms > prev_pts_ms:
                    tol_ms = min(max_tol_ms, max(4.0, 0.5 * (cur_pts_ms - prev_pts_ms)))
        if pts_broken:
            yield from _iter_seek_sampled_frames(cap, timestamps[idx:], unique_frames=unique_frames)
            return
        if eof:
            break
        # Pre-stream guard (prev_pts_ms is None) uses strict default_tol_ms so non-zero-start
        # streams never emit early; mid-stream allows up to max_tol_ms + _PTS_EPS_MS.
        future_tol_ms = (max_tol_ms if prev_pts_ms is not None else default_tol_ms) + _PTS_EPS_MS
        # On tick 0 of a slow-VFR segment, initial tol_ms == default_tol_ms can advance past an
        # in-window prev_pts_ms onto a farther cur_pts_ms (> t_ms + tol_ms), starving tick 1.
        bootstrap_overshoot = (
            last_yielded_pts_ms is None
            and prev_pts_ms is not None
            and cur_pts_ms is not None
            and tol_ms > default_tol_ms + _PTS_EPS_MS
            and cur_pts_ms >= float(t_ms) + tol_ms - _PTS_EPS_MS
            and prev_pts_ms >= float(t_ms) - tol_ms - _PTS_EPS_MS
        )
        if cur_pts_ms is not None and (
            cur_pts_ms > float(t_ms) + future_tol_ms or bootstrap_overshoot
        ):
            # Fast->slow VFR cliff or VFR muxer jitter (up to +25% period jitter, e.g. 520/480 ms
            # or +-1 ms): if cur_pts_ms > t_ms + 0.5*step_ms, any unyielded prev_pts_ms within
            # 0.75*step_ms is recovered once (0 dupes, 0 dead zones, 0 overhead on CFR).
            orphan_tol_ms = max(max_tol_ms, 0.75 * float(step_ms)) + _PTS_EPS_MS
            if (
                prev_pts_ms is not None
                and float(t_ms) - orphan_tol_ms
                <= prev_pts_ms
                <= float(t_ms) + max_tol_ms + _PTS_EPS_MS
                and (last_yielded_pts_ms is None or prev_pts_ms > last_yielded_pts_ms + _PTS_EPS_MS)
            ):
                if prev_frame is not None:
                    last_yielded_pts_ms = prev_pts_ms
                    yield t_ms, prev_frame
                    continue
                target_prev = prev_pts_ms
                ok_rec, rec_pts = _seek_cap_to_or_before_pts(
                    cap, target_prev, _PTS_EPS_MS, default_tol_ms
                )
                if not ok_rec:
                    break
                if rec_pts is None:
                    cur_pts_ms = None
                    prev_pts_ms = None
                    cur_frame = None
                    prev_frame = None
                    cap.set(cv2.CAP_PROP_POS_MSEC, float(t_ms))
                    continue
                rec_prev: float | None = None
                rec_stalls = 0
                while rec_pts < target_prev - _PTS_EPS_MS:
                    if not cap.grab():
                        eof = True
                        break
                    nxt = float(cap.get(cv2.CAP_PROP_POS_MSEC))
                    if not math.isfinite(nxt) or nxt <= rec_pts:
                        rec_stalls += 1
                        if rec_stalls >= 3:
                            break
                    else:
                        rec_stalls = 0
                        rec_prev = rec_pts
                        rec_pts = nxt
                if eof:
                    break
                prev_pts_ms = rec_prev
                cur_pts_ms = rec_pts
                prev_frame = None
                cur_frame = None
                if not (
                    float(t_ms) - orphan_tol_ms
                    <= cur_pts_ms
                    <= float(t_ms) + max_tol_ms + _PTS_EPS_MS
                ):
                    continue
            elif cur_pts_ms > float(t_ms) + future_tol_ms:
                continue
        if (
            unique_frames
            and cur_pts_ms is not None
            and last_yielded_pts_ms is not None
            and abs(cur_pts_ms - last_yielded_pts_ms) <= _PTS_EPS_MS
        ):
            continue
        if cur_frame is None:
            ok, raw_frame = cap.retrieve()
            if not ok or raw_frame is None:
                break
            cur_frame = raw_frame.astype(np.uint8, copy=False)
        last_yielded_pts_ms = cur_pts_ms
        yield t_ms, cur_frame


def _crop_frame_if_needed(
    frame_bgr: NDArray[np.uint8],
    *,
    t_ms: int,
    source_dimensions: tuple[int, int] | None,
    focus_points: Sequence[Any],
    crop_windows: Sequence[tuple[int, int, int, int, int, int]] = (),
) -> NDArray[np.uint8]:
    """Apply exact 9:16 crop (full X+Y ``crop_windows`` when given, else horizontal focus crop)."""
    if source_dimensions is None:
        return frame_bgr
    src_w, src_h = source_dimensions
    fh, fw = frame_bgr.shape[:2]
    if src_w <= 0 or src_h <= 0 or fw <= 0 or fh <= 0:
        return frame_bgr
    if crop_windows:
        win = next((w for w in crop_windows if w[0] <= t_ms < w[1]), None)
        if win is None:
            win = min(crop_windows, key=lambda w: min(abs(t_ms - w[0]), abs(t_ms - w[1])))
        _, _, wx, wy, ww, wh = win
        if ww > 0 and wh > 0:
            sx = fw / float(src_w)
            sy = fh / float(src_h)
            cw = max(2, min(fw, int(round(ww * sx))))
            ch = max(2, min(fh, int(round(wh * sy))))
            x0 = max(0, min(fw - cw, int(round(wx * sx))))
            y0 = max(0, min(fh - ch, int(round(wy * sy))))
            exact: NDArray[np.uint8] = frame_bgr[y0 : y0 + ch, x0 : x0 + cw]
            return exact
    crop_w = min(fw, max(2, int(round(fh * 9.0 / 16.0))))
    if crop_w >= fw:
        return frame_bgr
    fx_px = fw // 2
    if focus_points:
        parsed_pts = [_extract_focus_point(p) for p in focus_points]
        _, best_x = min(parsed_pts, key=lambda pair: abs(pair[0] - t_ms))
        fx_px = int(round(best_x * (fw / float(src_w))))
    x0 = max(0, min(fw - crop_w, fx_px - crop_w // 2))
    cropped: NDArray[np.uint8] = frame_bgr[:, x0 : x0 + crop_w]
    return cropped


def _static_hw_from_onnx_shape(shape: Sequence[Any]) -> tuple[int, int] | None:
    """Return static ``(H, W)`` if ONNX NCHW input declares concrete positive spatial dims."""
    if len(shape) != 4:
        return None
    h_dim, w_dim = shape[2], shape[3]
    if isinstance(h_dim, int) and isinstance(w_dim, int) and h_dim > 0 and w_dim > 0:
        return int(h_dim), int(w_dim)
    return None


def _sigmoid_if_unbounded(arr: NDArray[np.float32]) -> NDArray[np.float32]:
    """Apply sigmoid only when model outputs clear raw logits outside ``[-0.25, 1.25]``."""
    lo = float(arr.min())
    hi = float(arr.max())
    if lo < -0.25 or hi > 1.25:
        clipped = np.clip(arr, -40.0, 40.0)
        out: NDArray[np.float32] = (1.0 / (1.0 + np.exp(-clipped))).astype(np.float32)
        return out
    return np.clip(arr, 0.0, 1.0).astype(np.float32)


class PpOcrDetOnnxDetector:
    """Apache-2.0 CPU-ONNX DBNet text/graphic box detector (e.g. ``PP-OCRv5_mobile_det.onnx``).

    Detection ONLY (script-agnostic boxes) — never runs MSA Arabic text recognition, which drops
    Sorani Kurdish characters (``ڕ ڵ ۆ ێ ە پ چ ژ گ``).
    """

    def __init__(
        self,
        model_path: Path,
        *,
        expected_sha256: str | None = None,
        max_side_len: int = 640,
        bin_thresh: float = 0.30,
        box_thresh: float = 0.55,
        unclip_pad: float = 0.012,
        min_width_frac: float = 0.03,
        min_height_frac: float = 0.015,
    ) -> None:
        if max_side_len < 32:
            raise ValueError(f"max_side_len must be >= 32, got {max_side_len}")
        if not (0.0 < bin_thresh < 1.0) or not (0.0 < box_thresh <= 1.0):
            raise ValueError("bin_thresh must be in (0, 1) and box_thresh in (0, 1]")
        session, resolved, actual_sha = _create_cpu_onnx_session(
            model_path, expected_sha256=expected_sha256
        )
        inputs = session.get_inputs()
        if not inputs:
            raise VisualSaliencyError(f"ONNX detector {resolved.name} declares zero inputs")
        in_shape = inputs[0].shape
        if len(in_shape) != 4:
            raise VisualSaliencyError(
                f"PP-OCRv5 det ONNX expects 4D NCHW input, got shape {in_shape!r}"
            )
        ch_dim = in_shape[1]
        if isinstance(ch_dim, int) and ch_dim != 3:
            raise VisualSaliencyError(f"PP-OCRv5 det ONNX expects 3 input channels, got {ch_dim}")
        self._session = session
        self._input_name: str = str(inputs[0].name)
        self._static_hw = _static_hw_from_onnx_shape(in_shape)
        self.model_path = resolved
        self.model_sha256 = actual_sha
        self._max_side_len = int(max_side_len)
        self._bin_thresh = float(bin_thresh)
        self._box_thresh = float(box_thresh)
        self._unclip_pad = float(unclip_pad)
        self._min_width_frac = float(min_width_frac)
        self._min_height_frac = float(min_height_frac)

    def _preprocess(self, frame_bgr: NDArray[np.uint8]) -> NDArray[np.float32]:
        if frame_bgr.ndim != 3 or frame_bgr.shape[2] != 3 or frame_bgr.size == 0:
            raise VisualSaliencyError(
                f"Expected non-empty HxWx3 BGR frame, got shape {frame_bgr.shape!r}"
            )
        fh, fw = frame_bgr.shape[:2]
        if self._static_hw is not None:
            th, tw = self._static_hw
        else:
            scale = min(1.0, self._max_side_len / float(max(fh, fw)))
            th = max(32, int(round((fh * scale) / 32.0)) * 32)
            tw = max(32, int(round((fw * scale) / 32.0)) * 32)
        resized = cv2.resize(frame_bgr, (tw, th), interpolation=cv2.INTER_LINEAR)
        rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
        mean = np.array(_IMAGENET_MEAN, dtype=np.float32)
        std = np.array(_IMAGENET_STD, dtype=np.float32)
        norm = (rgb - mean) / std
        nchw: NDArray[np.float32] = np.transpose(norm, (2, 0, 1))[np.newaxis, ...].astype(
            np.float32
        )
        return nchw

    def detect_frame(self, frame_bgr: NDArray[np.uint8]) -> tuple[TextGraphicBox, ...]:
        """Run CPU-ONNX DBNet detection on a single BGR frame."""
        tensor = self._preprocess(frame_bgr)
        try:
            outputs = self._session.run(None, {self._input_name: tensor})
        except Exception as exc:
            raise VisualSaliencyError(
                f"PP-OCRv5 det ONNX inference failed on {self.model_path.name}: {exc}"
            ) from exc
        if not outputs:
            raise VisualSaliencyError(
                f"PP-OCRv5 det ONNX returned zero output tensors ({self.model_path.name})"
            )
        try:
            raw = np.asarray(outputs[0], dtype=np.float32)
        except (TypeError, ValueError) as exc:
            raise VisualSaliencyError(
                f"PP-OCRv5 det ONNX produced non-numeric output ({self.model_path.name}): {exc}"
            ) from exc
        if raw.size == 0 or not bool(np.isfinite(raw).all()):
            raise VisualSaliencyError(
                f"PP-OCRv5 det ONNX produced empty or non-finite output ({self.model_path.name})"
            )
        if raw.ndim == 4 and raw.shape[0] == 1 and raw.shape[1] >= 1:
            prob_map = raw[0, 0]
        elif raw.ndim == 3 and raw.shape[0] == 1:
            prob_map = raw[0]
        elif raw.ndim == 2:
            prob_map = raw
        else:
            raise VisualSaliencyError(
                f"Unexpected PP-OCRv5 det output shape {raw.shape!r} ({self.model_path.name})"
            )
        prob = _sigmoid_if_unbounded(prob_map)
        mh, mw = prob.shape
        if mh <= 0 or mw <= 0:
            raise VisualSaliencyError(f"Degenerate probability map shape {prob.shape!r}")
        mask = (prob >= self._bin_thresh).astype(np.uint8) * 255
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        boxes: list[TextGraphicBox] = []
        for cnt in contours:
            bx, by, bw, bh = cv2.boundingRect(cnt)
            if bw <= 0 or bh <= 0:
                continue
            roi = prob[by : by + bh, bx : bx + bw]
            score = float(roi.mean()) if roi.size > 0 else 0.0
            if score < self._box_thresh:
                continue
            x0 = max(0.0, bx / float(mw) - self._unclip_pad)
            y0 = max(0.0, by / float(mh) - self._unclip_pad)
            x1 = min(1.0, (bx + bw) / float(mw) + self._unclip_pad)
            y1 = min(1.0, (by + bh) / float(mh) + self._unclip_pad)
            if (x1 - x0) < self._min_width_frac or (y1 - y0) < self._min_height_frac:
                continue
            boxes.append(TextGraphicBox(box=(x0, y0, x1, y1), score=min(1.0, max(0.0, score))))
        boxes.sort(key=lambda b: (b.box[1], b.box[0], b.box[3], b.box[2]))
        return tuple(boxes)

    def detect_video_regions(
        self,
        video_path: Path,
        clip_in_ms: int,
        clip_out_ms: int,
        *,
        sample_step_ms: int = DEFAULT_SAMPLE_STEP_MS,
        source_dimensions: tuple[int, int] | None = None,
        focus_points: Sequence[Any] = (),
        crop_windows: Sequence[tuple[int, int, int, int, int, int]] = (),
    ) -> tuple[ProtectedContentRegion, ...]:
        """Sample video frames at ``sample_step_ms`` and emit coalesced on-screen text regions."""
        if not video_path.is_file():
            raise VisualSaliencyError(f"Video file not found: {video_path}")
        if clip_in_ms < 0:
            raise ValueError(f"clip_in_ms ({clip_in_ms}) must be >= 0")
        if clip_out_ms <= clip_in_ms:
            raise ValueError(f"clip_out_ms ({clip_out_ms}) must be > clip_in_ms ({clip_in_ms})")
        if sample_step_ms < 100:
            raise ValueError(f"sample_step_ms ({sample_step_ms}) must be >= 100")

        cap = cv2.VideoCapture(str(video_path))
        if not cap.isOpened():
            raise VisualSaliencyError(f"OpenCV could not open video: {video_path}")
        raw_hits: list[tuple[int, int, tuple[float, float, float, float]]] = []
        decoded = 0
        try:
            for t_ms, frame in _iter_sampled_video_frames(
                cap, clip_in_ms, clip_out_ms, sample_step_ms
            ):
                decoded += 1
                cropped = _crop_frame_if_needed(
                    frame,
                    t_ms=t_ms,
                    source_dimensions=source_dimensions,
                    focus_points=focus_points,
                    crop_windows=crop_windows,
                )
                t_rel = t_ms - clip_in_ms
                t_end = min(clip_out_ms - clip_in_ms, t_rel + sample_step_ms)
                for hit in self.detect_frame(cropped):
                    raw_hits.append((t_rel, t_end, hit.box))
        finally:
            cap.release()

        if decoded == 0:
            raise VisualSaliencyError(
                f"Decoded zero frames from {video_path} across [{clip_in_ms}, {clip_out_ms}] ms"
            )
        return _coalesce_boxes(
            raw_hits,
            kind=ProtectedRegionKind.SOURCE_ON_SCREEN_TEXT,
            prefix="onnx_text",
            description="CPU-ONNX script-agnostic burned-in text/graphic region",
        )


class RtmPoseOnnxDetector:
    """CPU-ONNX upper-body & hand/wrist pose detector (RTMPose / RTMW SimCC or heatmap).

    Supports COCO-17 (wrists ``9, 10``) and COCO-WholeBody-133 (wrists ``9, 10`` + left hand
    ``91..111`` + right hand ``112..132``). Verify training-dataset licensing against ``D-002``
    before pinning external pre-trained weights in production.
    """

    def __init__(
        self,
        model_path: Path,
        *,
        expected_sha256: str | None = None,
        keypoint_thresh: float = 0.35,
        gesture_energy_thresh: float = 0.18,
    ) -> None:
        if not (0.0 < keypoint_thresh <= 1.0):
            raise ValueError(f"keypoint_thresh must be in (0, 1], got {keypoint_thresh!r}")
        if not (0.0 < gesture_energy_thresh <= 1.0):
            raise ValueError(
                f"gesture_energy_thresh must be in (0, 1], got {gesture_energy_thresh!r}"
            )
        session, resolved, actual_sha = _create_cpu_onnx_session(
            model_path, expected_sha256=expected_sha256
        )
        inputs = session.get_inputs()
        if not inputs:
            raise VisualSaliencyError(f"Pose ONNX {resolved.name} declares zero inputs")
        in_shape = inputs[0].shape
        if len(in_shape) != 4:
            raise VisualSaliencyError(f"RTMPose ONNX expects 4D NCHW input, got shape {in_shape!r}")
        ch_dim = in_shape[1]
        if isinstance(ch_dim, int) and ch_dim != 3:
            raise VisualSaliencyError(f"RTMPose ONNX expects 3 input channels, got {ch_dim}")
        self._session = session
        self._input_name: str = str(inputs[0].name)
        self._input_hw: tuple[int, int] = _static_hw_from_onnx_shape(in_shape) or (256, 192)
        self.model_path = resolved
        self.model_sha256 = actual_sha
        self._keypoint_thresh = float(keypoint_thresh)
        self._gesture_energy_thresh = float(gesture_energy_thresh)

    def _preprocess(self, frame_bgr: NDArray[np.uint8]) -> NDArray[np.float32]:
        if frame_bgr.ndim != 3 or frame_bgr.shape[2] != 3 or frame_bgr.size == 0:
            raise VisualSaliencyError(
                f"Expected non-empty HxWx3 BGR frame, got shape {frame_bgr.shape!r}"
            )
        in_h, in_w = self._input_hw
        resized = cv2.resize(frame_bgr, (in_w, in_h), interpolation=cv2.INTER_LINEAR)
        rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
        mean = np.array(_IMAGENET_MEAN, dtype=np.float32)
        std = np.array(_IMAGENET_STD, dtype=np.float32)
        norm = (rgb - mean) / std
        nchw: NDArray[np.float32] = np.transpose(norm, (2, 0, 1))[np.newaxis, ...].astype(
            np.float32
        )
        return nchw

    @staticmethod
    def _decode_scores(peaks: NDArray[np.float32]) -> NDArray[np.float32]:
        lo = float(peaks.min())
        hi = float(peaks.max())
        if lo < -0.01 or hi > 1.01:
            # Gate non-positive raw SimCC/heatmap logits to 0 so occluded keypoints never activate.
            pos = np.maximum(peaks, 0.0)
            out: NDArray[np.float32] = np.where(peaks <= 0.0, 0.0, np.tanh(pos / 2.5)).astype(
                np.float32
            )
            return out
        return np.clip(peaks, 0.0, 1.0).astype(np.float32)

    def _extract_hand_boxes(
        self, keypoints: Sequence[tuple[float, float, float]]
    ) -> tuple[tuple[float, float, float, float], ...]:
        boxes: list[tuple[float, float, float, float]] = []
        n_kpts = len(keypoints)
        if n_kpts >= 133:
            for start_i, end_i in ((91, 112), (112, 133)):
                pts = [
                    (x, y) for x, y, sc in keypoints[start_i:end_i] if sc >= self._keypoint_thresh
                ]
                if len(pts) >= 3:
                    xs = [p[0] for p in pts]
                    ys = [p[1] for p in pts]
                    x0 = max(0.0, min(xs) - 0.03)
                    y0 = max(0.0, min(ys) - 0.03)
                    x1 = min(1.0, max(xs) + 0.03)
                    y1 = min(1.0, max(ys) + 0.03)
                    if x1 > x0 and y1 > y0:
                        boxes.append((x0, y0, x1, y1))
        if not boxes and n_kpts >= 11:
            # COCO-17 left/right wrists are indices 9 and 10.
            for wrist_idx in (9, 10):
                wx, wy, wsc = keypoints[wrist_idx]
                if wsc >= self._keypoint_thresh:
                    x0 = max(0.0, wx - 0.075)
                    y0 = max(0.0, wy - 0.06)
                    x1 = min(1.0, wx + 0.075)
                    y1 = min(1.0, wy + 0.06)
                    if x1 > x0 and y1 > y0:
                        boxes.append((x0, y0, x1, y1))
        return tuple(boxes)

    def detect_frame(self, frame_bgr: NDArray[np.uint8], *, at_ms: int = 0) -> PoseFrameObservation:
        """Decode upper-body & hand keypoints from one BGR frame."""
        tensor = self._preprocess(frame_bgr)
        try:
            outputs = self._session.run(None, {self._input_name: tensor})
        except Exception as exc:
            raise VisualSaliencyError(
                f"RTMPose ONNX inference failed on {self.model_path.name}: {exc}"
            ) from exc
        if not outputs:
            raise VisualSaliencyError(
                f"RTMPose ONNX returned zero tensors ({self.model_path.name})"
            )

        keypoints: list[tuple[float, float, float]] = []
        if len(outputs) >= 2:
            try:
                simcc_x = np.asarray(outputs[0], dtype=np.float32)
                simcc_y = np.asarray(outputs[1], dtype=np.float32)
            except (TypeError, ValueError) as exc:
                raise VisualSaliencyError(
                    f"RTMPose SimCC produced non-numeric output ({self.model_path.name}): {exc}"
                ) from exc
            if (
                simcc_x.size == 0
                or simcc_y.size == 0
                or not bool(np.isfinite(simcc_x).all())
                or not bool(np.isfinite(simcc_y).all())
            ):
                raise VisualSaliencyError(
                    f"RTMPose SimCC produced non-finite output ({self.model_path.name})"
                )
            if (
                simcc_x.ndim != 3
                or simcc_y.ndim != 3
                or simcc_x.shape[0] != 1
                or simcc_x.shape[:2] != simcc_y.shape[:2]
            ):
                raise VisualSaliencyError(
                    f"RTMPose SimCC shape mismatch: x={simcc_x.shape!r}, y={simcc_y.shape!r}"
                )
            n_kpts = int(simcc_x.shape[1])
            if n_kpts < 11:
                raise VisualSaliencyError(
                    f"RTMPose SimCC requires >= 11 keypoints (COCO wrists), got {n_kpts}"
                )
            bx = simcc_x[0]
            by = simcc_y[0]
            ix = np.argmax(bx, axis=-1)
            iy = np.argmax(by, axis=-1)
            px = np.max(bx, axis=-1).astype(np.float32)
            py = np.max(by, axis=-1).astype(np.float32)
            scores = np.minimum(self._decode_scores(px), self._decode_scores(py))
            w_denom = float(max(1, bx.shape[-1] - 1))
            h_denom = float(max(1, by.shape[-1] - 1))
            for k in range(n_kpts):
                keypoints.append(
                    (
                        float(max(0.0, min(1.0, ix[k] / w_denom))),
                        float(max(0.0, min(1.0, iy[k] / h_denom))),
                        float(scores[k]),
                    )
                )
        else:
            try:
                hm = np.asarray(outputs[0], dtype=np.float32)
            except (TypeError, ValueError) as exc:
                raise VisualSaliencyError(
                    f"RTMPose heatmap produced non-numeric output ({self.model_path.name}): {exc}"
                ) from exc
            if hm.size == 0 or not bool(np.isfinite(hm).all()):
                raise VisualSaliencyError(
                    f"RTMPose heatmap produced empty/non-finite output ({self.model_path.name})"
                )
            if hm.ndim != 4 or hm.shape[0] != 1 or hm.shape[1] < 11:
                raise VisualSaliencyError(
                    f"Unexpected RTMPose heatmap shape {hm.shape!r} ({self.model_path.name})"
                )
            n_kpts, mh, mw = int(hm.shape[1]), int(hm.shape[2]), int(hm.shape[3])
            flat = hm[0].reshape(n_kpts, -1)
            idx = np.argmax(flat, axis=-1)
            peaks = np.max(flat, axis=-1).astype(np.float32)
            scores = self._decode_scores(peaks)
            w_denom = float(max(1, mw - 1))
            h_denom = float(max(1, mh - 1))
            for k in range(n_kpts):
                py_i, px_i = divmod(int(idx[k]), mw)
                keypoints.append(
                    (
                        float(max(0.0, min(1.0, px_i / w_denom))),
                        float(max(0.0, min(1.0, py_i / h_denom))),
                        float(scores[k]),
                    )
                )

        hand_boxes = self._extract_hand_boxes(keypoints)
        return PoseFrameObservation(
            at_ms=int(at_ms),
            keypoints_norm=tuple(keypoints),
            hand_boxes_norm=hand_boxes,
            gesture_energy=0.0,
            active_gesture=False,
        )

    def detect_video_gestures(
        self,
        video_path: Path,
        clip_in_ms: int,
        clip_out_ms: int,
        *,
        sample_step_ms: int = DEFAULT_SAMPLE_STEP_MS,
        source_dimensions: tuple[int, int] | None = None,
        focus_points: Sequence[Any] = (),
        crop_windows: Sequence[tuple[int, int, int, int, int, int]] = (),
    ) -> tuple[tuple[PoseFrameObservation, ...], tuple[ProtectedContentRegion, ...]]:
        """Track temporal wrist/hand gesture energy and emit protected demonstration regions."""
        if not video_path.is_file():
            raise VisualSaliencyError(f"Video file not found: {video_path}")
        if clip_in_ms < 0:
            raise ValueError(f"clip_in_ms ({clip_in_ms}) must be >= 0")
        if clip_out_ms <= clip_in_ms:
            raise ValueError(f"clip_out_ms ({clip_out_ms}) must be > clip_in_ms ({clip_in_ms})")
        if sample_step_ms < 100:
            raise ValueError(f"sample_step_ms ({sample_step_ms}) must be >= 100")

        cap = cv2.VideoCapture(str(video_path))
        if not cap.isOpened():
            raise VisualSaliencyError(f"OpenCV could not open video: {video_path}")

        observations: list[PoseFrameObservation] = []
        raw_hand_hits: list[tuple[int, int, tuple[float, float, float, float]]] = []
        prev_obs: PoseFrameObservation | None = None
        decoded = 0
        try:
            for t_ms, frame in _iter_sampled_video_frames(
                cap, clip_in_ms, clip_out_ms, sample_step_ms
            ):
                decoded += 1
                cropped = _crop_frame_if_needed(
                    frame,
                    t_ms=t_ms,
                    source_dimensions=source_dimensions,
                    focus_points=focus_points,
                    crop_windows=crop_windows,
                )
                t_rel = t_ms - clip_in_ms
                obs = self.detect_frame(cropped, at_ms=t_rel)
                energy = 0.0
                if prev_obs is not None and len(obs.keypoints_norm) >= 11:
                    k_cur = obs.keypoints_norm
                    k_prv = prev_obs.keypoints_norm
                    # Normalize wrist travel by shoulder width (COCO 5, 6) when confident.
                    scale = 0.25
                    if (
                        k_cur[5][2] >= self._keypoint_thresh
                        and k_cur[6][2] >= self._keypoint_thresh
                    ):
                        sh_dist = math.hypot(k_cur[6][0] - k_cur[5][0], k_cur[6][1] - k_cur[5][1])
                        scale = max(0.08, sh_dist)
                    max_disp = 0.0
                    for w_idx in (9, 10):
                        if (
                            k_cur[w_idx][2] >= self._keypoint_thresh
                            and k_prv[w_idx][2] >= self._keypoint_thresh
                        ):
                            disp = math.hypot(
                                k_cur[w_idx][0] - k_prv[w_idx][0],
                                k_cur[w_idx][1] - k_prv[w_idx][1],
                            )
                            max_disp = max(max_disp, disp / scale)
                    energy = min(1.0, max_disp / 0.55)
                active = energy >= self._gesture_energy_thresh
                scored = PoseFrameObservation(
                    at_ms=obs.at_ms,
                    keypoints_norm=obs.keypoints_norm,
                    hand_boxes_norm=obs.hand_boxes_norm,
                    gesture_energy=energy,
                    active_gesture=active,
                )
                observations.append(scored)
                if active and scored.hand_boxes_norm:
                    t_end = min(clip_out_ms - clip_in_ms, t_rel + sample_step_ms)
                    for hbox in scored.hand_boxes_norm:
                        raw_hand_hits.append((t_rel, t_end, hbox))
                prev_obs = scored
        finally:
            cap.release()

        if decoded == 0:
            raise VisualSaliencyError(
                f"Decoded zero frames from {video_path} across [{clip_in_ms}, {clip_out_ms}] ms"
            )
        regions = _coalesce_boxes(
            raw_hand_hits,
            kind=ProtectedRegionKind.DEMONSTRATION,
            prefix="onnx_hand_gesture",
            description="CPU-ONNX RTMPose/RTMW active hand gesture region",
        )
        return tuple(observations), regions


def compute_landmark_reaction_energy(
    detections: Sequence[_FaceDetectionLike],
    *,
    energy_threshold: float = 0.45,
    max_gap_ms: int = 700,
    min_peak_frames: int = 2,
) -> tuple[LandmarkReactionSpan, ...]:
    """Compute zero-VRAM facial reaction spans from YuNet 5-point landmarks.

    Expects ``landmarks = (re_x, re_y, le_x, le_y, nose_x, nose_y, rm_x, rm_y, lm_x, lm_y)``.
    Requires at least ``min_peak_frames`` active observations per span (rejecting single-frame
    detector jitter) and wraps head-roll angles circularly across ``±pi``.
    """
    if not (0.0 < energy_threshold <= 1.0):
        raise ValueError(f"energy_threshold must be in (0, 1], got {energy_threshold!r}")
    if min_peak_frames < 1:
        raise ValueError(f"min_peak_frames must be >= 1, got {min_peak_frames}")
    by_track: dict[int, list[_FaceDetectionLike]] = defaultdict(list)
    for det in detections:
        lm = det.landmarks
        if (
            isinstance(det.w, bool)
            or isinstance(det.h, bool)
            or not isinstance(det.w, int | float)
            or not isinstance(det.h, int | float)
        ):
            continue
        w_val = float(det.w)
        h_val = float(det.h)
        if (
            lm is not None
            and len(lm) == 10
            and math.isfinite(w_val)
            and math.isfinite(h_val)
            and w_val > 0.0
            and h_val > 0.0
            and all(math.isfinite(v) for v in lm)
        ):
            by_track[det.track_id].append(det)

    spans: list[LandmarkReactionSpan] = []
    for track_id, track_dets in sorted(by_track.items()):
        ordered = sorted(track_dets, key=lambda d: d.at_ms)
        if len(ordered) < 2:
            continue
        mouth_ratios: list[float] = []
        pitch_ratios: list[float] = []
        roll_rads: list[float] = []
        is_frontal: list[bool] = []
        for det in ordered:
            lm = det.landmarks
            assert lm is not None
            re_x, re_y, le_x, le_y, nose_x, nose_y, rm_x, rm_y, lm_x, lm_y = lm
            # Vertical pitch divides by yaw-invariant vertical face height; horizontal mouth width
            # divides by horizontal inter-ocular distance (cos(yaw)/cos(yaw) = 1 across 0..60 deg)
            # and is gated on frontal/3/4 views so extreme profile turns (iod -> 0) never explode.
            face_h = max(8.0, float(det.h))
            iod = math.hypot(le_x - re_x, le_y - re_y)
            frontal = iod >= 0.22 * max(1.0, float(det.w))
            is_frontal.append(frontal)
            mouth_ratios.append(math.hypot(lm_x - rm_x, lm_y - rm_y) / max(1.0, iod))
            pitch_ratios.append((nose_y - 0.5 * (re_y + le_y)) / face_h)
            roll_rads.append(math.atan2(le_y - re_y, le_x - re_x))

        frontal_mouths = [m for m, f in zip(mouth_ratios, is_frontal, strict=True) if f]
        frontal_rolls = [r for r, f in zip(roll_rads, is_frontal, strict=True) if f]
        base_mouth = float(np.median(frontal_mouths)) if frontal_mouths else 0.0
        base_pitch = float(np.median(pitch_ratios))
        # Circular median approximation via mean unit vector avoids ±pi wrap discontinuities.
        base_roll = (
            math.atan2(
                float(np.mean([math.sin(r) for r in frontal_rolls])),
                float(np.mean([math.cos(r) for r in frontal_rolls])),
            )
            if frontal_rolls
            else 0.0
        )

        peaks: list[tuple[int, float, ReactionKind]] = []
        for idx, det in enumerate(ordered):
            if is_frontal[idx] and frontal_mouths:
                smile_e = max(0.0, mouth_ratios[idx] - base_mouth) / 0.22
                d_roll = (roll_rads[idx] - base_roll + math.pi) % (2.0 * math.pi) - math.pi
                tilt_e = abs(d_roll) / 0.22
            else:
                smile_e = 0.0
                tilt_e = 0.0
            # Baseline-referenced yaw-invariant pitch shift avoids false nods on profile turns.
            nod_e = abs(pitch_ratios[idx] - base_pitch) / 0.10
            energy = min(1.0, max(smile_e, nod_e, tilt_e))
            if energy >= energy_threshold:
                kind: ReactionKind
                if smile_e >= nod_e and smile_e >= tilt_e:
                    kind = "smile_reaction"
                elif nod_e >= tilt_e:
                    kind = "head_nod"
                else:
                    kind = "expressive_shift"
                peaks.append((det.at_ms, energy, kind))

        if not peaks:
            continue
        # Coalesce adjacent reaction timestamps and drop isolated 1-frame jitter glitches.
        s_ms, best_e, best_k = peaks[0]
        e_ms = s_ms + 300
        count = 1
        for t_ms, en, kd in peaks[1:]:
            if t_ms <= e_ms + max_gap_ms:
                e_ms = max(e_ms, t_ms + 300)
                count += 1
                if en > best_e:
                    best_e, best_k = en, kd
            else:
                if count >= min_peak_frames:
                    spans.append(
                        LandmarkReactionSpan(
                            start_ms=s_ms,
                            end_ms=e_ms,
                            track_id=track_id,
                            peak_energy=best_e,
                            kind=best_k,
                        )
                    )
                s_ms, e_ms, best_e, best_k, count = t_ms, t_ms + 300, en, kd, 1
        if count >= min_peak_frames:
            spans.append(
                LandmarkReactionSpan(
                    start_ms=s_ms,
                    end_ms=e_ms,
                    track_id=track_id,
                    peak_energy=best_e,
                    kind=best_k,
                )
            )
    spans.sort(key=lambda s: (s.start_ms, s.track_id))
    return tuple(spans)


def detect_temporal_graphics_and_overlays(
    video_path: Path,
    clip_in_ms: int,
    clip_out_ms: int,
    *,
    sample_step_ms: int = DEFAULT_SAMPLE_STEP_MS,
    min_persist_frames: int = 3,
    source_dimensions: tuple[int, int] | None = None,
    focus_points: Sequence[Any] = (),
    face_boxes_norm: Sequence[tuple[int, int, tuple[float, float, float, float]]] = (),
    crop_windows: Sequence[tuple[int, int, int, int, int, int]] = (),
) -> tuple[ProtectedContentRegion, ...]:
    """Detect color-agnostic temporally persistent charts, slides, and graphic overlays.

    Requires ALL FOUR properties on a spatial grid cell over ``>= min_persist_frames`` consecutive
    samples:
    1. Low temporal pixel difference (``<= 4.5`` grayscale units — rejects moving speakers).
    2. Strong BOTH vertical (``|Sobel_x| > 35`` >= 2.2%) AND horizontal (``|Sobel_y| > 35``
       >= 1.8%) edge density — rejects plain desks AND horizontal desk seams/grooves.
    3. Crisp local intensity contrast (``p95 - p5 >= 50.0``) — rejects soft studio bokeh.
    4. Bounded overlay footprint (``w >= 0.12``, ``h >= 0.045``, ``area <= 0.72``) and non-face.
    """
    if not video_path.is_file():
        raise VisualSaliencyError(f"Video file not found: {video_path}")
    if clip_in_ms < 0:
        raise ValueError(f"clip_in_ms ({clip_in_ms}) must be >= 0")
    if clip_out_ms <= clip_in_ms:
        raise ValueError(f"clip_out_ms ({clip_out_ms}) must be > clip_in_ms ({clip_in_ms})")
    if sample_step_ms < 100:
        raise ValueError(f"sample_step_ms ({sample_step_ms}) must be >= 100")
    if min_persist_frames < 2:
        raise ValueError(f"min_persist_frames ({min_persist_frames}) must be >= 2")

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise VisualSaliencyError(f"OpenCV could not open video: {video_path}")

    # Never oversample low-FPS proxies (e.g. 1 fps director_proxy_mp4) into duplicate pairs.
    stream_fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
    effective_step_ms = sample_step_ms
    if math.isfinite(stream_fps) and 0.0 < stream_fps < (1000.0 / float(sample_step_ms)):
        effective_step_ms = max(sample_step_ms, int(math.ceil(1000.0 / stream_fps)))

    grid_rows, grid_cols = 16, 12
    grays: list[tuple[int, NDArray[np.uint8]]] = []
    try:
        for t_ms, frame in _iter_sampled_video_frames(
            cap, clip_in_ms, clip_out_ms, effective_step_ms, unique_frames=True
        ):
            cropped = _crop_frame_if_needed(
                frame,
                t_ms=t_ms,
                source_dimensions=source_dimensions,
                focus_points=focus_points,
                crop_windows=crop_windows,
            )
            fh, fw = cropped.shape[:2]
            target_wh = (360, 640) if fh >= fw else (640, 360)
            resized = cv2.resize(cropped, target_wh, interpolation=cv2.INTER_AREA)
            gray = cv2.cvtColor(resized, cv2.COLOR_BGR2GRAY).astype(np.uint8)
            grays.append((t_ms - clip_in_ms, gray))
    finally:
        cap.release()

    if not grays:
        raise VisualSaliencyError(
            f"Decoded zero frames from {video_path} across [{clip_in_ms}, {clip_out_ms}] ms"
        )
    if len(grays) < min_persist_frames:
        return ()

    n_frames = len(grays)
    gh, gw = grays[0][1].shape
    row_edges = np.linspace(0, gh, grid_rows + 1, dtype=np.int32)
    col_edges = np.linspace(0, gw, grid_cols + 1, dtype=np.int32)

    sobel_xs: list[NDArray[np.float32]] = []
    sobel_ys: list[NDArray[np.float32]] = []
    struct_grid = np.zeros((n_frames, grid_rows, grid_cols), dtype=np.uint8)
    for fi in range(n_frames):
        cur = grays[fi][1]
        sx = np.abs(cv2.Sobel(cur, cv2.CV_32F, 1, 0, ksize=3)).astype(np.float32)
        sy = np.abs(cv2.Sobel(cur, cv2.CV_32F, 0, 1, ksize=3)).astype(np.float32)
        sobel_xs.append(sx)
        sobel_ys.append(sy)
        for r in range(grid_rows):
            r0, r1 = int(row_edges[r]), int(row_edges[r + 1])
            for c in range(grid_cols):
                c0, c1 = int(col_edges[c]), int(col_edges[c + 1])
                cell_vx = float((sx[r0:r1, c0:c1] > 55.0).mean())
                if cell_vx < 0.020:
                    continue
                cell_hy = float((sy[r0:r1, c0:c1] > 55.0).mean())
                if cell_hy < 0.016:
                    continue
                cell_g = cur[r0:r1, c0:c1]
                contrast = float(np.percentile(cell_g, 98) - np.percentile(cell_g, 2))
                if contrast >= 65.0:
                    struct_grid[fi, r, c] = 1

    # Pairwise transition stability: edge[k] requires frames k and k+1 both structured AND identical
    # within <= 4.5 gray levels. Prevents chaining distinct short flashes [A, A, B, B].
    edge_grid = np.zeros((n_frames - 1, grid_rows, grid_cols), dtype=np.uint8)
    for k in range(n_frames - 1):
        diff_img = cv2.absdiff(grays[k][1], grays[k + 1][1])
        for r in range(grid_rows):
            r0, r1 = int(row_edges[r]), int(row_edges[r + 1])
            for c in range(grid_cols):
                if struct_grid[k, r, c] == 0 or struct_grid[k + 1, r, c] == 0:
                    continue
                c0, c1 = int(col_edges[c]), int(col_edges[c + 1])
                if float(diff_img[r0:r1, c0:c1].mean()) <= 4.5:
                    edge_grid[k, r, c] = 1

    min_edges = min_persist_frames - 1
    persisted = np.zeros((n_frames, grid_rows, grid_cols), dtype=np.uint8)
    for r in range(grid_rows):
        for c in range(grid_cols):
            run_start = -1
            for k in range(n_frames):
                active = k < (n_frames - 1) and edge_grid[k, r, c] == 1
                if active and run_start < 0:
                    run_start = k
                elif not active and run_start >= 0:
                    if (k - run_start) >= min_edges:
                        persisted[run_start : k + 1, r, c] = 1
                    run_start = -1

    raw_hits: list[tuple[int, int, tuple[float, float, float, float]]] = []
    clip_dur = clip_out_ms - clip_in_ms
    close_kernel = np.ones((3, 3), dtype=np.uint8)
    for fi in range(n_frames):
        mask = persisted[fi]
        # Skip global full-frame textured freezes (> 88% of all cells active).
        if float(mask.mean()) >= 0.88:
            continue
        # Bridge 1-cell interior gaps inside charts/slides without expanding outer boundaries.
        bridged = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, close_kernel)
        t_rel = grays[fi][0]
        t_end = min(clip_dur, t_rel + effective_step_ms)
        cur_gray = grays[fi][1]
        cur_sx = sobel_xs[fi]
        cur_sy = sobel_ys[fi]
        num_labels, labels = cv2.connectedComponents(bridged, connectivity=8)
        for lbl in range(1, num_labels):
            ys, xs = np.where(labels == lbl)
            if ys.size == 0:
                continue
            x0 = max(0.0, int(xs.min()) / float(grid_cols) - 0.01)
            y0 = max(0.0, int(ys.min()) / float(grid_rows) - 0.01)
            x1 = min(1.0, (int(xs.max()) + 1) / float(grid_cols) + 0.01)
            y1 = min(1.0, (int(ys.max()) + 1) / float(grid_rows) + 0.01)
            bw, bh = x1 - x0, y1 - y0
            if bw < 0.20 or bh < 0.045 or (bw * bh) > 0.72:
                continue
            # Component-level digital-graphic verification (calibrated against studio bricks,
            # bookshelves, and desk mic/mug props): requires crisp digital contrast, flat canvas
            # regions, strong 2D sharp ink/bar strokes, and low-entropy synthetic palette.
            px0, px1 = max(0, int(round(x0 * gw))), min(gw, int(round(x1 * gw)))
            py0, py1 = max(0, int(round(y0 * gh))), min(gh, int(round(y1 * gh)))
            roi_g = cur_gray[py0:py1, px0:px1]
            if roi_g.size < 64:
                continue
            roi_sx = cur_sx[py0:py1, px0:px1]
            roi_sy = cur_sy[py0:py1, px0:px1]
            spread = float(np.percentile(roi_g, 98) - np.percentile(roi_g, 2))
            if spread < 110.0:
                continue
            grad_mag = np.hypot(roi_sx, roi_sy)
            flat_share = float((grad_mag < 12.0).mean())
            if flat_share < 0.45:
                continue
            sharp_x = float((roi_sx > 90.0).mean())
            sharp_y = float((roi_sy > 90.0).mean())
            if sharp_x < 0.030 or sharp_y < 0.025:
                continue
            hist = np.histogram(roi_g, bins=16, range=(0, 256))[0]
            top2_share = float(np.sort(hist)[-2:].sum()) / float(roi_g.size)
            if top2_share < 0.65:
                continue
            # Require multi-element internal graphic complexity (>= 6 vertical-edge crossings per
            # row at p90) so single smooth desk silhouettes like a white mug + handle (<= 4) fail
            # while padded single-line text slides (p90 >= 24) remain detected.
            strong_x = (roi_sx > 80.0).astype(np.int8)
            starts = np.maximum(0, np.diff(np.pad(strong_x, ((0, 0), (1, 0))), axis=1))
            if float(np.percentile(starts.sum(axis=1), 90)) < 6.0:
                continue
            box = (x0, y0, x1, y1)
            if any(
                fs < t_end
                and fe > t_rel
                and (_box_iou(box, fbox) > 0.50 or _box_containment(box, fbox) > 0.70)
                for fs, fe, fbox in face_boxes_norm
            ):
                continue
            raw_hits.append((t_rel, t_end, box))

    return _coalesce_boxes(
        raw_hits,
        kind=ProtectedRegionKind.GRAPHIC_OR_CHART,
        prefix="temporal_graphic",
        description="Temporally persistent slide, chart, or graphic overlay",
        max_gap_ms=max(1_200, effective_step_ms * 2),
    )


def analyze_visual_saliency(
    video_path: Path,
    clip_in_ms: int,
    clip_out_ms: int,
    *,
    detections: Sequence[_FaceDetectionLike] = (),
    graphic_det_onnx: Path | None = None,
    expected_graphic_sha256: str | None = None,
    pose_onnx: Path | None = None,
    expected_pose_sha256: str | None = None,
    sample_step_ms: int = DEFAULT_SAMPLE_STEP_MS,
    source_dimensions: tuple[int, int] | None = None,
    focus_points: Sequence[Any] = (),
    face_boxes_norm: Sequence[tuple[int, int, tuple[float, float, float, float]]] = (),
    crop_windows: Sequence[tuple[int, int, int, int, int, int]] = (),
    enable_temporal_graphics: bool = True,
    extra_protected_regions: Sequence[ProtectedContentRegion] = (),
    extra_backend_label: str | None = None,
) -> VisualSaliencyTimeline:
    """Run unified zero-VRAM visual intelligence (Tier 0/1 + optional CPU-ONNX/Mirage detectors).

    Strict fail-stop: if ``graphic_det_onnx`` or ``pose_onnx`` is supplied, it MUST verify and
    execute on ``CPUExecutionProvider``; failures raise ``VisualSaliencyError``.
    """
    backends: list[str] = []
    regions: list[ProtectedContentRegion] = []
    pose_obs: tuple[PoseFrameObservation, ...] = ()

    if extra_protected_regions:
        regions.extend(extra_protected_regions)
        backends.append(extra_backend_label or "cactus_mirage_objects")

    reaction_spans = compute_landmark_reaction_energy(detections)
    if reaction_spans:
        backends.append("yunet_landmark_kinematics")

    if enable_temporal_graphics:
        temp_regions = detect_temporal_graphics_and_overlays(
            video_path,
            clip_in_ms,
            clip_out_ms,
            sample_step_ms=sample_step_ms,
            source_dimensions=source_dimensions,
            focus_points=focus_points,
            face_boxes_norm=face_boxes_norm,
            crop_windows=crop_windows,
        )
        backends.append("temporal_graphic_persistence")
        regions.extend(temp_regions)

    if graphic_det_onnx is not None:
        det = PpOcrDetOnnxDetector(
            graphic_det_onnx,
            expected_sha256=expected_graphic_sha256,
        )
        onnx_text_regions = det.detect_video_regions(
            video_path,
            clip_in_ms,
            clip_out_ms,
            sample_step_ms=sample_step_ms,
            source_dimensions=source_dimensions,
            focus_points=focus_points,
            crop_windows=crop_windows,
        )
        backends.append("ppocr_det_cpu_onnx")
        regions.extend(onnx_text_regions)

    if pose_onnx is not None:
        pose = RtmPoseOnnxDetector(
            pose_onnx,
            expected_sha256=expected_pose_sha256,
        )
        pose_obs, hand_regions = pose.detect_video_gestures(
            video_path,
            clip_in_ms,
            clip_out_ms,
            sample_step_ms=sample_step_ms,
            source_dimensions=source_dimensions,
            focus_points=focus_points,
            crop_windows=crop_windows,
        )
        backends.append("rtmpose_cpu_onnx")
        regions.extend(hand_regions)

    peak_times: set[int] = set()
    for sp in reaction_spans:
        peak_times.add((sp.start_ms + sp.end_ms) // 2)
    for po in pose_obs:
        if po.active_gesture:
            peak_times.add(po.at_ms)

    return VisualSaliencyTimeline(
        protected_regions=tuple(regions),
        reaction_spans=reaction_spans,
        pose_observations=pose_obs,
        emphasis_peaks_ms=tuple(sorted(peak_times)),
        backends_used=tuple(backends),
    )


_PASSIVE_PODCAST_DESK_PROP_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "laptop",
        "table",
        "desk",
        "tablet",
        "food",
        "plate",
        "dish",
        "bowl",
        "drink",
        "cup",
        "mug",
        "bottle",
        "glass",
        "microphone",
        "mic",
        "chair",
        "book",
        "paper",
    }
)
_PASSIVE_PROP_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9]+")


def _is_passive_desk_prop_region(reg: ProtectedContentRegion) -> bool:
    """True when a Mirage TABLE_OBJECT/DEMONSTRATION box is a passive lower-frame desk prop."""
    if reg.kind not in (ProtectedRegionKind.TABLE_OBJECT, ProtectedRegionKind.DEMONSTRATION):
        return False
    tokens = set(_PASSIVE_PROP_TOKEN_RE.findall(f"{reg.region_id} {reg.description}".lower()))
    return bool(tokens & _PASSIVE_PODCAST_DESK_PROP_TOKENS)


def project_regions_to_vertical_boxes(
    regions: Sequence[ProtectedContentRegion],
    *,
    canvas_height: int = 1920,
    include_kinds: Sequence[ProtectedRegionKind] = (
        ProtectedRegionKind.GRAPHIC_OR_CHART,
        ProtectedRegionKind.SOURCE_ON_SCREEN_TEXT,
        ProtectedRegionKind.DEMONSTRATION,
        ProtectedRegionKind.TABLE_OBJECT,
    ),
    default_duration_ms: int | None = None,
    exclude_passive_desk_props: bool = False,
) -> tuple[tuple[int, int, int, int], ...]:
    """Project normalized regions into ``(start_ms, end_ms, top_px, bot_px)`` boxes."""
    if canvas_height <= 0:
        raise ValueError(f"canvas_height must be > 0, got {canvas_height}")
    allowed = frozenset(include_kinds)
    boxes: list[tuple[int, int, int, int]] = []
    for reg in regions:
        if reg.kind not in allowed:
            continue
        if exclude_passive_desk_props and _is_passive_desk_prop_region(reg):
            continue
        s_ms = 0 if reg.start_ms is None else int(reg.start_ms)
        if reg.end_ms is not None:
            e_ms = int(reg.end_ms)
        elif default_duration_ms is not None and default_duration_ms > s_ms:
            e_ms = int(default_duration_ms)
        else:
            continue
        if e_ms <= s_ms:
            continue
        top_px = max(0, min(canvas_height, int(round(reg.box[1] * canvas_height))))
        bot_px = max(top_px, min(canvas_height, int(round(reg.box[3] * canvas_height))))
        if bot_px > top_px:
            boxes.append((s_ms, e_ms, top_px, bot_px))
    boxes.sort(key=lambda b: (b[0], b[2], b[3]))
    return tuple(boxes)


def solve_caption_band_layout(
    words: Sequence[Word],
    protected_regions: Sequence[ProtectedContentRegion],
    *,
    hysteresis_ms: int = DEFAULT_HYSTERESIS_MS,
    max_words_per_cue: int = POPUP_MAX_WORDS,
    max_chars_per_line: int = DEFAULT_MAX_CHARS_PER_LINE,
    max_line_width_px: int = DEFAULT_MAX_LINE_WIDTH_PX,
    ffmpeg: Path | None = None,
) -> CaptionLayoutPlan:
    """Unified 2D caption band solver with temporal hysteresis and zero mid-chunk jumping.

    Preserves Kurdish Invariant #1 (exact surface words) and escalates unresolvable 3-band
    collisions to ``CaptionPlacement.NEEDS_REVIEW`` with every colliding region ID reported.
    """
    if hysteresis_ms < 0:
        raise ValueError(f"hysteresis_ms must be >= 0, got {hysteresis_ms}")
    if not words:
        return CaptionLayoutPlan(
            cues=(),
            total_cues=0,
            repositioned_to_top_count=0,
            unresolvable_conflicts=(),
            canonical_text="",
            status="approved",
            note="No words to lay out.",
        )

    canonical_text = " ".join(w.w for w in words)
    chunked = chunk_caption_events(
        words,
        max_words=max_words_per_cue,
        max_chars=max_chars_per_line,
        max_width_px=max_line_width_px,
        ffmpeg=ffmpeg,
    )
    protected_kinds = frozenset(
        (
            ProtectedRegionKind.DEMONSTRATION,
            ProtectedRegionKind.GRAPHIC_OR_CHART,
            ProtectedRegionKind.SOURCE_ON_SCREEN_TEXT,
            ProtectedRegionKind.TABLE_OBJECT,
            ProtectedRegionKind.SPEAKER_FACE,
            ProtectedRegionKind.LISTENER_FACE,
        )
    )
    band_boxes: dict[CaptionPlacement, tuple[float, float, float, float]] = {
        CaptionPlacement.BOTTOM: BOTTOM_BAND_BOX,
        CaptionPlacement.TOP: TOP_BAND_BOX,
        CaptionPlacement.MID_UPPER: MID_UPPER_BAND_BOX,
    }

    planned_cues: list[CaptionLayoutCue] = []
    unresolvable_conflicts: list[str] = []
    top_count = 0
    prev_band = CaptionPlacement.BOTTOM
    last_bottom_collision_end_ms = -1

    for idx, cue_words in enumerate(chunked):
        cue_id = f"cue_{idx:03d}"
        cue_start = cue_words[0].start_ms
        cue_end = cue_words[-1].end_ms
        cue_text = " ".join(w.w for w in cue_words)

        active = [
            r
            for r in protected_regions
            if r.kind in protected_kinds
            and (r.start_ms is None or r.start_ms < cue_end)
            and (r.end_ms is None or r.end_ms > cue_start)
        ]
        bot_col = [r.region_id for r in active if _boxes_intersect(BOTTOM_BAND_BOX, r.box)]
        top_col = [r.region_id for r in active if _boxes_intersect(TOP_BAND_BOX, r.box)]
        mid_col = [r.region_id for r in active if _boxes_intersect(MID_UPPER_BAND_BOX, r.box)]
        collisions_by_band = {
            CaptionPlacement.BOTTOM: bot_col,
            CaptionPlacement.TOP: top_col,
            CaptionPlacement.MID_UPPER: mid_col,
        }

        chosen: CaptionPlacement
        colliding_ids: tuple[str, ...] = ()
        if not bot_col:
            # Hysteresis: keep relocated TOP/MID_UPPER band across brief obstacle gaps if clear.
            in_hold = (
                prev_band in (CaptionPlacement.TOP, CaptionPlacement.MID_UPPER)
                and last_bottom_collision_end_ms >= 0
                and (cue_start - last_bottom_collision_end_ms) < hysteresis_ms
                and not collisions_by_band[prev_band]
            )
            chosen = prev_band if in_hold else CaptionPlacement.BOTTOM
            prev_band = chosen
        else:
            last_bottom_collision_end_ms = max(last_bottom_collision_end_ms, cue_end)
            if (
                prev_band in (CaptionPlacement.TOP, CaptionPlacement.MID_UPPER)
                and not (collisions_by_band[prev_band])
            ):
                chosen = prev_band
            elif not top_col:
                chosen = CaptionPlacement.TOP
                prev_band = CaptionPlacement.TOP
            elif not mid_col:
                chosen = CaptionPlacement.MID_UPPER
                prev_band = CaptionPlacement.MID_UPPER
            else:
                chosen = CaptionPlacement.NEEDS_REVIEW
                colliding_ids = tuple(sorted(set(bot_col + top_col + mid_col)))
                unresolvable_conflicts.append(
                    f"{cue_id} conflicts with regions {list(colliding_ids)}"
                )

        if chosen == CaptionPlacement.TOP:
            top_count += 1
        box = band_boxes.get(chosen, BOTTOM_BAND_BOX)
        planned_cues.append(
            CaptionLayoutCue(
                cue_id=cue_id,
                start_ms=cue_start,
                end_ms=cue_end,
                words=tuple(cue_words),
                text=cue_text,
                placement=chosen,
                box=box,
                colliding_regions=colliding_ids,
            )
        )

    reconstructed = " ".join(c.text for c in planned_cues)
    if reconstructed != canonical_text:
        raise CaptionLayoutError(
            f"Canonical text changed during unified caption solve! "
            f"Expected {canonical_text!r}, got {reconstructed!r}"
        )

    status = "needs_review" if unresolvable_conflicts else "approved"
    note = (
        f"Unified 2D solver avoided protected regions ({top_count} cues at top, "
        f"hysteresis={hysteresis_ms}ms)."
        if not unresolvable_conflicts
        else f"Warning: {len(unresolvable_conflicts)} cues have unresolvable 3-band conflicts."
    )
    return CaptionLayoutPlan(
        cues=tuple(planned_cues),
        total_cues=len(planned_cues),
        repositioned_to_top_count=top_count,
        unresolvable_conflicts=tuple(unresolvable_conflicts),
        canonical_text=canonical_text,
        status=status,
        note=note,
    )


def _platform_ui_bounds(platform_profile: PlatformProfile) -> tuple[float, float, float]:
    """Return ``(top_header_y1, bottom_chrome_y0, right_rail_x0)`` from UI exclusions."""
    if not isinstance(platform_profile, str) or platform_profile not in PLATFORM_UI_EXCLUSIONS:
        raise ValueError(
            f"Unsupported platform_profile {platform_profile!r}; "
            f"expected one of {sorted(PLATFORM_UI_EXCLUSIONS)}"
        )
    zones = PLATFORM_UI_EXCLUSIONS[platform_profile]
    top_y1 = max(
        (z.box[3] for z in zones if z.box[0] <= 0.1 and z.box[2] >= 0.9 and z.box[1] <= 0.05),
        default=0.0,
    )
    bot_y0 = min(
        (z.box[1] for z in zones if z.box[0] <= 0.1 and z.box[2] >= 0.9 and z.box[3] >= 0.95),
        default=1.0,
    )
    right_x0 = min(
        (z.box[0] for z in zones if z.box[0] >= 0.5 and z.box[2] >= 0.95),
        default=1.0,
    )
    return top_y1, bot_y0, right_x0


def _platform_card_zone_boxes(
    platform_profile: PlatformProfile,
) -> tuple[tuple[float, float, float, float], tuple[float, float, float, float]]:
    """Derive platform-safe normalized ``(top_card_box, chest_card_box)`` from UI exclusions."""
    top_y1, bot_y0, right_x0 = _platform_ui_bounds(platform_profile)
    card_x0 = CARD_TOP_ZONE_BOX[0]
    card_x1 = min(CARD_TOP_ZONE_BOX[2], right_x0)
    top_card_y0 = top_y1
    top_card_y1 = min(bot_y0, top_card_y0 + 0.135)
    chest_h = CARD_CHEST_ZONE_BOX[3] - CARD_CHEST_ZONE_BOX[1]
    chest_y1 = min(bot_y0 - 0.16, 0.72)
    chest_y0 = max(top_card_y1, chest_y1 - chest_h)
    return (card_x0, top_card_y0, card_x1, top_card_y1), (card_x0, chest_y0, card_x1, chest_y1)


def _platform_compact_card_zone_boxes(
    platform_profile: PlatformProfile,
) -> tuple[tuple[float, float, float, float], tuple[float, float, float, float]]:
    """Derive compact closeup fallback ``(lower_chest_box, upper_left_box)`` safe zones (D-415)."""
    top_y1, bot_y0, right_x0 = _platform_ui_bounds(platform_profile)
    lower_chest_x1 = max(0.20, right_x0 - 0.02)
    lower_chest_y1 = min(bot_y0 - 0.14, 0.63)
    lower_chest_y0 = min(0.53, lower_chest_y1 - 0.04)
    upper_left_y0 = top_y1 + 0.005
    upper_left_y1 = min(bot_y0, top_y1 + 0.095)
    return (
        (0.06, lower_chest_y0, lower_chest_x1, lower_chest_y1),
        (0.045, upper_left_y0, 0.415, upper_left_y1),
    )


def resolve_chunk_safe_y_centers(
    chunks: Sequence[_ChunkLike],
    *,
    y_center_px: int,
    height: int,
    duration_ms: int | None,
    has_end_card: bool,
    split_screen_windows_ms: Sequence[tuple[int, int]] = (),
    protected_boxes_ms: Sequence[tuple[int, int, int, int]] = (),
    avoid_boxes_ms: Sequence[tuple[int, int, int, int]] = (),
    hysteresis_ms: int = DEFAULT_HYSTERESIS_MS,
    platform_profile: PlatformProfile = "reels",
) -> tuple[int, ...]:
    """Compute hysteresis-stabilized safe Y pixel centers for V8 Skia & HyperFrames chunks.

    Enforces ``PLATFORM_UI_EXCLUSIONS[platform_profile]`` top-header and bottom-chrome safe bounds.
    ``protected_boxes_ms`` triggers escape away from ``y_center_px``; ``avoid_boxes_ms`` (e.g.
    tracked speaker faces and active HookTitle banners) prevents escaped captions from landing on
    faces or top banners, preferring wide clear gaps between obstacles.
    """
    if height <= 0:
        raise ValueError(f"height must be > 0, got {height}")
    if hysteresis_ms < 0:
        raise ValueError(f"hysteresis_ms must be >= 0, got {hysteresis_ms}")

    top_excl_y1, bot_excl_y0, _right_excl_x0 = _platform_ui_bounds(platform_profile)
    top_excl_px = int(round(top_excl_y1 * height))
    bot_excl_px = int(round(bot_excl_y0 * height))

    scale_y = height / 1920.0
    half_band = int(round(115 * scale_y))
    chrome_margin = int(round(96 * scale_y))
    escape_pad = int(round(32 * scale_y))
    min_y = min(height // 2, int(math.ceil(top_excl_y1 * height)) + chrome_margin)
    max_y = max(min_y, int(round(bot_excl_y0 * height)) - chrome_margin)
    top_candidate = max(min_y, min(max_y, int(round((top_excl_y1 + 0.11) * height))))
    mid_candidate = max(min_y, min(max_y, int(round((top_excl_y1 + 0.25) * height))))
    safe_default_y = max(min_y, min(max_y, y_center_px))

    def _band_overlap(cy: int, obstacles: Sequence[tuple[int, int]]) -> int:
        c_top = cy - half_band
        c_bot = cy + half_band
        total = 0
        for o_top, o_bot in obstacles:
            ov = min(c_bot, o_bot) - max(c_top, o_top)
            if ov > 0:
                total += ov
        return total

    def _gap_midpoints(obstacles: Sequence[tuple[int, int]]) -> list[int]:
        if not obstacles:
            return []
        ordered = sorted(obstacles)
        merged: list[list[int]] = [[ordered[0][0], ordered[0][1]]]
        for o_top, o_bot in ordered[1:]:
            if o_top <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], o_bot)
            else:
                merged.append([o_top, o_bot])
        mids: list[int] = []
        # Check open band above the first obstacle, gaps between obstacles, and below the last.
        bounds = (
            [(min_y - half_band, merged[0][0])]
            + [(merged[i][1], merged[i + 1][0]) for i in range(len(merged) - 1)]
            + [(merged[-1][1], max_y + half_band)]
        )
        for g_top, g_bot in bounds:
            if (g_bot - g_top) >= 2 * half_band:
                mid_y = (g_top + g_bot) // 2
                clamped = max(min_y, min(max_y, mid_y))
                if clamped not in mids:
                    mids.append(clamped)
        return mids

    resolved: list[int] = []
    held_y: int | None = None
    last_collision_end_ms = -1

    for chunk in chunks:
        mid = (chunk.start_ms + chunk.end_ms) // 2
        in_end_card = (
            has_end_card
            and duration_ms is not None
            and mid >= max(0, duration_ms - _END_CARD_DURATION_MS)
        )
        dur = max(1, chunk.end_ms - chunk.start_ms)
        matching_splits = (
            [
                (s_ms, e_ms)
                for s_ms, e_ms in split_screen_windows_ms
                if e_ms > s_ms
                and (
                    s_ms <= mid < e_ms
                    or (
                        (ov := min(chunk.end_ms, e_ms) - max(chunk.start_ms, s_ms)) > 0
                        and ov * 2 >= dur
                    )
                )
            ]
            if (height >= 2 and split_screen_windows_ms and not in_end_card)
            else []
        )
        if matching_splits:
            # Exclude solo-crop protected_boxes_ms (invalid on stacked 50/50 panes) and clamp
            # avoid_boxes_ms strictly to the overlapping split sub-interval.
            split_sub_spans = [
                (max(chunk.start_ms, sw_s), min(chunk.end_ms, sw_e))
                for sw_s, sw_e in matching_splits
                if min(chunk.end_ms, sw_e) > max(chunk.start_ms, sw_s)
            ]
            split_obs = [
                (int(atop), int(abot))
                for a_s, a_e, atop, abot in avoid_boxes_ms
                if abot > atop
                and any(a_e > sub_s and a_s < sub_e for sub_s, sub_e in split_sub_spans)
            ]
            resolved.append(
                resolve_split_screen_caption_y(
                    height=height,
                    obstacles=split_obs,
                    platform_top_px=top_excl_px,
                    platform_bot_px=bot_excl_px,
                )
            )
            continue

        if not protected_boxes_ms:
            resolved.append(safe_default_y)
            continue

        active_obs = [
            (int(ptop), int(pbot))
            for ps, pe, ptop, pbot in protected_boxes_ms
            if pe > chunk.start_ms and ps < chunk.end_ms and pbot > ptop
        ]
        active_avoid = [
            (int(atop), int(abot))
            for a_s, a_e, atop, abot in avoid_boxes_ms
            if a_e > chunk.start_ms and a_s < chunk.end_ms and abot > atop
        ]
        all_obstacles = [*active_obs, *active_avoid]
        default_ov = _band_overlap(safe_default_y, active_obs)
        if default_ov == 0:
            if (
                held_y is not None
                and last_collision_end_ms >= 0
                and (chunk.start_ms - last_collision_end_ms) < hysteresis_ms
                and _band_overlap(held_y, all_obstacles) == 0
            ):
                resolved.append(held_y)
            else:
                held_y = None
                resolved.append(safe_default_y)
            continue

        last_collision_end_ms = max(last_collision_end_ms, chunk.end_ms)
        colliding_lower = [
            o_top for o_top, o_bot in active_obs if o_bot > (safe_default_y - half_band)
        ]
        ref_top = min(colliding_lower) if colliding_lower else min(t for t, _ in active_obs)
        above_obs = max(min_y, min(max_y, ref_top - half_band - escape_pad))
        candidates: list[int] = []
        if held_y is not None:
            candidates.append(held_y)
        for cand in (
            top_candidate,
            mid_candidate,
            *_gap_midpoints(all_obstacles),
            above_obs,
            safe_default_y,
        ):
            clamped = max(min_y, min(max_y, cand))
            if clamped not in candidates:
                candidates.append(clamped)

        # Strict priority: a soft protected box can NEVER shove a caption into overlap with a
        # face or HookTitle banner (`active_avoid`). Stable min preserves candidate order on ties.
        best_y = min(
            candidates,
            key=lambda cy: (_band_overlap(cy, active_avoid), _band_overlap(cy, active_obs)),
        )
        held_y = best_y if best_y != safe_default_y else None
        resolved.append(best_y)

    return tuple(resolved)


def solve_overlay_card_placements(
    interrupts: Sequence[VisualInterrupt],
    protected_regions: Sequence[ProtectedContentRegion],
    *,
    shot_profiles: Sequence[_ShotProfileLike] = (),
    locked_crops: Sequence[_LockedCropLike] = (),
    source_height: int = 1080,
    source_width: int | None = None,
    canvas_width: int = 1080,
    canvas_height: int = 1920,
    split_windows_ms: Sequence[tuple[int, int]] = (),
    fullscreen_broll_windows_ms: Sequence[tuple[int, int]] = (),
    top_pip_broll_windows_ms: Sequence[tuple[int, int]] = (),
    blocked_broll_windows_ms: Sequence[tuple[int, int]] = (),
    caption_avoid_boxes_ms: Sequence[tuple[int, int, int, int]] = (),
    hook_window_ms: tuple[int, int] | None = None,
    end_card_start_ms: int | None = None,
    clip_duration_ms: int | None = None,
    platform_profile: PlatformProfile = "reels",
) -> tuple[tuple[VisualInterrupt, ...], tuple[OverlayCardDecision, ...]]:
    """Jointly place or suppress ``VisualInterrupt`` cards against all visual hazards.

    Enforces ``PLATFORM_UI_EXCLUSIONS[platform_profile]`` (top header, right engagement rail,
    bottom chrome) and checks faces (projected into exact 9:16 ``vertical_framing`` coordinates
    when ``source_width`` is provided), active hand demonstrations, burned-in text/slides/charts,
    hand-gesture ``safe_overlay_zone``, dual-speaker split-screen windows, HookTitle banners, and
    End Cards.
    """
    if source_height <= 0:
        raise ValueError(f"source_height must be > 0, got {source_height}")
    if source_width is not None and source_width <= 0:
        raise ValueError(f"source_width must be > 0, got {source_width}")
    if canvas_width <= 0:
        raise ValueError(f"canvas_width must be > 0, got {canvas_width}")
    if canvas_height <= 0:
        raise ValueError(f"canvas_height must be > 0, got {canvas_height}")
    if clip_duration_ms is not None and clip_duration_ms <= 0:
        raise ValueError(f"clip_duration_ms must be > 0, got {clip_duration_ms}")

    top_card_box, chest_card_box = _platform_card_zone_boxes(platform_profile)
    lower_chest_box, upper_left_box = _platform_compact_card_zone_boxes(platform_profile)
    upper_right_box = (0.585, upper_left_box[1], 0.955, upper_left_box[3])
    ui_zones = PLATFORM_UI_EXCLUSIONS[platform_profile]
    corner_max_w = max(80.0, (upper_left_box[2] - upper_left_box[0]) * float(canvas_width))
    corner_pad_x = min(20.0, corner_max_w * 0.12)
    corner_inner_max_w = max(36.0, corner_max_w - 2.0 * corner_pad_x)
    nudge_min_start_ms = 2_600
    nudge_max_end_ms: int | None = None
    if clip_duration_ms is not None:
        nudge_max_end_ms = clip_duration_ms - 1_800
    if end_card_start_ms is not None:
        nudge_max_end_ms = (
            min(nudge_max_end_ms, end_card_start_ms)
            if nudge_max_end_ms is not None
            else end_card_start_ms
        )

    placed: list[VisualInterrupt] = []
    decisions: list[OverlayCardDecision] = []
    occupied_by_zone: dict[VisualInterruptPosition, list[tuple[int, int]]] = {
        "top": [],
        "chest": [],
        "lower_chest": [],
        "upper_left": [],
        "upper_right": [],
    }
    src_h_f = float(source_height)
    crop_wh: tuple[int, int] | None = None
    if source_width is not None:
        from hawedit.render import vertical_crop_size, vertical_framing

        crop_wh = vertical_crop_size(source_width, source_height, canvas_width, canvas_height)

    from hawedit.v8._card_wire import parse_card_wire

    zone_boxes: dict[VisualInterruptPosition, tuple[float, float, float, float]] = {
        "top": top_card_box,
        "chest": chest_card_box,
        "lower_chest": lower_chest_box,
        "upper_left": upper_left_box,
        "upper_right": upper_right_box,
    }

    def _try_place_card(
        cand_vi: VisualInterrupt,
    ) -> tuple[
        VisualInterrupt | None,
        VisualInterruptPosition | None,
        CardAction,
        str,
        tuple[str, ...],
    ]:
        if any(e > s and s < cand_vi.end_ms and e > cand_vi.start_ms for s, e in split_windows_ms):
            return None, None, "suppressed", "split_screen_active", ("split_screen",)

        if any(
            e > s and s < cand_vi.end_ms and e > cand_vi.start_ms
            for s, e in blocked_broll_windows_ms
        ):
            return None, None, "suppressed", "broll_active", ("broll",)

        if end_card_start_ms is not None and cand_vi.end_ms > end_card_start_ms:
            return None, None, "suppressed", "end_card_active", ("end_card",)

        top_hazards: list[str] = []
        chest_hazards: list[str] = []
        lower_chest_hazards: list[str] = []
        upper_left_hazards: list[str] = []
        upper_right_hazards: list[str] = []

        for ui_zone in ui_zones:
            if _boxes_intersect(top_card_box, ui_zone.box):
                top_hazards.append(f"platform_ui:{ui_zone.zone_id}")
            if _boxes_intersect(chest_card_box, ui_zone.box):
                chest_hazards.append(f"platform_ui:{ui_zone.zone_id}")
            if _boxes_intersect(lower_chest_box, ui_zone.box):
                lower_chest_hazards.append(f"platform_ui:{ui_zone.zone_id}")
            if _boxes_intersect(upper_left_box, ui_zone.box):
                upper_left_hazards.append(f"platform_ui:{ui_zone.zone_id}")
            if _boxes_intersect(upper_right_box, ui_zone.box):
                upper_right_hazards.append(f"platform_ui:{ui_zone.zone_id}")

        if (
            hook_window_ms is not None
            and hook_window_ms[1] > hook_window_ms[0]
            and hook_window_ms[0] < cand_vi.end_ms
            and hook_window_ms[1] > cand_vi.start_ms
        ):
            top_hazards.append("hook_title_banner")
            upper_left_hazards.append("hook_title_banner")
            upper_right_hazards.append("hook_title_banner")

        if any(
            e > s and s < cand_vi.end_ms and e > cand_vi.start_ms
            for s, e in top_pip_broll_windows_ms
        ):
            top_hazards.append("top_pip_broll")
            upper_left_hazards.append("top_pip_broll")
            upper_right_hazards.append("top_pip_broll")

        if caption_avoid_boxes_ms:
            canvas_h_f = float(canvas_height)
            zone_y_px: tuple[tuple[list[str], float, float], ...] = (
                (top_hazards, top_card_box[1] * canvas_h_f, top_card_box[3] * canvas_h_f),
                (chest_hazards, chest_card_box[1] * canvas_h_f, chest_card_box[3] * canvas_h_f),
                (
                    lower_chest_hazards,
                    lower_chest_box[1] * canvas_h_f,
                    lower_chest_box[3] * canvas_h_f,
                ),
                (
                    upper_left_hazards,
                    upper_left_box[1] * canvas_h_f,
                    upper_left_box[3] * canvas_h_f,
                ),
                (
                    upper_right_hazards,
                    upper_right_box[1] * canvas_h_f,
                    upper_right_box[3] * canvas_h_f,
                ),
            )
            for cs, ce, cy0, cy1 in caption_avoid_boxes_ms:
                if ce <= cs or ce <= cand_vi.start_ms or cs >= cand_vi.end_ms or cy1 <= cy0:
                    continue
                for z_hazards, zy0, zy1 in zone_y_px:
                    if min(zy1, float(cy1)) > max(zy0, float(cy0)):
                        z_hazards.append("active_caption_band")

        parsed_card = parse_card_wire(cand_vi.text_ckb)
        is_compact_vs = (
            parsed_card.kind == "vs"
            and cand_vi.position == "chest"
            and len(parsed_card.items) == 2
            and all(len(it) <= 22 for it in parsed_card.items)
            and corner_inner_max_w >= 340.0
        )
        if parsed_card.kind == "timeline" or (parsed_card.kind == "vs" and not is_compact_vs):
            # Corner slots reject Timeline rails and 2-col VS whenever inner_max_w < 340px.
            upper_left_hazards.append("wide_structured_card_exceeds_corner_badge")
            upper_right_hazards.append("wide_structured_card_exceeds_corner_badge")

        fully_covered_by_broll = any(
            e > s and s <= cand_vi.start_ms and e >= cand_vi.end_ms
            for s, e in fullscreen_broll_windows_ms
        )
        prefer_upper_right = False
        is_closeup = False
        if not fully_covered_by_broll:
            for reg in protected_regions:
                if (
                    reg.start_ms is not None
                    and reg.end_ms is not None
                    and reg.end_ms <= reg.start_ms
                ):
                    continue
                if reg.start_ms is not None and reg.start_ms >= cand_vi.end_ms:
                    continue
                if reg.end_ms is not None and reg.end_ms <= cand_vi.start_ms:
                    continue
                if _boxes_intersect(top_card_box, reg.box):
                    top_hazards.append(reg.region_id)
                if _boxes_intersect(chest_card_box, reg.box):
                    chest_hazards.append(reg.region_id)
                if _boxes_intersect(lower_chest_box, reg.box):
                    lower_chest_hazards.append(reg.region_id)
                if _boxes_intersect(upper_left_box, reg.box):
                    upper_left_hazards.append(reg.region_id)
                if _boxes_intersect(upper_right_box, reg.box):
                    upper_right_hazards.append(reg.region_id)

            overlapping_profs = [
                p
                for p in shot_profiles
                if p.start_ms < cand_vi.end_ms and p.end_ms > cand_vi.start_ms
            ]
            overlapping_crops = [
                c
                for c in locked_crops
                if c.start_ms < cand_vi.end_ms and c.end_ms > cand_vi.start_ms
            ]
            for c_idx, crop in enumerate(overlapping_crops):
                if crop.face_height_px <= 0:
                    continue
                if crop_wh is not None and source_width is not None:
                    fw_v, fh_v, top_v = vertical_framing(
                        source_height,
                        crop_wh[0],
                        crop_wh[1],
                        crop.face_center_y_px,
                        crop.face_height_px,
                    )
                    denom_h = float(fh_v) if fh_v > 0 else src_h_f
                    y_off = float(top_v) if fh_v > 0 else 0.0
                    eff_fw = float(fw_v) if fw_v > 0 else float(crop_wh[0])
                    focus_x_raw = getattr(crop, "focus_x_px", None)
                    if isinstance(focus_x_raw, int | float) and not isinstance(focus_x_raw, bool):
                        left_v = max(
                            0.0,
                            min(float(focus_x_raw) - eff_fw * 0.5, float(source_width) - eff_fw),
                        )
                        fcx_norm = max(0.0, min(1.0, (float(focus_x_raw) - left_v) / eff_fw))
                    else:
                        fcx_norm = 0.50
                    fw_norm = min(0.76, max(0.22, (0.72 * float(crop.face_height_px)) / eff_fw))
                    fx0 = max(0.0, fcx_norm - fw_norm * 0.5)
                    fx1 = min(1.0, fcx_norm + fw_norm * 0.5)
                    if fx1 <= fx0:
                        fx0, fx1 = 0.20, 0.80
                else:
                    denom_h = src_h_f
                    y_off = 0.0
                    fx0, fx1 = 0.20, 0.80
                fy0 = max(
                    0.0, (crop.face_center_y_px - crop.face_height_px * 0.50 - y_off) / denom_h
                )
                fy1 = min(
                    1.0, (crop.face_center_y_px + crop.face_height_px * 0.50 - y_off) / denom_h
                )
                if fy1 > fy0:
                    fbox = (fx0, fy0, fx1, fy1)
                    face_tag = f"tracked_face_{c_idx:02d}"
                    if _boxes_intersect(top_card_box, fbox):
                        top_hazards.append(face_tag)
                    elif crop_wh is not None and platform_profile != "generic" and fy0 < 0.31:
                        top_hazards.append("top_hair_clearance")
                    if _boxes_intersect(chest_card_box, fbox):
                        chest_hazards.append(face_tag)
                    if _boxes_intersect(lower_chest_box, fbox):
                        lower_chest_hazards.append(face_tag)
                    if _boxes_intersect(upper_left_box, fbox):
                        upper_left_hazards.append(face_tag)
                    if _boxes_intersect(upper_right_box, fbox):
                        upper_right_hazards.append(face_tag)
                    if fx0 < 0.35 and (1.0 - fx1) > fx0 + 0.04:
                        prefer_upper_right = True

            is_closeup = any(
                c.face_height_px > 0 and (c.face_height_px / src_h_f) >= _CLOSEUP_FACE_SHARE
                for c in overlapping_crops
            ) or any(p.shot_scale == "closeup" for p in overlapping_profs)

            if is_closeup:
                top_hazards.append("closeup_face_zone")
                if any(p.safe_overlay_zone != "chest" for p in overlapping_profs):
                    chest_hazards.append("closeup_active_hand_gesture")
                    lower_chest_hazards.append("closeup_active_hand_gesture")
            elif any(p.safe_overlay_zone == "top" for p in overlapping_profs):
                chest_hazards.append("active_hand_gesture_chest")
                lower_chest_hazards.append("active_hand_gesture_chest")

        hazards_by_zone: dict[VisualInterruptPosition, list[str]] = {
            "top": top_hazards,
            "chest": chest_hazards,
            "lower_chest": lower_chest_hazards,
            "upper_left": upper_left_hazards,
            "upper_right": upper_right_hazards,
        }
        for zone_name, z_hazards in hazards_by_zone.items():
            z_box = zone_boxes[zone_name]
            for occ_zone, occ_windows in occupied_by_zone.items():
                if not _boxes_intersect(z_box, zone_boxes[occ_zone]):
                    continue
                if any(
                    os_ms < cand_vi.end_ms and oe_ms > cand_vi.start_ms
                    for os_ms, oe_ms in occ_windows
                ):
                    z_hazards.append(f"occupied_card_zone:{occ_zone}")
                    break

        if prefer_upper_right and not upper_right_hazards:
            upper_left_hazards.append("left_shifted_face_mirror")
        req_pos: VisualInterruptPosition = cand_vi.position
        corner_order: tuple[VisualInterruptPosition, VisualInterruptPosition] = (
            ("upper_right", "upper_left") if prefer_upper_right else ("upper_left", "upper_right")
        )
        # On close-ups, chest-requested insight/stat cards prefer compact corner slots
        # whenever chest is obstructed so Gemini cards survive instead of falling back.
        chest_fallbacks: tuple[VisualInterruptPosition, ...] = (
            (*corner_order, "lower_chest", "top")
            if (not fully_covered_by_broll and is_closeup and parsed_card.kind in ("stat", "plain"))
            else ("top", "lower_chest", *corner_order)
        )
        fallback_order_map: dict[VisualInterruptPosition, tuple[VisualInterruptPosition, ...]] = {
            "top": ("chest", "lower_chest", *corner_order),
            "chest": chest_fallbacks,
            "lower_chest": ("chest", "top", *corner_order),
            "upper_left": ("upper_right", "top", "chest", "lower_chest"),
            "upper_right": ("upper_left", "top", "chest", "lower_chest"),
        }

        if not hazards_by_zone[req_pos]:
            return cand_vi, req_pos, "kept", "preferred_zone_clear", ()

        chosen_alt: VisualInterruptPosition | None = next(
            (cand for cand in fallback_order_map[req_pos] if not hazards_by_zone[cand]),
            None,
        )
        if chosen_alt is not None:
            moved_vi = VisualInterrupt(
                start_ms=cand_vi.start_ms,
                end_ms=cand_vi.end_ms,
                text_ckb=cand_vi.text_ckb,
                position=chosen_alt,
            )
            return (
                moved_vi,
                chosen_alt,
                "relocated",
                f"avoided_{req_pos}_collision",
                tuple(sorted(set(hazards_by_zone[req_pos]))),
            )

        all_col = tuple(
            sorted(
                set(
                    top_hazards
                    + chest_hazards
                    + lower_chest_hazards
                    + upper_left_hazards
                    + upper_right_hazards
                )
            )
        )
        return None, None, "suppressed", "all_card_zones_occluded", all_col

    for idx, vi in enumerate(interrupts):
        placed_vi, final_pos, action, reason, colliding = _try_place_card(vi)
        if placed_vi is None and reason in ("broll_active", "split_screen_active"):
            orig_reason = reason
            orig_colliding = colliding
            pending_windows = tuple((p.start_ms, p.end_ms) for p in interrupts[idx + 1 :])
            for delta_ms in (-1_200, 1_200, -1_500, 1_500):
                cand_s = vi.start_ms + delta_ms
                cand_e = vi.end_ms + delta_ms
                if cand_s < nudge_min_start_ms:
                    continue
                if delta_ms > 0 and (nudge_max_end_ms is None or cand_e > nudge_max_end_ms):
                    continue
                if nudge_max_end_ms is not None and cand_e > nudge_max_end_ms:
                    continue
                if any(p.start_ms < cand_e and p.end_ms > cand_s for p in placed):
                    continue
                if any(ps < cand_e and pe > cand_s for ps, pe in pending_windows):
                    continue
                nudged_input = VisualInterrupt(
                    start_ms=cand_s,
                    end_ms=cand_e,
                    text_ckb=vi.text_ckb,
                    position=vi.position,
                )
                n_vi, n_pos, _n_act, _n_reason, _n_col = _try_place_card(nudged_input)
                if n_vi is not None and n_pos is not None:
                    placed_vi = n_vi
                    final_pos = n_pos
                    action = "relocated"
                    reason = f"nudged_{delta_ms:+d}ms_avoided_{orig_reason}"
                    colliding = orig_colliding
                    break

        if placed_vi is not None and final_pos is not None:
            placed.append(placed_vi)
            occupied_by_zone[final_pos].append((placed_vi.start_ms, placed_vi.end_ms))
            decisions.append(
                OverlayCardDecision(
                    original_start_ms=vi.start_ms,
                    original_end_ms=vi.end_ms,
                    original_position=vi.position,
                    final_position=final_pos,
                    action=action,
                    reason=reason,
                    colliding_regions=colliding,
                )
            )
        else:
            decisions.append(
                OverlayCardDecision(
                    original_start_ms=vi.start_ms,
                    original_end_ms=vi.end_ms,
                    original_position=vi.position,
                    final_position=None,
                    action="suppressed",
                    reason=reason,
                    colliding_regions=colliding,
                )
            )

    return tuple(sorted(placed, key=lambda v: (v.start_ms, v.end_ms))), tuple(decisions)
