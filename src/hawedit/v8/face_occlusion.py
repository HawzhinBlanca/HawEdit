"""Zero-occlusion split-screen layout geometry, face-overlap audit & double-cut diagnosis.

Pure-Python, strictly typed helpers shared across HawEdit visual saliency, V8 Skia/ASS/HyperFrames
subtitle layout, forensic video grill, and the 14-bit ZARPODCAST stress monitor:

1. :data:`SPLIT_SCREEN_SAFE_HOOK_Y_TOP_PX` — Top safe band (``110.0 px`` at 1920p) above the
   top-pane speaker's forehead (~240 px), replacing legacy ``1310.0 px`` which occluded the
   bottom-pane speaker's eyes (``960 + 0.38 * 960 = 1325 px``).
2. :func:`defer_split_windows_past_hook` — Clips/defers split-screen windows overlapping
   ``[0, hook_end_ms)`` cleanly to ``>= hook_end_ms`` while dropping degenerate short stubs.
3. :func:`synthesize_dual_pane_face_boxes` — Synthesizes timed pixel face-core boxes for both
   top pane (``y=200..540 px`` at 1920p) and bottom pane (``y=1160..1500 px`` at 1920p).
4. :func:`resolve_split_screen_caption_y` — Evaluates ``[960, 1590, 820]`` (scaled) against
   dual-pane faces, protected boxes, and platform exclusions; keeps ``height // 2`` only when
   it clears all active obstacles with zero overlap.
5. :func:`audit_overlay_face_occlusion` — Exact sweep-line intersection-over-face-core-area (IoA)
   audit across hook banners, captions, and cards against single- and dual-pane faces.
6. :func:`classify_double_cut_causes` — Attributes forensic-grill ``double_cuts`` to
   ``camera_move``, ``split_boundary``, ``broll_boundary``, or ``source_splice`` so retries fix
   only the offending layer.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Final, Literal, TypeVar, overload

__all__ = [
    "DEFAULT_DOUBLE_CUT_TOLERANCE_MS",
    "DEFAULT_HOOK_DEFER_END_MS",
    "DEFAULT_MAX_FACE_IOA",
    "DEFAULT_MIN_OVERLAP_MS",
    "DEFAULT_MIN_SPLIT_REMAINDER_MS",
    "DUAL_PANE_BOTTOM_FACE_Y_FRAC",
    "DUAL_PANE_FACE_X_FRAC",
    "DUAL_PANE_TOP_FACE_Y_FRAC",
    "SPLIT_SCREEN_SAFE_HOOK_Y_TOP_PX",
    "DoubleCutCause",
    "DoubleCutDiagnosis",
    "DoubleCutMatch",
    "FaceOcclusionAuditResult",
    "TimedBox",
    "audit_overlay_face_occlusion",
    "classify_double_cut_causes",
    "defer_split_windows_past_hook",
    "resolve_split_screen_caption_y",
    "synthesize_dual_pane_face_boxes",
]

SPLIT_SCREEN_SAFE_HOOK_Y_TOP_PX: Final[float] = 110.0
DEFAULT_HOOK_DEFER_END_MS: Final[int] = 2_600
DEFAULT_MIN_SPLIT_REMAINDER_MS: Final[int] = 1_500
DEFAULT_MAX_FACE_IOA: Final[float] = 0.15
DEFAULT_MIN_OVERLAP_MS: Final[int] = 200
DEFAULT_DOUBLE_CUT_TOLERANCE_MS: Final[int] = 400

# Normalized 9:16 dual-pane core-face geometry (at 1920p: top 200..540 px, bottom 1160..1500 px).
DUAL_PANE_TOP_FACE_Y_FRAC: Final[tuple[float, float]] = (200.0 / 1920.0, 540.0 / 1920.0)
DUAL_PANE_BOTTOM_FACE_Y_FRAC: Final[tuple[float, float]] = (1160.0 / 1920.0, 1500.0 / 1920.0)
DUAL_PANE_FACE_X_FRAC: Final[tuple[float, float]] = (0.22, 0.78)

TimedBox = tuple[int, int, int, int] | tuple[int, int, int, int, int, int]
DoubleCutCause = Literal[
    "camera_move",
    "split_boundary",
    "broll_boundary",
    "source_splice",
    "unknown",
]

_TTop = TypeVar("_TTop")
_TBot = TypeVar("_TBot")


@dataclass(frozen=True, slots=True)
class _RectSpan:
    start_ms: int
    end_ms: int
    x0: int
    y0: int
    x1: int
    y1: int


@dataclass(frozen=True, slots=True)
class FaceOcclusionAuditResult:
    """Result of auditing timed overlay boxes against single- and dual-pane face cores."""

    defects: tuple[str, ...]
    max_face_overlap_ratio: float
    passed: bool


@dataclass(frozen=True, slots=True)
class DoubleCutMatch:
    """Attribution of one consecutive visual double-cut pair ``(t_a_s, t_b_s)``."""

    pair_s: tuple[float, float]
    primary_cause: DoubleCutCause
    matched_causes: tuple[DoubleCutCause, ...]
    offending_camera_indices: tuple[int, ...] = ()
    offending_split_indices: tuple[int, ...] = ()
    offending_broll_indices: tuple[int, ...] = ()
    offending_splice_ms: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class DoubleCutDiagnosis:
    """Aggregate root-cause attribution across all forensic-grill ``double_cuts``."""

    matches: tuple[DoubleCutMatch, ...]
    causes: tuple[DoubleCutCause, ...]
    offending_camera_indices: tuple[int, ...]
    offending_split_indices: tuple[int, ...]
    offending_broll_indices: tuple[int, ...]
    offending_splice_ms: tuple[int, ...]

    @property
    def has_camera_cause(self) -> bool:
        return "camera_move" in self.causes

    @property
    def has_split_cause(self) -> bool:
        return "split_boundary" in self.causes

    @property
    def has_broll_cause(self) -> bool:
        return "broll_boundary" in self.causes

    @property
    def has_source_splice_cause(self) -> bool:
        return "source_splice" in self.causes


def _require_int(value: int, name: str, *, min_value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < min_value:
        raise ValueError(f"{name} must be an int >= {min_value}, got {value!r}")
    return value


def _require_positive_canvas(canvas_w: int, canvas_h: int) -> tuple[int, int]:
    return (
        _require_int(canvas_w, "canvas_w", min_value=1),
        _require_int(canvas_h, "canvas_h", min_value=1),
    )


@overload
def defer_split_windows_past_hook(
    split_windows: Sequence[tuple[int, int, _TTop, _TBot]],
    *,
    hook_end_ms: int = DEFAULT_HOOK_DEFER_END_MS,
    min_remainder_ms: int = DEFAULT_MIN_SPLIT_REMAINDER_MS,
) -> tuple[tuple[int, int, _TTop, _TBot], ...]: ...


@overload
def defer_split_windows_past_hook(
    split_windows: Sequence[tuple[int, int]],
    *,
    hook_end_ms: int = DEFAULT_HOOK_DEFER_END_MS,
    min_remainder_ms: int = DEFAULT_MIN_SPLIT_REMAINDER_MS,
) -> tuple[tuple[int, int], ...]: ...


def defer_split_windows_past_hook(
    split_windows: Sequence[tuple[int, int, _TTop, _TBot]] | Sequence[tuple[int, int]],
    *,
    hook_end_ms: int = DEFAULT_HOOK_DEFER_END_MS,
    min_remainder_ms: int = DEFAULT_MIN_SPLIT_REMAINDER_MS,
) -> tuple[tuple[int, int, _TTop, _TBot], ...] | tuple[tuple[int, int], ...]:
    """Clip/defer split-screen windows overlapping ``[0, hook_end_ms)`` to ``>= hook_end_ms``.

    Any clipped window whose remaining duration is ``< min_remainder_ms`` (or ``<= 0``) is dropped.
    Windows that already begin at ``>= hook_end_ms`` are preserved verbatim.
    """
    hook_ms = _require_int(hook_end_ms, "hook_end_ms", min_value=0)
    min_rem = _require_int(min_remainder_ms, "min_remainder_ms", min_value=0)
    if not split_windows:
        return ()

    first = split_windows[0]
    if len(first) == 4:
        out4: list[tuple[int, int, _TTop, _TBot]] = []
        for win in split_windows:
            if len(win) != 4:
                raise ValueError(f"mixed split_windows tuple lengths: expected 4, got {len(win)}")
            s_ms, e_ms, top_crop, bot_crop = win
            if e_ms <= s_ms:
                continue
            if s_ms < hook_ms:
                if e_ms <= hook_ms:
                    continue
                if (e_ms - hook_ms) < max(1, min_rem):
                    continue
                out4.append((hook_ms, e_ms, top_crop, bot_crop))
            else:
                out4.append((s_ms, e_ms, top_crop, bot_crop))
        return tuple(out4)

    out2: list[tuple[int, int]] = []
    for win in split_windows:
        if len(win) != 2:
            raise ValueError(f"mixed split_windows tuple lengths: expected 2, got {len(win)}")
        s_ms, e_ms = win
        if e_ms <= s_ms:
            continue
        if s_ms < hook_ms:
            if e_ms <= hook_ms:
                continue
            if (e_ms - hook_ms) < max(1, min_rem):
                continue
            out2.append((hook_ms, e_ms))
        else:
            out2.append((s_ms, e_ms))
    return tuple(out2)


def synthesize_dual_pane_face_boxes(
    split_windows_ms: Sequence[tuple[int, int] | tuple[int, int, object, object]],
    *,
    canvas_w: int = 1080,
    canvas_h: int = 1920,
) -> tuple[tuple[int, int, int, int], ...]:
    """Synthesize timed pixel face-core boxes ``(start_ms, end_ms, y_top_px, y_bot_px)``.

    Emits two boxes per valid split-screen window:
    - Top pane (eyes ~``0.38 * pane_h`` = ``365 px`` at 1920p): core face ``y = 200..540 px``.
    - Bottom pane (eyes ~``pane_h + 0.38 * pane_h`` = ``1325 px`` at 1920p): core face
      ``y = 1160..1500 px``.
    """
    _cw, ch = _require_positive_canvas(canvas_w, canvas_h)
    top_y0 = max(0, min(ch - 1, int(round(DUAL_PANE_TOP_FACE_Y_FRAC[0] * ch))))
    top_y1 = max(top_y0 + 1, min(ch, int(round(DUAL_PANE_TOP_FACE_Y_FRAC[1] * ch))))
    bot_y0 = max(0, min(ch - 1, int(round(DUAL_PANE_BOTTOM_FACE_Y_FRAC[0] * ch))))
    bot_y1 = max(bot_y0 + 1, min(ch, int(round(DUAL_PANE_BOTTOM_FACE_Y_FRAC[1] * ch))))

    boxes: list[tuple[int, int, int, int]] = []
    for win in split_windows_ms:
        s_ms = max(0, int(win[0]))
        e_ms = int(win[1])
        if e_ms <= s_ms:
            continue
        boxes.append((s_ms, e_ms, top_y0, top_y1))
        boxes.append((s_ms, e_ms, bot_y0, bot_y1))
    return tuple(boxes)


def resolve_split_screen_caption_y(
    *,
    height: int,
    obstacles: Sequence[tuple[int, int]] = (),
    platform_top_px: int = 0,
    platform_bot_px: int | None = None,
) -> int:
    """Select the highest-clearance caption Y center during a 50/50 split-screen window.

    Evaluates ``[height // 2, int(round(height * 0.828)), int(round(height * 0.427))]``
    (``[960, 1590, 820]`` at 1920p). Returns ``height // 2`` whenever it clears all active
    ``obstacles`` (dual-pane face boxes + protected graphics) with zero overlap; otherwise selects
    the candidate minimizing obstacle overlap first and platform UI chrome overlap second.
    """
    h = _require_int(height, "height", min_value=2)
    scale_y = h / 1920.0
    half_band = max(1, int(round(90.0 * scale_y)))
    base_lower = int(round(h * 0.828))
    safe_top = max(1, int(platform_top_px) + half_band) if platform_top_px > 0 else 1
    raw_candidates_list: list[int] = [h // 2]
    if platform_bot_px is not None:
        safe_lower = min(base_lower, int(platform_bot_px) - half_band)
        if safe_lower >= safe_top:
            raw_candidates_list.append(safe_lower)
        if base_lower + half_band <= int(platform_bot_px):
            raw_candidates_list.append(base_lower)
    else:
        raw_candidates_list.append(base_lower)
    raw_candidates_list.append(int(round(h * 0.427)))
    candidates: list[int] = []
    for cand in raw_candidates_list:
        clamped = max(1, min(h - 1, cand))
        if clamped not in candidates:
            candidates.append(clamped)

    valid_obs = [(int(o0), int(o1)) for o0, o1 in obstacles if o1 > o0]
    if not valid_obs:
        return candidates[0]

    def _band_overlap(cy: int, boxes: Sequence[tuple[int, int]]) -> int:
        c0 = cy - half_band
        c1 = cy + half_band
        total = 0
        for b0, b1 in boxes:
            ov = min(c1, b1) - max(c0, b0)
            if ov > 0:
                total += ov
        return total

    if _band_overlap(candidates[0], valid_obs) == 0:
        return candidates[0]

    plat_boxes: list[tuple[int, int]] = []
    if platform_top_px > 0:
        plat_boxes.append((0, min(h, int(platform_top_px))))
    if platform_bot_px is not None and platform_bot_px < h:
        plat_boxes.append((max(0, int(platform_bot_px)), h))

    return min(
        candidates,
        key=lambda cy: (_band_overlap(cy, valid_obs), _band_overlap(cy, plat_boxes)),
    )


def _to_rect_span(
    box: TimedBox,
    *,
    duration_ms: int,
    canvas_w: int,
    canvas_h: int,
    is_face: bool,
) -> _RectSpan | None:
    if len(box) == 4:
        s_raw, e_raw, y0_raw, y1_raw = box
        if is_face:
            x0_raw = int(round(DUAL_PANE_FACE_X_FRAC[0] * canvas_w))
            x1_raw = int(round(DUAL_PANE_FACE_X_FRAC[1] * canvas_w))
        else:
            x0_raw, x1_raw = 0, canvas_w
    elif len(box) == 6:
        s_raw, e_raw, x0_raw, y0_raw, x1_raw, y1_raw = box
    else:
        raise ValueError(f"TimedBox must have 4 or 6 coordinates, got {len(box)}")

    s_ms = max(0, min(duration_ms, int(s_raw)))
    e_ms = max(0, min(duration_ms, int(e_raw)))
    x0 = max(0, min(canvas_w, int(x0_raw)))
    x1 = max(0, min(canvas_w, int(x1_raw)))
    y0 = max(0, min(canvas_h, int(y0_raw)))
    y1 = max(0, min(canvas_h, int(y1_raw)))
    if e_ms <= s_ms or x1 <= x0 or y1 <= y0:
        return None
    return _RectSpan(start_ms=s_ms, end_ms=e_ms, x0=x0, y0=y0, x1=x1, y1=y1)


def _subtract_interval(
    span: _RectSpan,
    cut_s: int,
    cut_e: int,
) -> list[_RectSpan]:
    if cut_e <= span.start_ms or cut_s >= span.end_ms:
        return [span]
    out: list[_RectSpan] = []
    if span.start_ms < cut_s:
        out.append(_RectSpan(span.start_ms, cut_s, span.x0, span.y0, span.x1, span.y1))
    if cut_e < span.end_ms:
        out.append(_RectSpan(cut_e, span.end_ms, span.x0, span.y0, span.x1, span.y1))
    return out


def _effective_face_spans(
    *,
    duration_ms: int,
    canvas_w: int,
    canvas_h: int,
    face_boxes_ms: Sequence[TimedBox],
    split_screen_windows_ms: Sequence[tuple[int, int] | tuple[int, int, object, object]],
) -> list[_RectSpan]:
    spans: list[_RectSpan] = []
    for box in face_boxes_ms:
        rect = _to_rect_span(
            box, duration_ms=duration_ms, canvas_w=canvas_w, canvas_h=canvas_h, is_face=True
        )
        if rect is not None:
            spans.append(rect)

    pane_mid_y = canvas_h // 2
    raw_split_intervals: list[tuple[int, int]] = []
    for win in split_screen_windows_ms:
        sw_s = max(0, min(duration_ms, int(win[0])))
        sw_e = max(0, min(duration_ms, int(win[1])))
        if sw_e > sw_s:
            raw_split_intervals.append((sw_s, sw_e))
    raw_split_intervals.sort()
    merged_splits: list[tuple[int, int]] = []
    for sw_s, sw_e in raw_split_intervals:
        if merged_splits and sw_s <= merged_splits[-1][1]:
            merged_splits[-1] = (merged_splits[-1][0], max(merged_splits[-1][1], sw_e))
        else:
            merged_splits.append((sw_s, sw_e))

    def _uncovered_subintervals(
        sw_s: int, sw_e: int, cov_raw: Sequence[tuple[int, int]]
    ) -> list[tuple[int, int]]:
        uncovered: list[tuple[int, int]] = []
        cursor = sw_s
        for cs, ce in cov_raw:
            if cs > cursor:
                uncovered.append((cursor, cs))
            if ce > cursor:
                cursor = ce
        if cursor < sw_e:
            uncovered.append((cursor, sw_e))
        return uncovered

    for sw_s, sw_e in merged_splits:
        # 1. Sub-intervals missing bottom-pane face coverage hold at most solo-framed boxes:
        #    replace them with synthesized dual-pane (top + bottom) face boxes.
        bot_cov_raw = sorted(
            (max(sw_s, fb.start_ms), min(sw_e, fb.end_ms))
            for fb in spans
            if fb.end_ms > sw_s and fb.start_ms < sw_e and fb.y0 >= pane_mid_y
        )
        bot_uncovered = _uncovered_subintervals(sw_s, sw_e, bot_cov_raw)
        if bot_uncovered:
            clipped: list[_RectSpan] = list(spans)
            for u_s, u_e in bot_uncovered:
                next_clipped: list[_RectSpan] = []
                for fb in clipped:
                    next_clipped.extend(_subtract_interval(fb, u_s, u_e))
                for synth in synthesize_dual_pane_face_boxes(
                    ((u_s, u_e),), canvas_w=canvas_w, canvas_h=canvas_h
                ):
                    rect = _to_rect_span(
                        synth,
                        duration_ms=duration_ms,
                        canvas_w=canvas_w,
                        canvas_h=canvas_h,
                        is_face=True,
                    )
                    if rect is not None:
                        next_clipped.append(rect)
                clipped = next_clipped
            spans = clipped

        # 2. Sub-intervals where bottom-pane face WAS tracked but top-pane face was NOT tracked:
        #    synthesize the missing top-pane face while preserving the tracked bottom-pane face.
        top_cov_raw = sorted(
            (max(sw_s, fb.start_ms), min(sw_e, fb.end_ms))
            for fb in spans
            if fb.end_ms > sw_s and fb.start_ms < sw_e and fb.y1 <= pane_mid_y
        )
        top_uncovered = _uncovered_subintervals(sw_s, sw_e, top_cov_raw)
        for u_s, u_e in top_uncovered:
            synth_pair = synthesize_dual_pane_face_boxes(
                ((u_s, u_e),), canvas_w=canvas_w, canvas_h=canvas_h
            )
            if synth_pair:
                rect = _to_rect_span(
                    synth_pair[0],
                    duration_ms=duration_ms,
                    canvas_w=canvas_w,
                    canvas_h=canvas_h,
                    is_face=True,
                )
                if rect is not None:
                    spans.append(rect)
    return spans


def _ioa(overlay: _RectSpan, face: _RectSpan) -> float:
    ix = min(overlay.x1, face.x1) - max(overlay.x0, face.x0)
    iy = min(overlay.y1, face.y1) - max(overlay.y0, face.y0)
    if ix <= 0 or iy <= 0:
        return 0.0
    face_area = (face.x1 - face.x0) * (face.y1 - face.y0)
    if face_area <= 0:
        return 0.0
    return float(ix * iy) / float(face_area)


def audit_overlay_face_occlusion(
    *,
    duration_ms: int,
    canvas_w: int = 1080,
    canvas_h: int = 1920,
    hook_bbox_ms: TimedBox | None = None,
    caption_bboxes_ms: Sequence[TimedBox] = (),
    card_bboxes_ms: Sequence[TimedBox] = (),
    face_boxes_ms: Sequence[TimedBox] = (),
    split_screen_windows_ms: Sequence[tuple[int, int] | tuple[int, int, object, object]] = (),
    max_face_ioa: float = DEFAULT_MAX_FACE_IOA,
    min_overlap_ms: int = DEFAULT_MIN_OVERLAP_MS,
) -> FaceOcclusionAuditResult:
    """Audit hook, caption, and card overlays for face-core occlusion (IoA).

    Any overlay whose intersection-over-face-core-area exceeds ``max_face_ioa`` for a cumulative
    duration ``>= min_overlap_ms`` (or ``> 0 ms`` when ``min_overlap_ms == 0``) fails the audit.
    """
    dur = _require_int(duration_ms, "duration_ms", min_value=1)
    cw, ch = _require_positive_canvas(canvas_w, canvas_h)
    min_ov = _require_int(min_overlap_ms, "min_overlap_ms", min_value=0)
    if (
        isinstance(max_face_ioa, bool)
        or not isinstance(max_face_ioa, int | float)
        or not math.isfinite(float(max_face_ioa))
        or not (0.0 <= float(max_face_ioa) <= 1.0)
    ):
        raise ValueError(f"max_face_ioa must be finite in [0.0, 1.0], got {max_face_ioa!r}")
    max_ioa = float(max_face_ioa)

    faces = _effective_face_spans(
        duration_ms=dur,
        canvas_w=cw,
        canvas_h=ch,
        face_boxes_ms=face_boxes_ms,
        split_screen_windows_ms=split_screen_windows_ms,
    )

    overlays: list[tuple[str, _RectSpan]] = []
    hook_rect: _RectSpan | None = None
    caption_rects: list[tuple[int, _RectSpan]] = []
    if hook_bbox_ms is not None:
        h_rect = _to_rect_span(
            hook_bbox_ms, duration_ms=dur, canvas_w=cw, canvas_h=ch, is_face=False
        )
        if h_rect is not None:
            hook_rect = h_rect
            overlays.append(("hook", h_rect))
    for idx, c_box in enumerate(caption_bboxes_ms):
        c_rect = _to_rect_span(c_box, duration_ms=dur, canvas_w=cw, canvas_h=ch, is_face=False)
        if c_rect is not None:
            caption_rects.append((idx, c_rect))
            overlays.append((f"caption#{idx}", c_rect))
    for idx, k_box in enumerate(card_bboxes_ms):
        k_rect = _to_rect_span(k_box, duration_ms=dur, canvas_w=cw, canvas_h=ch, is_face=False)
        if k_rect is not None:
            overlays.append((f"card#{idx}", k_rect))

    defects: list[str] = []
    max_ratio = 0.0
    threshold_ms = max(1, min_ov)

    if faces:
        for label, ov in overlays:
            overlapping_faces = [
                fb for fb in faces if fb.end_ms > ov.start_ms and fb.start_ms < ov.end_ms
            ]
            if not overlapping_faces:
                continue
            pts: set[int] = {ov.start_ms, ov.end_ms}
            for fb in overlapping_faces:
                pts.add(max(ov.start_ms, fb.start_ms))
                pts.add(min(ov.end_ms, fb.end_ms))
            ordered_pts = sorted(pts)

            seg_ioas: list[tuple[int, float]] = []
            violating_ms = 0
            peak_violating_ioa = 0.0
            for t0, t1 in pairwise(ordered_pts):
                seg_len = t1 - t0
                if seg_len <= 0:
                    continue
                seg_peak = 0.0
                for fb in overlapping_faces:
                    if fb.start_ms <= t0 and fb.end_ms >= t1:
                        val = _ioa(ov, fb)
                        if val > seg_peak:
                            seg_peak = val
                if seg_peak > 0.0:
                    seg_ioas.append((seg_len, seg_peak))
                if seg_peak > max_ioa:
                    violating_ms += seg_len
                    if seg_peak > peak_violating_ioa:
                        peak_violating_ioa = seg_peak

            # Sustained IoA at or above level L for >= threshold_ms.
            if seg_ioas:
                for level in sorted({v for _, v in seg_ioas}, reverse=True):
                    dur_at_level = sum(d for d, v in seg_ioas if v >= level)
                    if dur_at_level >= threshold_ms:
                        if level > max_ratio:
                            max_ratio = level
                        break

            if violating_ms >= threshold_ms:
                if peak_violating_ioa > max_ratio:
                    max_ratio = peak_violating_ioa
                defects.append(
                    f"overlay_face_overlap({label}): IoA={peak_violating_ioa:.3f} > "
                    f"{max_ioa:.2f} for {violating_ms}ms during {ov.start_ms}..{ov.end_ms}ms "
                    f"(y={ov.y0}..{ov.y1}px)"
                )

    # Audit hook-banner vs karaoke-caption collision (prevents c03 chest-hook over yellow pill).
    if hook_rect is not None and caption_rects:
        for c_idx, c_rect in caption_rects:
            ov_ms = min(hook_rect.end_ms, c_rect.end_ms) - max(hook_rect.start_ms, c_rect.start_ms)
            if ov_ms < threshold_ms:
                continue
            ix = min(hook_rect.x1, c_rect.x1) - max(hook_rect.x0, c_rect.x0)
            iy = min(hook_rect.y1, c_rect.y1) - max(hook_rect.y0, c_rect.y0)
            if ix > 0 and iy > 0:
                defects.append(
                    f"overlay_hook_caption_overlap(caption#{c_idx}): vertical_overlap={iy}px "
                    f"for {ov_ms}ms during {max(hook_rect.start_ms, c_rect.start_ms)}.."
                    f"{min(hook_rect.end_ms, c_rect.end_ms)}ms "
                    f"(hook y={hook_rect.y0}..{hook_rect.y1}px, "
                    f"caption y={c_rect.y0}..{c_rect.y1}px)"
                )

    return FaceOcclusionAuditResult(
        defects=tuple(defects),
        max_face_overlap_ratio=round(max_ratio, 6),
        passed=not defects,
    )


def _boundaries_from_items(
    items: Sequence[int | tuple[int, int] | tuple[int, int, object, object]],
) -> list[tuple[int, tuple[int, ...]]]:
    out: list[tuple[int, tuple[int, ...]]] = []
    for idx, item in enumerate(items):
        if isinstance(item, int) and not isinstance(item, bool):
            out.append((idx, (item,)))
        elif isinstance(item, tuple) and len(item) >= 2:
            out.append((idx, (int(item[0]), int(item[1]))))
        else:
            raise ValueError(f"unsupported boundary entry at index {idx}: {item!r}")
    return out


def classify_double_cut_causes(
    double_cuts_s: Sequence[tuple[float, float]],
    *,
    camera_move_ms: Sequence[int | tuple[int, int]] = (),
    broll_windows_ms: Sequence[int | tuple[int, int]] = (),
    split_windows_ms: Sequence[tuple[int, int] | tuple[int, int, object, object]] = (),
    span_splice_ms: Sequence[int] = (),
    tolerance_ms: int = DEFAULT_DOUBLE_CUT_TOLERANCE_MS,
) -> DoubleCutDiagnosis:
    """Classify forensic-grill ``double_cuts`` by offending visual/editorial layer.

    Checks each ``(t_a_s, t_b_s)`` pair against ``camera_move_ms``, ``split_windows_ms``,
    ``broll_windows_ms``, and ``span_splice_ms`` within ``±tolerance_ms``. Editable layers
    (``camera_move``, ``split_boundary``, ``broll_boundary``) take primary priority over
    ``source_splice`` when both match the same double-cut pair; ``source_splice`` is returned
    when no editable layer is near the flash, preventing doomed ``camera_moves=[]`` retries.
    """
    tol = _require_int(tolerance_ms, "tolerance_ms", min_value=0)
    cam_bounds = _boundaries_from_items(camera_move_ms)
    split_bounds = _boundaries_from_items(split_windows_ms)
    broll_bounds = _boundaries_from_items(broll_windows_ms)
    splices = [int(t) for t in span_splice_ms]

    matches: list[DoubleCutMatch] = []
    all_causes: list[DoubleCutCause] = []
    agg_cam: set[int] = set()
    agg_split: set[int] = set()
    agg_broll: set[int] = set()
    agg_splice: set[int] = set()

    for pair in double_cuts_s:
        a_s, b_s = float(pair[0]), float(pair[1])
        if not (math.isfinite(a_s) and math.isfinite(b_s)):
            raise ValueError(f"double_cut timestamps must be finite, got {pair!r}")
        cut_pts = (int(round(a_s * 1000.0)), int(round(b_s * 1000.0)))

        def _match_layer(
            bounds: Sequence[tuple[int, tuple[int, ...]]],
            pts: tuple[int, int] = cut_pts,
        ) -> tuple[tuple[int, ...], int | None]:
            hit_ids: list[int] = []
            best_d: int | None = None
            for idx, b_pts in bounds:
                d = min(abs(cp - bp) for cp in pts for bp in b_pts)
                if d <= tol:
                    hit_ids.append(idx)
                    if best_d is None or d < best_d:
                        best_d = d
            return tuple(hit_ids), best_d

        cam_ids, cam_d = _match_layer(cam_bounds)
        split_ids, split_d = _match_layer(split_bounds)
        broll_ids, broll_d = _match_layer(broll_bounds)

        splice_hits: list[int] = []
        splice_d: int | None = None
        for sp_ms in splices:
            d = min(abs(cp - sp_ms) for cp in cut_pts)
            if d <= tol:
                splice_hits.append(sp_ms)
                if splice_d is None or d < splice_d:
                    splice_d = d

        # Rank editable causes by proximity first, then deterministic tie-break order.
        editable: list[tuple[int, int, DoubleCutCause]] = []
        if cam_d is not None:
            editable.append((cam_d, 0, "camera_move"))
        if split_d is not None:
            editable.append((split_d, 1, "split_boundary"))
        if broll_d is not None:
            editable.append((broll_d, 2, "broll_boundary"))
        editable.sort()

        matched: list[DoubleCutCause] = [cause for _, _, cause in editable]
        if splice_d is not None:
            matched.append("source_splice")

        if matched:
            primary = matched[0]
        else:
            primary = "unknown"
            matched = ["unknown"]

        for cause in matched:
            if cause not in all_causes:
                all_causes.append(cause)
        agg_cam.update(cam_ids)
        agg_split.update(split_ids)
        agg_broll.update(broll_ids)
        agg_splice.update(splice_hits)

        matches.append(
            DoubleCutMatch(
                pair_s=(a_s, b_s),
                primary_cause=primary,
                matched_causes=tuple(matched),
                offending_camera_indices=cam_ids,
                offending_split_indices=split_ids,
                offending_broll_indices=broll_ids,
                offending_splice_ms=tuple(sorted(set(splice_hits))),
            )
        )

    return DoubleCutDiagnosis(
        matches=tuple(matches),
        causes=tuple(all_causes),
        offending_camera_indices=tuple(sorted(agg_cam)),
        offending_split_indices=tuple(sorted(agg_split)),
        offending_broll_indices=tuple(sorted(agg_broll)),
        offending_splice_ms=tuple(sorted(agg_splice)),
    )
