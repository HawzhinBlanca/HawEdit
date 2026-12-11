"""HawEdit V10.2 Component 2: Visual-Aware Saliency, Dual-Speaker Banter & Cut-Cover Choreography.

Upgrades visual awareness beyond static face boxes:
1. Shot-scale & dual-speaker banter profiling (``analyze_shot_visual_profiles``): classifies every
   shot as ``closeup``, ``medium``, ``wide_2shot``, or ``no_face`` and detects dual-speaker banter
   (host & guest both actively speaking within 1.5 s on a wide 2-shot) to emit 50/50 stacked
   vertical split-screen crops.
2. Hand-motion + face/headroom negative-space saliency (``measure_hand_motion_saliency``): checks
   real frame-difference gesture energy in the lower-chest band so Stat Cards and Top-PiP cards
   never collide with eyes, foreheads, gesturing hands, or captions.
3. Automatic cut-cover choreography (``choreograph_cut_covers``): covers mid-sentence semantic
   cuts (>= 250 ms removed on the same camera angle) with anchored B-roll cutaways, dual-speaker
   split-screen, or restrained punch-cuts.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from itertools import pairwise
from pathlib import Path
from typing import Any, Final, Literal

import cv2
import numpy as np
from numpy.typing import NDArray

from hawedit.atomic_fs import exclusive_file_lock
from hawedit.v8.asd import ActiveSpeakerScore, FaceDetectionFrame, LockedCropLike
from hawedit.v8.story_editor import VisualCue

__all__ = [
    "DEFAULT_GPU_VISUAL_PYTHON",
    "DEFAULT_TIMELENS2_DIR",
    "DEFAULT_VIDEOCHAT3_DIR",
    "MIN_LOCAL_VLM_FREE_VRAM_MIB",
    "CutCoverAction",
    "CutCoverKind",
    "SafeOverlayZone",
    "ShotScale",
    "ShotVisualProfile",
    "VisualAwareError",
    "VisualGroundings",
    "VlmBackend",
    "analyze_shot_visual_profiles",
    "apply_visual_groundings_to_profiles",
    "choreograph_cut_covers",
    "compute_two_person_split_crops",
    "detect_true_camera_angle_cuts_ms",
    "format_visual_groundings_for_director",
    "local_gpu_lock",
    "measure_hand_motion_saliency",
    "preflight_local_video_awareness",
    "protect_visual_gestures_in_cuts",
    "query_cuda_free_vram_mib",
    "resolve_local_visual_models",
    "resolve_vlm_backend",
    "run_local_video_awareness",
    "select_local_vlm_device",
]

VlmBackend = Literal["auto", "cuda-4b", "cactus-mirage", "off"]

DEFAULT_VIDEOCHAT3_DIR: Final[Path] = Path(r"D:\HawEdit-media\models\MCG-NJU__VideoChat3-4B")
DEFAULT_TIMELENS2_DIR: Final[Path] = Path(r"D:\HawEdit-media\models\MCG-NJU__TimeLens2-4B")
DEFAULT_GPU_VISUAL_PYTHON: Final[Path] = Path(
    r"D:\HawEdit-media\.gpu-visual-venv\Scripts\python.exe"
)
MIN_LOCAL_VLM_FREE_VRAM_MIB: Final[int] = 9_000


class VisualAwareError(RuntimeError):
    """Strict fail-stop error raised when requested local visual grounding cannot run."""


@dataclass(frozen=True, slots=True)
class VisualGroundings:
    """Grounded scene, gesture, and reaction evidence from §7 VideoChat3-4B and TimeLens2-4B."""

    sv6d_lines: tuple[str, ...]
    gesture_intervals_ms: tuple[tuple[int, int, str], ...]
    models_used: tuple[str, ...]
    reaction_intervals_ms: tuple[tuple[int, int, str], ...] = ()

    @property
    def all_protected_intervals_ms(self) -> tuple[tuple[int, int, str], ...]:
        return (*self.gesture_intervals_ms, *self.reaction_intervals_ms)

    def to_dict(self) -> dict[str, object]:
        return {
            "sv6d_lines": list(self.sv6d_lines),
            "gesture_intervals_ms": [
                {"start_ms": s, "end_ms": e, "label": lbl}
                for s, e, lbl in self.gesture_intervals_ms
            ],
            "reaction_intervals_ms": [
                {"start_ms": s, "end_ms": e, "label": lbl}
                for s, e, lbl in self.reaction_intervals_ms
            ],
            "models_used": list(self.models_used),
        }


ShotScale = Literal["closeup", "medium", "wide_2shot", "no_face"]
SafeOverlayZone = Literal["top", "chest", "top_pip"]
CutCoverKind = Literal["broll_fullscreen", "broll_pip", "stat_card", "split_screen", "punch_cut"]

_CLOSEUP_FACE_SHARE: Final[float] = 0.22
_MEDIUM_FACE_SHARE: Final[float] = 0.12
_HAND_GESTURE_ENERGY_THRESHOLD: Final[float] = 0.14
_DEFAULT_BANTER_WINDOW_MS: Final[int] = 1_500
_DEFAULT_BANTER_MIN_DUR_MS: Final[int] = 1_500
_SAME_SHOT_CUT_MARGIN_MS: Final[int] = 350


@dataclass(frozen=True, slots=True)
class ShotVisualProfile:
    """Visual scene intelligence for one locked crop shot window."""

    start_ms: int
    end_ms: int
    shot_scale: ShotScale
    track_ids: tuple[int, ...]
    dual_active_banter: bool
    hand_motion_energy: float
    safe_overlay_zone: SafeOverlayZone
    split_crops: tuple[tuple[int, int, int, int], tuple[int, int, int, int]] | None = None

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms


@dataclass(frozen=True, slots=True)
class CutCoverAction:
    """Visual cover decision concealing a mid-sentence semantic cut cleanly."""

    at_ms: int
    start_ms: int
    end_ms: int
    kind: CutCoverKind
    reason: str
    cue_index: int | None = None


def compute_two_person_split_crops(
    left_cx: float,
    left_cy: float,
    left_h: float,
    right_cx: float,
    right_cy: float,
    right_h: float,
    source_width: int,
    source_height: int,
) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]]:
    """Compute exact 9:8 ``(x, y, w, h)`` top/bottom crop boxes for 1080x1920 50/50 split-screen."""
    if source_width < 2 or source_height < 2:
        raise ValueError(
            f"source dimensions must be at least 2x2 for even split crops: "
            f"{source_width}x{source_height}"
        )

    # Target pane aspect ratio is 1080 / 960 = 9 / 8 = 1.125.
    target_ar = 9.0 / 8.0
    # Prevent horizontal overlap between left & right panes when two speakers sit apart.
    horiz_sep = abs(right_cx - left_cx)
    max_pane_w = (
        max(int(round(source_height * 0.34 * target_ar)), int(round(horiz_sep * 0.92)))
        if horiz_sep >= source_width * 0.18
        else source_width
    )
    # Harmonize vertical scale so neither speaker looks tiny next to a close-up partner.
    raw_h_l = max(source_height * 0.34, min(source_height, max(1.0, left_h) / 0.34))
    raw_h_r = max(source_height * 0.34, min(source_height, max(1.0, right_h) / 0.34))
    min_h = min(raw_h_l, raw_h_r)
    balanced_h_l = min(raw_h_l, min_h * 1.25)
    balanced_h_r = min(raw_h_r, min_h * 1.25)

    def _one_crop(cx: float, cy: float, target_h: float) -> tuple[int, int, int, int]:
        desired_h = int(round(max(source_height * 0.34, min(source_height, target_h))))
        desired_w = int(round(desired_h * target_ar))
        if desired_w > min(source_width, max_pane_w):
            desired_w = min(source_width, max_pane_w)
            desired_h = int(round(desired_w / target_ar))
        crop_w = max(2, min(source_width, desired_w - (desired_w % 2)))
        crop_h = max(2, min(source_height, desired_h - (desired_h % 2)))
        # Place eyes near upper 38% of each 9:8 pane.
        x = max(0, min(source_width - crop_w, int(round(cx - crop_w * 0.5))))
        y = max(0, min(source_height - crop_h, int(round(cy - crop_h * 0.38))))
        return (x, y, crop_w, crop_h)

    return (
        _one_crop(left_cx, left_cy, balanced_h_l),
        _one_crop(right_cx, right_cy, balanced_h_r),
    )


def _extract_hand_roi(
    frame: NDArray[Any],
    face_cy_norm: float,
    face_h_norm: float,
) -> np.ndarray[tuple[int, ...], np.dtype[np.float32]] | None:
    if frame.ndim == 3:
        gray_2d = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    elif frame.ndim == 2:
        gray_2d = frame
    else:
        return None
    h, w = gray_2d.shape[:2]
    if h <= 0 or w <= 0:
        return None
    y0_norm = min(0.75, max(0.35, face_cy_norm + face_h_norm * 0.70))
    y1_norm = min(0.92, max(y0_norm + 0.10, 0.86))
    iy0, iy1 = int(h * y0_norm), max(int(h * y0_norm) + 1, int(h * y1_norm))
    ix0, ix1 = int(w * 0.15), max(int(w * 0.15) + 1, int(w * 0.85))
    roi = gray_2d[iy0:iy1, ix0:ix1].astype(np.float32)
    roi /= 255.0
    return roi


def _measure_hand_motion_from_ram(
    frames_gray: Mapping[int, NDArray[np.uint8]] | Sequence[NDArray[np.uint8]],
    start_ms: int,
    end_ms: int,
    face_cy_norm: float,
    face_h_norm: float,
    *,
    max_samples: int,
    frames_fps: float | None,
) -> float | None:
    """Measure hand-motion saliency from pre-decoded RAM frames; returns None if unusable."""
    if not frames_gray:
        return None
    n_samples = max(2, min(max_samples, (end_ms - start_ms) // 250 + 1))
    step_ms = max(100, (end_ms - start_ms) // n_samples)
    has_valid_fps = frames_fps is not None and math.isfinite(frames_fps) and frames_fps > 0.0
    sampled_frames: list[NDArray[np.uint8]] = []

    if isinstance(frames_gray, Mapping):
        if has_valid_fps:
            assert frames_fps is not None
            sorted_keys = sorted(frames_gray.keys())
            start_f = max(0, int(round(start_ms * frames_fps / 1000.0)))
            end_f = max(start_f, int(round((end_ms - 1) * frames_fps / 1000.0)))
            in_window = [k for k in sorted_keys if start_f <= k <= end_f]
            last_key: int | None = None
            for idx in range(n_samples):
                t_ms = min(end_ms - 1, start_ms + idx * step_ms)
                target_f = max(0, int(round(t_ms * frames_fps / 1000.0)))
                chosen_k: int | None = None
                if target_f in frames_gray:
                    chosen_k = target_f
                elif in_window:
                    chosen_k = min(in_window, key=lambda k: abs(k - target_f))
                if chosen_k is None or chosen_k == last_key:
                    continue
                last_key = chosen_k
                sampled_frames.append(frames_gray[chosen_k])
        else:
            # Timestamp-keyed (ms) RAM frame cache.
            in_window_ms = sorted(k for k in frames_gray if start_ms <= k < end_ms)
            if len(in_window_ms) > n_samples:
                idxs = [
                    round(i * (len(in_window_ms) - 1) / float(n_samples - 1))
                    for i in range(n_samples)
                ]
                in_window_ms = [in_window_ms[i] for i in dict.fromkeys(idxs)]
            sampled_frames.extend(frames_gray[k] for k in in_window_ms)
    else:
        if not has_valid_fps:
            return None
        assert frames_fps is not None
        n_total = len(frames_gray)
        last_idx: int | None = None
        for idx in range(n_samples):
            t_ms = min(end_ms - 1, start_ms + idx * step_ms)
            frame_idx = max(0, int(round(t_ms * frames_fps / 1000.0)))
            if frame_idx == last_idx or not (0 <= frame_idx < n_total):
                continue
            last_idx = frame_idx
            sampled_frames.append(frames_gray[frame_idx])

    prev_roi: np.ndarray[tuple[int, ...], np.dtype[np.float32]] | None = None
    diffs: list[float] = []
    for frame in sampled_frames:
        roi = _extract_hand_roi(frame, face_cy_norm, face_h_norm)
        if roi is None:
            continue
        if prev_roi is not None and prev_roi.shape == roi.shape:
            diffs.append(float(np.mean(np.abs(roi - prev_roi))))
        prev_roi = roi
    if not diffs:
        return 0.0
    return round(min(1.0, max(0.0, float(np.mean(diffs)) / 0.12)), 4)


def measure_hand_motion_saliency(
    proxy_mp4: Path | None,
    start_ms: int,
    end_ms: int,
    face_cy_norm: float,
    face_h_norm: float,
    *,
    max_samples: int = 8,
    frames_gray: Mapping[int, NDArray[np.uint8]] | Sequence[NDArray[np.uint8]] | None = None,
    frames_fps: float | None = None,
) -> float:
    """Measure normalized hand/gesture motion energy in the lower-chest band ``[0.0, 1.0]``."""
    if end_ms <= start_ms:
        return 0.0
    if frames_gray is not None:
        ram_energy = _measure_hand_motion_from_ram(
            frames_gray,
            start_ms,
            end_ms,
            face_cy_norm,
            face_h_norm,
            max_samples=max_samples,
            frames_fps=frames_fps,
        )
        if ram_energy is not None:
            return ram_energy
    if proxy_mp4 is None or not proxy_mp4.is_file():
        return 0.0
    cap = cv2.VideoCapture(str(proxy_mp4))
    try:
        if not cap.isOpened():
            raise VisualAwareError(
                f"OpenCV could not open proxy video for hand-motion saliency: {proxy_mp4}"
            )
        fps = float(cap.get(cv2.CAP_PROP_FPS))
        if not math.isfinite(fps) or fps <= 0.0:
            raise VisualAwareError(
                f"Invalid FPS ({fps!r}) in proxy video for hand-motion saliency: {proxy_mp4}"
            )
        n_samples = max(2, min(max_samples, (end_ms - start_ms) // 250 + 1))
        step_ms = max(100, (end_ms - start_ms) // n_samples)
        prev_roi: np.ndarray[tuple[int, ...], np.dtype[np.float32]] | None = None
        last_frame_idx: int | None = None
        diffs: list[float] = []
        for idx in range(n_samples):
            t_ms = min(end_ms - 1, start_ms + idx * step_ms)
            frame_idx = max(0, int(round(t_ms * fps / 1000.0)))
            if frame_idx == last_frame_idx:
                continue
            last_frame_idx = frame_idx
            cap.set(cv2.CAP_PROP_POS_FRAMES, float(frame_idx))
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            gray = _extract_hand_roi(frame, face_cy_norm, face_h_norm)
            if gray is None:
                continue
            if prev_roi is not None and prev_roi.shape == gray.shape:
                diffs.append(float(np.mean(np.abs(gray - prev_roi))))
            prev_roi = gray
        if not diffs:
            return 0.0
        # Map mean frame delta [0.00..0.12] -> [0.0..1.0].
        return round(min(1.0, max(0.0, float(np.mean(diffs)) / 0.12)), 4)
    finally:
        cap.release()


def _detect_dual_active_banter(
    shot_scores: Sequence[ActiveSpeakerScore],
    *,
    banter_window_ms: int,
) -> tuple[bool, tuple[int, int] | None]:
    """Return True when >= 2 distinct tracks both speak actively within ``banter_window_ms``."""
    speaking_by_track: dict[int, list[int]] = {}
    for sc in shot_scores:
        active = sc.is_speaking or (
            sc.score >= 0.0 if sc.backend == "light_asd_onnx" else sc.score >= 0.20
        )
        if active:
            speaking_by_track.setdefault(sc.track_id, []).append(sc.at_ms)

    if len(speaking_by_track) < 2:
        return False, None

    # Sort tracks by total active frames descending and test top two for overlapping banter.
    ranked = sorted(speaking_by_track.items(), key=lambda kv: -len(kv[1]))
    t_a, times_a = ranked[0]
    t_b, times_b = ranked[1]
    if len(times_a) < 2 or len(times_b) < 2:
        return False, None
    for ta in times_a:
        if any(abs(ta - tb) <= banter_window_ms for tb in times_b):
            return True, (t_a, t_b)
    return False, None


def analyze_shot_visual_profiles(
    detections: Sequence[FaceDetectionFrame],
    scores: Sequence[ActiveSpeakerScore],
    locked_crops: Sequence[LockedCropLike],
    *,
    source_width: int,
    source_height: int,
    proxy_width: int | None = None,
    proxy_height: int | None = None,
    proxy_mp4: Path | None = None,
    frames_gray: Mapping[int, NDArray[np.uint8]] | Sequence[NDArray[np.uint8]] | None = None,
    frames_fps: float | None = None,
    banter_window_ms: int = _DEFAULT_BANTER_WINDOW_MS,
    banter_min_duration_ms: int = _DEFAULT_BANTER_MIN_DUR_MS,
) -> tuple[ShotVisualProfile, ...]:
    """Compute shot-scale, banter split-screen, and negative-space overlay profiles per shot."""
    if not locked_crops:
        return ()

    p_w = float(proxy_width if proxy_width and proxy_width > 0 else source_width)
    p_h = float(proxy_height if proxy_height and proxy_height > 0 else source_height)
    sx = source_width / p_w
    sy = source_height / p_h

    profiles: list[ShotVisualProfile] = []
    for crop in locked_crops:
        shot_dets = [d for d in detections if crop.start_ms <= d.at_ms < crop.end_ms]
        shot_scores = [s for s in scores if crop.start_ms <= s.at_ms < crop.end_ms]
        track_counts: dict[int, int] = {}
        dets_by_time: dict[int, set[int]] = {}
        for d in shot_dets:
            track_counts[d.track_id] = track_counts.get(d.track_id, 0) + 1
            dets_by_time.setdefault(d.at_ms, set()).add(d.track_id)
        persistent_tracks = tuple(
            tid for tid, cnt in sorted(track_counts.items()) if cnt >= max(2, len(shot_dets) // 12)
        )
        min_coexist = max(2, math.ceil(len(dets_by_time) * 0.60)) if dets_by_time else 2

        def _is_true_coexisting_pair(
            ta: int,
            tb: int,
            *,
            _by_t: dict[int, set[int]] = dets_by_time,
            _dets: list[FaceDetectionFrame] = shot_dets,
            _min_c: int = min_coexist,
        ) -> bool:
            coexist = sum(1 for tids in _by_t.values() if ta in tids and tb in tids)
            if coexist < _min_c:
                return False
            xs_a = [d.cx * sx for d in _dets if d.track_id == ta]
            xs_b = [d.cx * sx for d in _dets if d.track_id == tb]
            if not xs_a or not xs_b:
                return False
            return abs(float(np.median(xs_a)) - float(np.median(xs_b))) >= source_width * 0.22

        # Only classify a window as wide_2shot when >= 2 tracks simultaneously co-exist in >= 60%
        # of sampled frames on opposite sides of the frame — never across sequential 1-face cuts.
        coexisting_pair: tuple[int, int] | None = None
        for i_a in range(len(persistent_tracks)):
            for i_b in range(i_a + 1, len(persistent_tracks)):
                ta, tb = persistent_tracks[i_a], persistent_tracks[i_b]
                if _is_true_coexisting_pair(ta, tb):
                    coexisting_pair = (ta, tb)
                    break
            if coexisting_pair is not None:
                break

        face_share = crop.face_height_px / float(max(1, source_height))

        if crop.face_height_px <= 0 and not persistent_tracks:
            shot_scale: ShotScale = "no_face"
        elif coexisting_pair is not None:
            shot_scale = "wide_2shot"
        elif face_share >= _CLOSEUP_FACE_SHARE:
            shot_scale = "closeup"
        elif face_share >= _MEDIUM_FACE_SHARE:
            shot_scale = "medium"
        else:
            shot_scale = "medium"

        dual_banter = False
        split_crops: tuple[tuple[int, int, int, int], tuple[int, int, int, int]] | None = None
        if shot_scale == "wide_2shot" and (crop.end_ms - crop.start_ms) >= banter_min_duration_ms:
            is_banter, pair = _detect_dual_active_banter(
                shot_scores, banter_window_ms=banter_window_ms
            )
            crop_pair = (
                pair
                if (is_banter and pair is not None and _is_true_coexisting_pair(pair[0], pair[1]))
                else coexisting_pair
            )
            if crop_pair is not None:
                ta, tb = crop_pair
                dets_a = [d for d in shot_dets if d.track_id == ta]
                dets_b = [d for d in shot_dets if d.track_id == tb]
                if dets_a and dets_b:
                    cx_a = float(np.median([d.cx for d in dets_a])) * sx
                    cy_a = float(np.median([d.cy for d in dets_a])) * sy
                    h_a = float(np.median([d.h for d in dets_a])) * sy
                    cx_b = float(np.median([d.cx for d in dets_b])) * sx
                    cy_b = float(np.median([d.cy for d in dets_b])) * sy
                    h_b = float(np.median([d.h for d in dets_b])) * sy
                    # Order consistently: left speaker on top, right speaker on bottom.
                    if cx_a <= cx_b:
                        left, right = (cx_a, cy_a, h_a), (cx_b, cy_b, h_b)
                    else:
                        left, right = (cx_b, cy_b, h_b), (cx_a, cy_a, h_a)
                    split_crops = compute_two_person_split_crops(
                        left[0],
                        left[1],
                        left[2],
                        right[0],
                        right[1],
                        right[2],
                        source_width,
                        source_height,
                    )
                    if is_banter:
                        dual_banter = True

        face_cy_norm = (
            crop.face_center_y_px / float(max(1, source_height))
            if crop.face_height_px > 0
            else 0.35
        )
        hand_energy = (
            measure_hand_motion_saliency(
                proxy_mp4,
                crop.start_ms,
                crop.end_ms,
                face_cy_norm,
                face_share,
                frames_gray=frames_gray,
                frames_fps=frames_fps,
            )
            if (proxy_mp4 is not None or frames_gray is not None)
            else 0.0
        )

        # Negative-space overlay zone routing: avoid eyes/hair AND active hand gestures.
        if shot_scale == "closeup":
            safe_zone: SafeOverlayZone = (
                "top_pip" if hand_energy >= _HAND_GESTURE_ENERGY_THRESHOLD else "chest"
            )
        else:
            safe_zone = "top"

        profiles.append(
            ShotVisualProfile(
                start_ms=crop.start_ms,
                end_ms=crop.end_ms,
                shot_scale=shot_scale,
                track_ids=persistent_tracks,
                dual_active_banter=dual_banter,
                hand_motion_energy=hand_energy,
                safe_overlay_zone=safe_zone,
                split_crops=split_crops,
            )
        )

    return tuple(profiles)


def detect_true_camera_angle_cuts_ms(
    locked_crops: Sequence[LockedCropLike],
    *,
    source_width: int,
    source_height: int,
    shot_profiles: Sequence[ShotVisualProfile] = (),
    fallback_shot_cuts_ms: Sequence[int] = (),
    semantic_cut_times_ms: Sequence[tuple[int, int]] = (),
) -> tuple[int, ...]:
    """Return timestamps of genuine camera-angle cuts, excluding same-angle jump cuts."""
    angle_cuts: set[int] = set()
    ordered_crops = sorted(locked_crops, key=lambda c: (c.start_ms, c.end_ms))

    def _profile_for(crop: LockedCropLike) -> ShotVisualProfile | None:
        if not shot_profiles:
            return None
        mid = (crop.start_ms + crop.end_ms) // 2
        return next((p for p in shot_profiles if p.start_ms <= mid < p.end_ms), None)

    for prev_c, curr_c in pairwise(ordered_crops):
        cut_ms = int(curr_c.start_ms)
        if cut_ms <= 0:
            continue
        dx_angle = source_width > 0 and abs(curr_c.focus_x_px - prev_c.focus_x_px) >= int(
            round(source_width * 0.14)
        )
        face_toggle = (prev_c.face_height_px > 0) != (curr_c.face_height_px > 0)
        scale_jump = (
            prev_c.face_height_px > 0
            and curr_c.face_height_px > 0
            and abs(curr_c.face_height_px - prev_c.face_height_px)
            / float(max(prev_c.face_height_px, curr_c.face_height_px))
            >= 0.25
        )
        prev_prof = _profile_for(prev_c)
        curr_prof = _profile_for(curr_c)
        profile_change = (
            prev_prof is not None
            and curr_prof is not None
            and prev_prof.shot_scale != curr_prof.shot_scale
        )
        if dx_angle or face_toggle or scale_jump or profile_change:
            angle_cuts.add(cut_ms)

    # Keep non-seam studio cuts from fallback_shot_cuts_ms while never letting a same-angle
    # semantic jump cut cancel itself out just because it crossed proxy scene-diff threshold.
    seam_times = tuple(int(t) for t, rem in semantic_cut_times_ms if abs(rem) >= 250)
    for sc in fallback_shot_cuts_ms:
        sc_ms = int(sc)
        if sc_ms <= 0:
            continue
        if any(abs(sc_ms - st) <= _SAME_SHOT_CUT_MARGIN_MS for st in seam_times):
            continue
        angle_cuts.add(sc_ms)

    return tuple(sorted(angle_cuts))


def choreograph_cut_covers(
    semantic_cut_times_ms: Sequence[tuple[int, int]],
    shot_profiles: Sequence[ShotVisualProfile],
    visual_cues: Sequence[VisualCue],
    word_idx_to_output_ms: Mapping[int, int],
    *,
    duration_ms: int,
    existing_shot_cuts_ms: Sequence[int] = (),
    max_punch_cuts: int = 3,
    min_punch_spacing_ms: int = 4_500,
) -> tuple[CutCoverAction, ...]:
    """Assign visual cover actions over mid-sentence semantic jump-cuts on the same camera angle."""
    if not semantic_cut_times_ms or duration_ms <= 0:
        return ()

    actions: list[CutCoverAction] = []
    used_cues: set[int] = set()
    punch_candidates: list[tuple[int, int]] = []

    for cut_ms, removed_ms in sorted(semantic_cut_times_ms, key=lambda pair: pair[0]):
        if abs(removed_ms) < 250 or cut_ms <= 600 or cut_ms >= duration_ms - 800:
            continue
        # If a real camera angle cut already happens within +-350 ms, no jump-cut cover needed.
        if any(abs(cut_ms - sc) <= _SAME_SHOT_CUT_MARGIN_MS for sc in existing_shot_cuts_ms):
            continue

        # 1. Prefer an anchored B-roll visual cue within +-2.5 s to cover the cut cleanly.
        best_cue_idx: int | None = None
        best_dist = 2_501
        for c_idx, cue in enumerate(visual_cues):
            if c_idx in used_cues or cue.layout not in ("broll_fullscreen", "broll_pip"):
                continue
            anchor_ms = word_idx_to_output_ms.get(cue.anchor_word_idx)
            if anchor_ms is None:
                continue
            dist = abs(anchor_ms - cut_ms)
            if dist < best_dist:
                best_dist = dist
                best_cue_idx = c_idx

        if best_cue_idx is not None:
            cue = visual_cues[best_cue_idx]
            cov_start = max(500, cut_ms - 450)
            cov_end = min(duration_ms - 400, cov_start + cue.duration_ms)
            if cov_end > cut_ms + 400:
                used_cues.add(best_cue_idx)
                cover_kind: CutCoverKind = (
                    "broll_fullscreen" if cue.layout == "broll_fullscreen" else "broll_pip"
                )
                actions.append(
                    CutCoverAction(
                        at_ms=cut_ms,
                        start_ms=cov_start,
                        end_ms=cov_end,
                        kind=cover_kind,
                        reason=f"B-roll covers {removed_ms} ms semantic cut ({cue.query_en})",
                        cue_index=best_cue_idx,
                    )
                )
                continue

        # 2. If this shot is a dual-active wide banter shot, prefer split-screen cover.
        prof = next(
            (p for p in shot_profiles if p.start_ms <= cut_ms < p.end_ms),
            None,
        )
        if prof is not None and prof.dual_active_banter:
            actions.append(
                CutCoverAction(
                    at_ms=cut_ms,
                    start_ms=prof.start_ms,
                    end_ms=prof.end_ms,
                    kind="split_screen",
                    reason=f"Dual-speaker banter 50/50 split covers {removed_ms} ms semantic cut",
                )
            )
            continue

        punch_candidates.append((cut_ms, removed_ms))

    # 3. Prioritize largest unmasked jump cuts for restrained punch-cut toggles.
    punch_times: list[int] = []
    for cut_ms, removed_ms in sorted(punch_candidates, key=lambda pair: (-abs(pair[1]), pair[0])):
        if len(punch_times) >= max_punch_cuts:
            break
        if any(abs(cut_ms - pt) < min_punch_spacing_ms for pt in punch_times):
            continue
        p_end = min(duration_ms - 300, cut_ms + 2_600)
        if p_end >= cut_ms + 1_800:
            punch_times.append(cut_ms)
            actions.append(
                CutCoverAction(
                    at_ms=cut_ms,
                    start_ms=cut_ms,
                    end_ms=p_end,
                    kind="punch_cut",
                    reason=f"Restrained 1.12x punch-cut masks {removed_ms} ms semantic cut",
                )
            )

    actions.sort(key=lambda a: (a.at_ms, a.start_ms))
    return tuple(actions)


def resolve_local_visual_models(
    *,
    videochat3_dir: Path | None = None,
    timelens2_dir: Path | None = None,
    gpu_python: Path | None = None,
) -> tuple[Path | None, Path | None, Path | None]:
    """Locate pinned §7 VideoChat3-4B / TimeLens2-4B checkpoints and CUDA worker Python."""
    vc_env = os.environ.get("HAWEDIT_VIDEOCHAT3_DIR", "").strip()
    tl_env = os.environ.get("HAWEDIT_TIMELENS2_DIR", "").strip()
    py_env = os.environ.get("HAWEDIT_GPU_PYTHON", "").strip()
    repo_root = Path(__file__).resolve().parents[3]

    def _pick_model_dir(
        explicit: Path | None, env_val: str, name: str, fallback: Path
    ) -> Path | None:
        if explicit is not None:
            ok = explicit.is_dir() and (explicit / "config.json").is_file()
            return explicit if ok else None
        if env_val:
            cand = Path(env_val)
            return cand if (cand.is_dir() and (cand / "config.json").is_file()) else None
        for cand in (repo_root / "models" / name, Path.cwd() / "models" / name, fallback):
            if cand.is_dir() and (cand / "config.json").is_file():
                return cand
        return None

    def _pick_gpu_python(explicit: Path | None, env_val: str, fallback: Path) -> Path | None:
        if explicit is not None:
            return explicit if explicit.is_file() else None
        if env_val:
            cand = Path(env_val)
            return cand if cand.is_file() else None
        rel = Path("Scripts/python.exe") if os.name == "nt" else Path("bin/python")
        candidates = (
            repo_root / ".gpu-visual-venv" / rel,
            Path.cwd() / ".gpu-visual-venv" / rel,
            fallback,
        )
        for cand in candidates:
            if cand.is_file():
                return cand
        return None

    vc_ok = _pick_model_dir(
        videochat3_dir, vc_env, "MCG-NJU__VideoChat3-4B", DEFAULT_VIDEOCHAT3_DIR
    )
    tl_ok = _pick_model_dir(timelens2_dir, tl_env, "MCG-NJU__TimeLens2-4B", DEFAULT_TIMELENS2_DIR)
    py_ok = _pick_gpu_python(gpu_python, py_env, DEFAULT_GPU_VISUAL_PYTHON)
    return vc_ok, tl_ok, py_ok


def resolve_vlm_backend(
    requested: VlmBackend = "auto",
    *,
    device: str = "auto",
    videochat3_dir: Path | None = None,
    timelens2_dir: Path | None = None,
    gpu_python: Path | None = None,
    min_free_vram_mib: int = MIN_LOCAL_VLM_FREE_VRAM_MIB,
    free_vram_by_gpu: Mapping[int, int] | None = None,
    mirage_weights: Path | None = None,
    strict: bool = False,
) -> Literal["cuda-4b", "cactus-mirage", "off"]:
    """Resolve the active local VLM backend explicitly at preflight (zero silent mid-run fallback).

    - ``"off"``: disabled explicitly.
    - ``"cuda-4b"``: strictly requires VideoChat3-4B / TimeLens2-4B + CUDA VRAM headroom.
    - ``"cactus-mirage"``: strictly requires SHA-256-verified Cactus Mirage CPU runtime.
    - ``"auto"``: prefers ``"cuda-4b"`` when verified healthy, else ``"cactus-mirage"`` when
      staged, else raises ``VisualAwareError`` if ``strict=True`` or returns ``"off"``.
    """
    from hawedit.v8.cactus_mirage import CactusMirageError, preflight_cactus_mirage

    if requested not in ("auto", "cuda-4b", "cactus-mirage", "off"):
        raise VisualAwareError(f"Unsupported vlm_backend: {requested!r}")
    if requested == "off":
        return "off"
    if requested == "cuda-4b":
        preflight_local_video_awareness(
            videochat3_dir=videochat3_dir,
            timelens2_dir=timelens2_dir,
            gpu_python=gpu_python,
            device=device,
            min_free_vram_mib=min_free_vram_mib,
            free_vram_by_gpu=free_vram_by_gpu,
        )
        return "cuda-4b"
    if requested == "cactus-mirage":
        try:
            preflight_cactus_mirage(weights_path=mirage_weights)
        except CactusMirageError as exc:
            raise VisualAwareError(str(exc)) from exc
        return "cactus-mirage"

    # requested == "auto"
    cuda_err: str | None = None
    try:
        preflight_local_video_awareness(
            videochat3_dir=videochat3_dir,
            timelens2_dir=timelens2_dir,
            gpu_python=gpu_python,
            device=device,
            min_free_vram_mib=min_free_vram_mib,
            free_vram_by_gpu=free_vram_by_gpu,
        )
        return "cuda-4b"
    except VisualAwareError as exc:
        cuda_err = str(exc)
    try:
        preflight_cactus_mirage(weights_path=mirage_weights)
        return "cactus-mirage"
    except CactusMirageError as exc:
        if strict:
            raise VisualAwareError(
                f"vlm_backend='auto' found neither CUDA 4B VLM ({cuda_err}) "
                f"nor staged Cactus Mirage ({exc})"
            ) from exc
        return "off"


def preflight_local_video_awareness(
    *,
    videochat3_dir: Path | None = None,
    timelens2_dir: Path | None = None,
    gpu_python: Path | None = None,
    device: str = "auto",
    min_free_vram_mib: int = MIN_LOCAL_VLM_FREE_VRAM_MIB,
    free_vram_by_gpu: Mapping[int, int] | None = None,
) -> tuple[Path | None, Path | None, Path, str]:
    """Fail fast before ASR/LLM work if local §7 VLM checkpoints or VRAM are missing."""
    vc_ok, tl_ok, py_ok = resolve_local_visual_models(
        videochat3_dir=videochat3_dir, timelens2_dir=timelens2_dir, gpu_python=gpu_python
    )
    if py_ok is None or (vc_ok is None and tl_ok is None):
        raise VisualAwareError(
            "Local §7 visual awareness requested but checkpoints/CUDA worker missing "
            f"(videochat3={vc_ok}, timelens2={tl_ok}, gpu_python={py_ok})"
        )
    chosen_device = select_local_vlm_device(
        device, min_free_mib=min_free_vram_mib, free_vram_by_gpu=free_vram_by_gpu
    )
    return vc_ok, tl_ok, py_ok, chosen_device


def query_cuda_free_vram_mib(*, timeout_s: float = 5.0) -> dict[int, int]:
    """Query free CUDA VRAM (MiB) per GPU via ``nvidia-smi`` without loading PyTorch."""
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,memory.free", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout_s,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if proc.returncode != 0:
        return {}
    result: dict[int, int] = {}
    for raw_line in proc.stdout.splitlines():
        parts = [p.strip() for p in raw_line.split(",")]
        if len(parts) != 2:
            continue
        try:
            idx = int(parts[0])
            free_mib = int(float(parts[1]))
        except ValueError:
            continue
        result[idx] = free_mib
    return result


@contextmanager
def local_gpu_lock(
    device_label: str = "worker",
    *,
    timeout_s: float = 300.0,
    error_cls: type[Exception] = VisualAwareError,
) -> Iterator[None]:
    """Serialize heavy local GPU workers across concurrent operators to prevent CUDA OOM."""
    safe = re.sub(r"[^a-zA-Z0-9_.-]+", "_", device_label.strip().lower() or "worker")
    lock_path = Path(tempfile.gettempdir()) / "hawedit-gpu-locks" / f"gpu-{safe}.lock"
    with exclusive_file_lock(
        lock_path,
        label=f"local GPU worker lock ({safe})",
        error_cls=error_cls,
        timeout_s=timeout_s,
        create_parent=True,
    ):
        yield


def select_local_vlm_device(
    device: str = "auto",
    *,
    min_free_mib: int = MIN_LOCAL_VLM_FREE_VRAM_MIB,
    free_vram_by_gpu: Mapping[int, int] | None = None,
) -> str:
    """Pick a CUDA device meeting the VRAM headroom floor, or raise ``VisualAwareError`` (D-401)."""
    if min_free_mib < 0:
        raise VisualAwareError(f"min_free_mib must be non-negative, got {min_free_mib}")
    vram = dict(free_vram_by_gpu) if free_vram_by_gpu is not None else query_cuda_free_vram_mib()
    spec = device.strip().lower() or "auto"

    if spec == "auto":
        if not vram:
            raise VisualAwareError(
                "Cannot auto-select local VLM CUDA device: nvidia-smi returned no GPU telemetry"
            )
        # Prefer the GPU with the most free VRAM; on ties prefer higher index (leaving GPU 0 free).
        best_idx, best_free = max(vram.items(), key=lambda kv: (kv[1], kv[0]))
        if best_free < min_free_mib:
            raise VisualAwareError(
                f"Insufficient CUDA VRAM for local VLM: need >= {min_free_mib} MiB, "
                f"available={vram}"
            )
        return f"cuda:{best_idx}"

    if spec.startswith("cuda:"):
        try:
            req_idx = int(spec.split(":", 1)[1])
        except ValueError as exc:
            raise VisualAwareError(f"Invalid CUDA device specifier: {device!r}") from exc
        if req_idx < 0:
            raise VisualAwareError(f"Invalid CUDA device specifier (negative index): {device!r}")
        if not vram:
            if min_free_mib > 0:
                raise VisualAwareError(
                    f"Cannot verify CUDA VRAM on {device!r}: nvidia-smi returned no GPU telemetry"
                )
        else:
            avail = vram.get(req_idx)
            if avail is None:
                raise VisualAwareError(
                    f"Requested CUDA device {device!r} not found in nvidia-smi telemetry: {vram}"
                )
            if avail < min_free_mib:
                raise VisualAwareError(
                    f"Insufficient CUDA VRAM on {device!r}: {avail} MiB free < "
                    f"{min_free_mib} MiB required"
                )
        return f"cuda:{req_idx}"

    raise VisualAwareError(f"Unsupported local VLM device specifier: {device!r}")


_LOCAL_GPU_GROUNDING_WORKER: Final[str] = r"""
import gc, json, math, sys
from pathlib import Path
import cv2
import torch
from PIL import Image
from transformers import (
    AutoConfig,
    AutoModelForCausalLM,
    AutoModelForImageTextToText,
    AutoProcessor,
)

req = json.loads(sys.stdin.read())
video_path = Path(req["video_mp4"])
duration_s = max(0.5, float(req["duration_ms"]) / 1000.0)
device = req.get("device", "cuda:1")
vc_dir = req.get("videochat3_dir")
tl_dir = req.get("timelens2_dir")
gesture_query = req.get(
    "gesture_query",
    req.get("query", "speaker gesturing expressively with hands or pointing"),
)
reaction_query = req.get(
    "reaction_query",
    "person laughing, smiling broadly, or reacting with surprise",
)

cap = cv2.VideoCapture(str(video_path))
total_f = max(1, int(cap.get(cv2.CAP_PROP_FRAME_COUNT)))
# Multiple of 4 satisfies both TimeLens2 (patch=2) and VideoChat3 (patch=4) cleanly.
n_frames = max(4, min(16, (int(round(duration_s * 0.8)) // 4) * 4 or 4))
frames = []
for i in range(n_frames):
    idx = min(total_f - 1, int(round(i * (total_f - 1) / max(1, n_frames - 1))))
    cap.set(cv2.CAP_PROP_POS_FRAMES, float(idx))
    ok, bgr = cap.read()
    if ok and bgr is not None:
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        h, w = rgb.shape[:2]
        # Align dimensions to multiples of 32 for Qwen3-VL / VideoChat3 patch grids.
        # Cap at 384 px so 8-frame VideoChat3-4B stays safely inside 16 GiB VRAM on Windows WDDM.
        tw = max(128, min(384, (w // 32) * 32))
        th = max(128, min(384, (int(round(h * tw / max(1, w))) // 32) * 32))
        rgb = cv2.resize(rgb, (tw, th), interpolation=cv2.INTER_AREA)
        frames.append(Image.fromarray(rgb))
cap.release()
while len(frames) > 4 and len(frames) % 4 != 0:
    frames.pop()

out = {
    "sv6d_lines": [],
    "gesture_intervals_ms": [],
    "reaction_intervals_ms": [],
    "models_used": [],
}
if len(frames) < 4:
    raise RuntimeError(
        f"Decoded only {len(frames)} frame(s) from {video_path}; need >= 4 frames for local VLM"
    )

if not torch.cuda.is_available():
    raise RuntimeError("CUDA is unavailable in GPU visual grounding worker")
if not isinstance(device, str) or not device.startswith("cuda:"):
    raise RuntimeError(f"Unsupported CUDA device in GPU visual grounding worker: {device!r}")
try:
    dev_idx = int(device.split(":", 1)[1])
except ValueError as exc:
    raise RuntimeError(f"Invalid CUDA device in GPU visual grounding worker: {device!r}") from exc
if dev_idx < 0 or dev_idx >= torch.cuda.device_count():
    raise RuntimeError(
        f"Requested CUDA device {device!r} unavailable "
        f"(device_count={torch.cuda.device_count()}; zero silent fallback)"
    )

eff_fps = len(frames) / duration_s
vmeta = [{
    "fps": eff_fps,
    "total_num_frames": len(frames),
    "frames_indices": list(range(len(frames))),
}]

if tl_dir:
    proc = AutoProcessor.from_pretrained(tl_dir, local_files_only=True)
    model = AutoModelForImageTextToText.from_pretrained(
        tl_dir, dtype=torch.bfloat16, device_map={"": device}, local_files_only=True
    )
    dur_cap = int(round(duration_s * 1000.0))
    for out_key, q_text in (
        ("gesture_intervals_ms", gesture_query),
        ("reaction_intervals_ms", reaction_query),
    ):
        if not q_text:
            continue
        prompt = (
            f'Given the query: "{q_text}", return ALL time spans (in seconds) where the query is '
            "relevant.\nOutput format MUST be a JSON array of [start, end] pairs.\n"
        )
        msgs = [{"role": "user", "content": [
            {"type": "video", "video": frames},
            {"type": "text", "text": prompt},
        ]}]
        batch = proc.apply_chat_template(
            msgs, tokenize=True, add_generation_prompt=True, return_dict=True,
            return_tensors="pt", video_metadata=vmeta,
        )
        placed = {k: (v.to(device) if hasattr(v, "to") else v) for k, v in dict(batch).items()}
        with torch.inference_mode():
            gen = model.generate(**placed, max_new_tokens=160, do_sample=False)
        ans = proc.tokenizer.decode(gen[0][batch["input_ids"].shape[1]:], skip_special_tokens=True)
        start_at = ans.find("[")
        if start_at < 0:
            raise ValueError(
                f"TimeLens2 output missing JSON array for {out_key}: {ans[:200]!r}"
            )
        spans, _ = json.JSONDecoder().raw_decode(ans[start_at:])
        if not isinstance(spans, list):
            raise ValueError(
                f"TimeLens2 output for {out_key} is not a JSON list: {type(spans).__name__}"
            )
        for pair in spans:
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError(
                    f"TimeLens2 span for {out_key} must be a [start, end] pair, got {pair!r}"
                )
            s_val = float(pair[0])
            e_val = float(pair[1])
            if not (math.isfinite(s_val) and math.isfinite(e_val)):
                raise ValueError(
                    f"TimeLens2 span for {out_key} contains non-finite timestamps: {pair!r}"
                )
            s_ms = max(0, int(round(s_val * 1000.0)))
            e_ms = min(dur_cap, int(round(e_val * 1000.0)))
            if e_ms > s_ms + 250:
                out[out_key].append([s_ms, e_ms, q_text])
        del batch, placed, gen
    out["models_used"].append("MCG-NJU/TimeLens2-4B")
    del model, proc
    gc.collect()
    torch.cuda.empty_cache()

if vc_dir:
    cfg = AutoConfig.from_pretrained(vc_dir, trust_remote_code=True, local_files_only=True)
    vcfg = getattr(cfg, "vision_config", None)
    if vcfg is not None:
        vcfg.attn_impl = "sdpa"
    proc = AutoProcessor.from_pretrained(vc_dir, trust_remote_code=True, local_files_only=True)
    model = AutoModelForCausalLM.from_pretrained(
        vc_dir,
        config=cfg,
        trust_remote_code=True,
        dtype=torch.bfloat16,
        device_map={"": device},
        local_files_only=True,
    )
    sv6d_prompt = (
        f"This clip is {duration_s:.1f} seconds long. "
        f"Timestamps in it run from 0.0 to {duration_s:.1f}.\n\n"
        "Describe it on exactly six lines, one per dimension, in this order and this format:\n\n"
        "subject | <seconds> | what is on screen and what it does\n"
        "aesthetics | <seconds> | lighting, colour, framing\n"
        "camera | <seconds> | shot size and camera movement\n"
        "editing | <seconds> | cuts, pace, transitions\n"
        "narrative | <seconds> | the beat that happens\n"
        "retention | <seconds> | what would keep a viewer watching\n\n"
        f"<seconds> is the moment in THIS clip your observation is about, a number between 0.0 "
        f"and {duration_s:.1f}. Write the number alone, no unit. Put no other times in the "
        "description text. Output the six lines and nothing else."
    )
    # Cap VideoChat3-4B at <= 8 frames (evidence/largest-window-a-3090ti-can-read.md:
    # 8 frames fits at 21.57 GiB on 24 GiB RTX 3090 Ti; >= 9 frames OOMs).
    if len(frames) > 8:
        vc_idx = [int(round(i * (len(frames) - 1) / 7)) for i in range(8)]
        vc_frames = [frames[i] for i in vc_idx]
    else:
        vc_frames = frames
    vc_vmeta = [{
        "fps": max(0.25, len(vc_frames) / duration_s),
        "total_num_frames": len(vc_frames),
        "frames_indices": list(range(len(vc_frames))),
    }]
    msgs = [{"role": "user", "content": [
        {"type": "video", "video": vc_frames},
        {"type": "text", "text": sv6d_prompt},
    ]}]
    batch = proc.apply_chat_template(
        msgs, tokenize=True, add_generation_prompt=True, return_dict=True,
        return_tensors="pt", video_metadata=vc_vmeta,
    )
    placed = {k: (v.to(device) if hasattr(v, "to") else v) for k, v in dict(batch).items()}
    for pk in ("pixel_values", "pixel_values_videos"):
        if hasattr(placed.get(pk), "to"):
            placed[pk] = placed[pk].to(torch.bfloat16)
    with torch.inference_mode():
        gen = model.generate(
            **placed, max_new_tokens=220, do_sample=False, repetition_penalty=1.15
        )
    ans = proc.tokenizer.decode(gen[0][batch["input_ids"].shape[1]:], skip_special_tokens=True)
    out["sv6d_lines"] = [ln.strip() for ln in ans.splitlines() if "|" in ln][:6]
    out["models_used"].append("MCG-NJU/VideoChat3-4B")
    del model, proc, batch, placed, gen
    gc.collect()
    torch.cuda.empty_cache()

print(json.dumps(out, ensure_ascii=False))
"""


def run_local_video_awareness(
    video_mp4: Path,
    duration_ms: int,
    *,
    videochat3_dir: Path | None = None,
    timelens2_dir: Path | None = None,
    gpu_python: Path | None = None,
    device: str = "auto",
    min_free_vram_mib: int = MIN_LOCAL_VLM_FREE_VRAM_MIB,
    free_vram_by_gpu: Mapping[int, int] | None = None,
    query: str = "speaker gesturing expressively with hands or pointing",
    reaction_query: str = "person laughing, smiling broadly, or reacting with surprise",
    strict: bool = False,
    timeout_s: float = 360.0,
    backend: VlmBackend = "cuda-4b",
    mirage_weights: Path | None = None,
    mirage_runner: object | None = None,
    mirage_cache: object | None = None,
    crop_windows: Sequence[tuple[int, int, int, int, int, int]] = (),
    crop_source_size: tuple[int, int] | None = None,
) -> VisualGroundings | None:
    """Run pinned §7 VideoChat3-4B/TimeLens2-4B on CUDA or Cactus Mirage on CPU."""
    if backend == "off":
        return None
    if backend == "cactus-mirage":
        from hawedit.v8.cactus_mirage import (
            CactusMirageError,
            MirageClipFrameCache,
            analyze_video_keyframes_with_mirage,
        )

        try:
            if isinstance(mirage_cache, MirageClipFrameCache):
                scan = mirage_cache.get_or_analyze(
                    video_mp4,
                    duration_ms,
                    crop_windows=crop_windows,
                    crop_source_size=crop_source_size,
                    weights_path=mirage_weights,
                    runner=mirage_runner,  # type: ignore[arg-type]
                )
            else:
                scan = analyze_video_keyframes_with_mirage(
                    video_mp4,
                    duration_ms,
                    crop_windows=crop_windows,
                    crop_source_size=crop_source_size,
                    weights_path=mirage_weights,
                    runner=mirage_runner,  # type: ignore[arg-type]
                )
        except CactusMirageError as exc:
            if strict:
                raise VisualAwareError(str(exc)) from exc
            return None
        return VisualGroundings(
            sv6d_lines=scan.sv6d_lines,
            gesture_intervals_ms=(),
            models_used=("cactus/mirage",),
            reaction_intervals_ms=(),
        )
    if not video_mp4.is_file() or duration_ms <= 0:
        if strict:
            raise VisualAwareError(f"Invalid video input for visual grounding: {video_mp4}")
        return None

    vc_ok, tl_ok, py_ok = resolve_local_visual_models(
        videochat3_dir=videochat3_dir, timelens2_dir=timelens2_dir, gpu_python=gpu_python
    )
    if py_ok is None or (vc_ok is None and tl_ok is None):
        if strict:
            raise VisualAwareError(
                "Local §7 visual awareness requested but checkpoints/CUDA worker missing "
                f"(videochat3={vc_ok}, timelens2={tl_ok}, gpu_python={py_ok})"
            )
        return None

    try:
        # Use one shared machine-wide GPU worker lock so "auto", "cuda:0", and dubbing serialize.
        with local_gpu_lock("worker", timeout_s=max(60.0, timeout_s)):
            chosen_device = select_local_vlm_device(
                device, min_free_mib=min_free_vram_mib, free_vram_by_gpu=free_vram_by_gpu
            )
            req_payload = json.dumps(
                {
                    "video_mp4": str(video_mp4),
                    "duration_ms": duration_ms,
                    "device": chosen_device,
                    "videochat3_dir": str(vc_ok) if vc_ok is not None else None,
                    "timelens2_dir": str(tl_ok) if tl_ok is not None else None,
                    "gesture_query": query,
                    "reaction_query": reaction_query,
                },
                ensure_ascii=False,
            )
            proc = subprocess.run(
                [str(py_ok), "-c", _LOCAL_GPU_GROUNDING_WORKER],
                input=req_payload,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
                check=False,
                timeout=timeout_s,
            )
    except VisualAwareError:
        if strict:
            raise
        return None
    except (OSError, subprocess.TimeoutExpired) as exc:
        if strict:
            raise VisualAwareError(f"Local VideoChat3/TimeLens2 worker failed: {exc}") from exc
        return None

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:400]
        if strict:
            raise VisualAwareError(
                f"Local VideoChat3/TimeLens2 worker exited {proc.returncode}: {detail}"
            )
        return None

    try:
        lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        parsed = json.loads(lines[-1]) if lines else {}
    except ValueError as exc:
        if strict:
            raise VisualAwareError(
                f"Malformed JSON from VideoChat3/TimeLens2 worker: {exc}"
            ) from exc
        return None
    if not isinstance(parsed, dict):
        if strict:
            raise VisualAwareError(
                "Malformed JSON from VideoChat3/TimeLens2 worker: expected JSON object"
            )
        return None

    def _parse_intervals(raw_items: object) -> tuple[tuple[int, int, str], ...]:
        if not isinstance(raw_items, list):
            return ()
        parsed_rows: list[tuple[int, int, str]] = []
        for item in raw_items:
            if not isinstance(item, list) or len(item) != 3:
                continue
            s_raw, e_raw, label = item
            if isinstance(s_raw, bool) or isinstance(e_raw, bool):
                continue
            if (isinstance(s_raw, float) and not math.isfinite(s_raw)) or (
                isinstance(e_raw, float) and not math.isfinite(e_raw)
            ):
                continue
            try:
                s_ms = int(s_raw)
                e_ms = int(e_raw)
            except (TypeError, ValueError, OverflowError):
                continue
            if e_ms > s_ms:
                parsed_rows.append((s_ms, e_ms, str(label)))
        return tuple(parsed_rows)

    sv6d = tuple(str(x) for x in parsed.get("sv6d_lines", ()) if isinstance(x, str))
    gestures = _parse_intervals(parsed.get("gesture_intervals_ms", ()))
    reactions = _parse_intervals(parsed.get("reaction_intervals_ms", ()))
    models_used = tuple(str(x) for x in parsed.get("models_used", ()) if isinstance(x, str))
    if strict and not models_used:
        raise VisualAwareError(
            "Local VideoChat3/TimeLens2 worker exited 0 but reported no executed models"
        )
    return VisualGroundings(
        sv6d_lines=sv6d,
        gesture_intervals_ms=gestures,
        models_used=models_used,
        reaction_intervals_ms=reactions,
    )


def apply_visual_groundings_to_profiles(
    profiles: Sequence[ShotVisualProfile],
    groundings: VisualGroundings | None,
) -> tuple[ShotVisualProfile, ...]:
    """Upgrade overlay safety & 2-shot reaction splits using TimeLens2-4B grounded spans."""
    if not profiles or groundings is None or not groundings.all_protected_intervals_ms:
        return tuple(profiles)
    upgraded: list[ShotVisualProfile] = []
    for prof in profiles:
        overlaps_protected = any(
            min(prof.end_ms, ge) - max(prof.start_ms, gs) >= 400
            for gs, ge, _ in groundings.all_protected_intervals_ms
        )
        overlaps_reaction = any(
            min(prof.end_ms, re_) - max(prof.start_ms, rs) >= 400
            for rs, re_, _ in groundings.reaction_intervals_ms
        )
        new_zone = (
            "top_pip"
            if (
                overlaps_protected
                and prof.shot_scale == "closeup"
                and prof.safe_overlay_zone == "chest"
            )
            else prof.safe_overlay_zone
        )
        new_banter = prof.dual_active_banter or (
            overlaps_reaction and prof.shot_scale == "wide_2shot" and prof.split_crops is not None
        )
        if new_zone != prof.safe_overlay_zone or new_banter != prof.dual_active_banter:
            upgraded.append(
                replace(prof, safe_overlay_zone=new_zone, dual_active_banter=new_banter)
            )
        else:
            upgraded.append(prof)
    return tuple(upgraded)


def protect_visual_gestures_in_cuts(
    actions: Sequence[CutCoverAction],
    groundings: VisualGroundings | None,
) -> tuple[CutCoverAction, ...]:
    """Downgrade fullscreen B-roll to top_pip when overlapping TimeLens2 gestures/reactions."""
    if not actions or groundings is None or not groundings.all_protected_intervals_ms:
        return tuple(actions)
    protected: list[CutCoverAction] = []
    for act in actions:
        if act.kind == "broll_fullscreen" and any(
            (ge - gs) <= 8_000 and min(act.end_ms, ge) - max(act.start_ms, gs) >= 500
            for gs, ge, _ in groundings.all_protected_intervals_ms
        ):
            protected.append(
                replace(
                    act,
                    kind="broll_pip",
                    reason=f"{act.reason} [downgraded to top_pip to preserve TimeLens2 reaction]",
                )
            )
        else:
            protected.append(act)
    return tuple(protected)


def format_visual_groundings_for_director(
    groundings: VisualGroundings | None,
    shot_profiles: Sequence[ShotVisualProfile] = (),
) -> tuple[str, ...]:
    """Summarize VideoChat3-4B SV6D, TimeLens2-4B peaks & banter splits for the Director."""
    lines: list[str] = []
    if groundings is not None:
        for sv_line in groundings.sv6d_lines[:6]:
            if sv_line.strip():
                lines.append(f"VideoChat3 SV6D: {sv_line.strip()}")
        for gs, ge, lbl in groundings.gesture_intervals_ms[:4]:
            lines.append(f"TimeLens2 gesture ({gs}..{ge}ms): {lbl}")
        for rs, re_, lbl in groundings.reaction_intervals_ms[:4]:
            lines.append(f"TimeLens2 reaction ({rs}..{re_}ms): {lbl}")
    for prof in shot_profiles:
        if prof.dual_active_banter and prof.split_crops is not None:
            lines.append(
                f"50/50 split-screen active ({prof.start_ms}..{prof.end_ms}ms): "
                "wide 2-shot dual-speaker banter/reaction"
            )
    return tuple(lines)
