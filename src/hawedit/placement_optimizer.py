"""Uncertainty-dilated spatial-temporal placement and framing optimizer (HawEdit vNext §3C).

Projects tracked source-frame polygon obstacles into candidate 9:16 crops, dilates masks by
tracking uncertainty before canvas clipping, enforces platform UI exclusion zones (Reels,
TikTok, Shorts, generic), preserves minimum reading size and Invariant #1 canonical speech
text, and runs exact two-pass bottleneck + Viterbi dynamic programming across consecutive
overlay events to minimize mid-clip jumping and crop switching.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Any, Final, Literal

from hawedit.shot_plan import ProtectedContentRegion

__all__ = [
    "DEFAULT_CANVAS_HEIGHT_PX",
    "DEFAULT_SAFE_CLEARANCE_CAP",
    "PLATFORM_UI_EXCLUSIONS",
    "CandidateCrop",
    "OverlayKind",
    "OverlayRequest",
    "PlacementDecision",
    "PlacementOptimizationResult",
    "PlacementOptimizerError",
    "PlacementStatus",
    "PlatformProfile",
    "PlatformUiExclusion",
    "TrackedPolygonObstacle",
    "obstacles_from_protected_regions",
    "optimize_spatial_temporal_placement",
    "project_polygon_to_crop",
]

PlatformProfile = Literal["reels", "tiktok", "shorts", "generic"]
OverlayKind = Literal["subtitle", "card", "hook_banner", "speaker_tag"]
PlacementStatus = Literal["placed", "suppressed", "needs_review"]

DEFAULT_CANVAS_HEIGHT_PX: Final[int] = 1920
DEFAULT_SAFE_CLEARANCE_CAP: Final[float] = 0.03
_AREA_EPS: Final[float] = 1e-12
_CROP_SWITCH_MOVEMENT_COST: Final[float] = 0.25
_DISCRETE_Y_CENTERS: Final[tuple[float, ...]] = (
    0.74,
    0.68,
    0.60,
    0.50,
    0.38,
    0.28,
    0.20,
    0.14,
)
_PREFERRED_Y_CENTER_BY_KIND: Final[dict[OverlayKind, float]] = {
    "subtitle": 0.72,
    "card": 0.56,
    "hook_banner": 0.18,
    "speaker_tag": 0.22,
}
_MANDATORY_PRIORITY: Final[dict[OverlayKind, int]] = {
    "subtitle": 0,
    "hook_banner": 1,
    "speaker_tag": 2,
    "card": 3,
}
_OPTIONAL_PRIORITY: Final[dict[OverlayKind, int]] = {
    "hook_banner": 0,
    "speaker_tag": 1,
    "card": 2,
    "subtitle": 3,
}


class PlacementOptimizerError(ValueError):
    """Strict fail-stop error for invalid placement inputs or invariant breaches."""


def _is_real_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _validate_norm_box(box: tuple[float, float, float, float], *, field_name: str) -> None:
    if len(box) != 4:
        raise ValueError(f"{field_name} must have 4 coordinates, got {len(box)}")
    x0, y0, x1, y1 = box
    if not all(_is_real_number(c) and math.isfinite(float(c)) for c in (x0, y0, x1, y1)):
        raise ValueError(f"{field_name} coordinates must be finite numbers: {box!r}")
    if not (0.0 <= float(x0) < float(x1) <= 1.0 and 0.0 <= float(y0) < float(y1) <= 1.0):
        raise ValueError(
            f"{field_name} must satisfy 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1: {box}"
        )


@dataclass(frozen=True, slots=True)
class PlatformUiExclusion:
    """Named normalized ``[0, 1]`` platform UI chrome rectangle that overlays must avoid."""

    zone_id: str
    box: tuple[float, float, float, float]

    def __post_init__(self) -> None:
        if not isinstance(self.zone_id, str) or not self.zone_id.strip():
            raise ValueError("zone_id must be a non-empty string")
        _validate_norm_box(self.box, field_name=f"PlatformUiExclusion({self.zone_id}).box")

    def to_polygon(self) -> tuple[tuple[float, float], ...]:
        x0, y0, x1, y1 = self.box
        return ((x0, y0), (x1, y0), (x1, y1), (x0, y1))

    def to_dict(self) -> dict[str, Any]:
        return {
            "zone_id": self.zone_id,
            "box": [round(float(c), 4) for c in self.box],
        }


PLATFORM_UI_EXCLUSIONS: Final[dict[PlatformProfile, tuple[PlatformUiExclusion, ...]]] = {
    "reels": (
        PlatformUiExclusion("reels_top_header", (0.0, 0.0, 1.0, 0.11)),
        PlatformUiExclusion("reels_right_rail", (0.84, 0.45, 1.0, 0.85)),
        PlatformUiExclusion("reels_bottom_chrome", (0.0, 0.80, 1.0, 1.0)),
    ),
    "tiktok": (
        PlatformUiExclusion("tiktok_top_header", (0.0, 0.0, 1.0, 0.12)),
        PlatformUiExclusion("tiktok_right_rail", (0.82, 0.40, 1.0, 0.84)),
        PlatformUiExclusion("tiktok_bottom_chrome", (0.0, 0.78, 1.0, 1.0)),
    ),
    "shorts": (
        PlatformUiExclusion("shorts_top_header", (0.0, 0.0, 1.0, 0.10)),
        PlatformUiExclusion("shorts_right_rail", (0.83, 0.46, 1.0, 0.86)),
        PlatformUiExclusion("shorts_bottom_chrome", (0.0, 0.82, 1.0, 1.0)),
    ),
    "generic": (
        PlatformUiExclusion("generic_top_header", (0.0, 0.0, 1.0, 0.06)),
        PlatformUiExclusion("generic_right_rail", (0.92, 0.50, 1.0, 0.88)),
        PlatformUiExclusion("generic_bottom_chrome", (0.0, 0.88, 1.0, 1.0)),
    ),
}


def _proper_edge_intersection_y(
    a: tuple[float, float],
    b: tuple[float, float],
    c: tuple[float, float],
    d: tuple[float, float],
) -> float | None:
    """Return Y-coordinate if segments ``a->b`` and ``c->d`` cross strictly in their interiors."""
    rx = b[0] - a[0]
    ry = b[1] - a[1]
    sx = d[0] - c[0]
    sy = d[1] - c[1]
    denom = rx * sy - ry * sx
    if abs(denom) <= 1e-15:
        return None
    qpx = c[0] - a[0]
    qpy = c[1] - a[1]
    t = (qpx * sy - qpy * sx) / denom
    u = (qpx * ry - qpy * rx) / denom
    if 1e-12 < t < 1.0 - 1e-12 and 1e-12 < u < 1.0 - 1e-12:
        return a[1] + t * ry
    return None


def _polygon_edge_intersection_ys(poly: Sequence[tuple[float, float]]) -> list[float]:
    """Collect Y-coordinates of all proper self-intersections between non-adjacent edges."""
    n = len(poly)
    if n < 4:
        return []
    ys: list[float] = []
    for i in range(n):
        a = poly[i]
        b = poly[(i + 1) % n]
        for j in range(i + 2, n):
            if i == 0 and j == n - 1:
                continue
            iy = _proper_edge_intersection_y(a, b, poly[j], poly[(j + 1) % n])
            if iy is not None:
                ys.append(iy)
    return ys


def _polygon_unsigned_area(
    poly: Sequence[tuple[float, float]],
    *,
    rect: tuple[float, float, float, float] | None = None,
) -> float:
    """Compute exact unsigned nonzero-winding area of ``poly`` (optionally clipped to ``rect``).

    Exact for simple, concave, pinched, bowtie/figure-8, pentagram (winding=2 core), and
    double-wound polygons; matches ``hawedit.editorial.verify`` nonzero-winding semantics and
    is immune to signed Shoelace cancellation.
    """
    n = len(poly)
    if n < 3:
        return 0.0

    if rect is not None:
        rx0, ry0, rx1, ry1 = rect
        if rx1 <= rx0 + 1e-12 or ry1 <= ry0 + 1e-12:
            return 0.0
        crit_set: set[float] = {ry0, ry1}
        for _, vy in poly:
            if ry0 + 1e-12 < vy < ry1 - 1e-12:
                crit_set.add(vy)
        for iy in _polygon_edge_intersection_ys(poly):
            if ry0 + 1e-12 < iy < ry1 - 1e-12:
                crit_set.add(iy)
        # Include Y-coordinates where any polygon edge crosses x=rx0 or x=rx1 so clamped widths
        # are exactly linear across every slab (ya, yb).
        for idx in range(n):
            ax, ay = poly[idx]
            bx, by = poly[(idx + 1) % n]
            dx = bx - ax
            if abs(dx) <= 1e-15:
                continue
            for bound_x in (rx0, rx1):
                t = (bound_x - ax) / dx
                if 0.0 < t < 1.0:
                    cy = ay + t * (by - ay)
                    if ry0 + 1e-12 < cy < ry1 - 1e-12:
                        crit_set.add(cy)
    else:
        rx0 = -math.inf
        rx1 = math.inf
        crit_set = {vy for _, vy in poly}
        crit_set.update(_polygon_edge_intersection_ys(poly))

    crit_ys = sorted(crit_set)
    area = 0.0
    for ya, yb in pairwise(crit_ys):
        slab_h = yb - ya
        if slab_h <= 1e-12:
            continue
        ym = (ya + yb) * 0.5
        crossings: list[tuple[float, int]] = []
        for idx in range(n):
            ax, ay = poly[idx]
            bx, by = poly[(idx + 1) % n]
            lo_y, hi_y = (ay, by) if ay <= by else (by, ay)
            if not (lo_y < ym < hi_y):
                continue
            xm = ax + ((ym - ay) / (by - ay)) * (bx - ax)
            crossings.append((xm, 1 if by > ay else -1))
        if len(crossings) < 2:
            continue
        crossings.sort(key=lambda item: item[0])
        winding = 0
        for c_idx in range(len(crossings) - 1):
            xm_curr, delta = crossings[c_idx]
            xm_next, _ = crossings[c_idx + 1]
            winding += delta
            if winding != 0 and xm_next > xm_curr:
                lo_x = max(rx0, xm_curr)
                hi_x = min(rx1, xm_next)
                if hi_x > lo_x:
                    area += slab_h * (hi_x - lo_x)
    return area


def _polygon_area(poly: Sequence[tuple[float, float]]) -> float:
    n = len(poly)
    if n < 3:
        return 0.0
    if n >= 4:
        return _polygon_unsigned_area(poly)
    total = 0.0
    for idx in range(n):
        x0, y0 = poly[idx]
        x1, y1 = poly[(idx + 1) % n]
        total += x0 * y1 - x1 * y0
    return abs(total) * 0.5


def _ensure_ccw(poly: Sequence[tuple[float, float]]) -> tuple[tuple[float, float], ...]:
    signed = 0.0
    n = len(poly)
    for idx in range(n):
        x0, y0 = poly[idx]
        x1, y1 = poly[(idx + 1) % n]
        signed += x0 * y1 - x1 * y0
    if signed < 0.0:
        return tuple(reversed(poly))
    return tuple(poly)


def _convex_hull(points: Sequence[tuple[float, float]]) -> tuple[tuple[float, float], ...]:
    """Andrew's monotone chain 2D convex hull in counter-clockwise order."""
    unique = sorted(set(points))
    if len(unique) <= 2:
        return tuple(unique)

    def _cross(o: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: list[tuple[float, float]] = []
    for p in unique:
        while len(lower) >= 2 and _cross(lower[-2], lower[-1], p) <= 1e-12:
            lower.pop()
        lower.append(p)

    upper: list[tuple[float, float]] = []
    for p in reversed(unique):
        while len(upper) >= 2 and _cross(upper[-2], upper[-1], p) <= 1e-12:
            upper.pop()
        upper.append(p)

    return tuple(lower[:-1] + upper[:-1])


def _clip_polygon_to_rect(
    poly: Sequence[tuple[float, float]],
    rect: tuple[float, float, float, float],
) -> tuple[tuple[float, float], ...]:
    """Exact Sutherland-Hodgman clipping of a polygon against an axis-aligned rectangle."""
    if len(poly) < 3:
        return ()
    rx0, ry0, rx1, ry1 = rect
    output = list(poly)

    # Four clipping planes: x >= rx0, x <= rx1, y >= ry0, y <= ry1.
    planes: tuple[tuple[int, float, bool], ...] = (
        (0, rx0, True),
        (0, rx1, False),
        (1, ry0, True),
        (1, ry1, False),
    )
    for axis, bound, keep_ge in planes:
        if not output:
            return ()
        inp = output
        output = []
        prev = inp[-1]
        prev_in = (prev[axis] >= bound) if keep_ge else (prev[axis] <= bound)
        for curr in inp:
            curr_in = (curr[axis] >= bound) if keep_ge else (curr[axis] <= bound)
            if curr_in:
                if not prev_in:
                    output.append(_intersect_axis_plane(prev, curr, axis, bound))
                output.append(curr)
            elif prev_in:
                output.append(_intersect_axis_plane(prev, curr, axis, bound))
            prev = curr
            prev_in = curr_in

    cleaned: list[tuple[float, float]] = []
    for pt in output:
        if not cleaned or math.hypot(pt[0] - cleaned[-1][0], pt[1] - cleaned[-1][1]) > 1e-11:
            cleaned.append(pt)
    if (
        len(cleaned) >= 2
        and math.hypot(cleaned[0][0] - cleaned[-1][0], cleaned[0][1] - cleaned[-1][1]) <= 1e-11
    ):
        cleaned.pop()
    if len(cleaned) < 3 or _polygon_area(cleaned) <= _AREA_EPS:
        return ()
    return tuple(cleaned)


def _intersect_axis_plane(
    a: tuple[float, float],
    b: tuple[float, float],
    axis: int,
    bound: float,
) -> tuple[float, float]:
    denom = b[axis] - a[axis]
    t = 0.0 if abs(denom) <= 1e-15 else (bound - a[axis]) / denom
    if not math.isfinite(t):
        raise ValueError(f"non-finite edge intersection between {a!r} and {b!r}")
    t = max(0.0, min(1.0, t))
    if axis == 0:
        return (bound, a[1] + t * (b[1] - a[1]))
    return (a[0] + t * (b[0] - a[0]), bound)


def _polygon_strip_x_intervals(
    poly: Sequence[tuple[float, float]],
    y0: float,
    y1: float,
) -> tuple[tuple[float, float], ...]:
    """Return exact merged x-intervals of ``poly`` inside open horizontal strip ``(y0, y1)``.

    Uses exact scanline trapezoid decomposition between critical polygon vertex Y-coordinates so
    concave pockets (L-shapes, U-notches) and diagonal edges yield exact multi-piece x-shadows.
    """
    n = len(poly)
    if n < 3 or y1 <= y0 + 1e-12:
        return ()
    crit_ys = sorted(
        {
            y0,
            y1,
            *(vy for _, vy in poly if y0 + 1e-12 < vy < y1 - 1e-12),
            *(iy for iy in _polygon_edge_intersection_ys(poly) if y0 + 1e-12 < iy < y1 - 1e-12),
        }
    )
    raw_intervals: list[tuple[float, float]] = []

    for ya, yb in pairwise(crit_ys):
        if yb - ya <= 1e-12:
            continue
        ym = (ya + yb) * 0.5
        crossings: list[tuple[float, float, float, int]] = []
        for idx in range(n):
            ax, ay = poly[idx]
            bx, by = poly[(idx + 1) % n]
            lo_y, hi_y = (ay, by) if ay <= by else (by, ay)
            if not (lo_y < ym < hi_y):
                continue
            dy = by - ay
            dx = bx - ax
            xm = ax + ((ym - ay) / dy) * dx
            xa = ax + ((ya - ay) / dy) * dx
            xb = ax + ((yb - ay) / dy) * dx
            crossings.append((xm, xa, xb, 1 if by > ay else -1))
        crossings.sort(key=lambda item: item[0])
        winding = 0
        for c_idx in range(len(crossings) - 1):
            _, xa_l, xb_l, delta = crossings[c_idx]
            _, xa_r, xb_r, _ = crossings[c_idx + 1]
            winding += delta
            if winding != 0:
                span_lo = max(0.0, min(xa_l, xb_l))
                span_hi = min(1.0, max(xa_r, xb_r))
                if span_hi > span_lo + 1e-12:
                    raw_intervals.append((span_lo, span_hi))

    return tuple(_merge_intervals_float(raw_intervals))


def _point_to_rect_dist(
    pt: tuple[float, float],
    rect: tuple[float, float, float, float],
) -> float:
    px, py = pt
    rx0, ry0, rx1, ry1 = rect
    dx = max(rx0 - px, 0.0, px - rx1)
    dy = max(ry0 - py, 0.0, py - ry1)
    return math.hypot(dx, dy)


def _point_to_segment_dist(
    pt: tuple[float, float],
    a: tuple[float, float],
    b: tuple[float, float],
) -> float:
    px, py = pt
    ax, ay = a
    bx, by = b
    vx = bx - ax
    vy = by - ay
    seg_len_sq = vx * vx + vy * vy
    if seg_len_sq <= 1e-18:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * vx + (py - ay) * vy) / seg_len_sq))
    proj_x = ax + t * vx
    proj_y = ay + t * vy
    return math.hypot(px - proj_x, py - proj_y)


def _segment_crosses_rect_interior(
    a: tuple[float, float],
    b: tuple[float, float],
    rect: tuple[float, float, float, float],
) -> bool:
    """Return True iff segment ``a->b`` passes through the open interior of ``rect``."""
    rx0, ry0, rx1, ry1 = rect
    dx = b[0] - a[0]
    dy = b[1] - a[1]
    t0 = 0.0
    t1 = 1.0
    for p, q in (
        (-dx, a[0] - rx0),
        (dx, rx1 - a[0]),
        (-dy, a[1] - ry0),
        (dy, ry1 - a[1]),
    ):
        if abs(p) <= 1e-15:
            if q < 0.0:
                return False
        else:
            r = q / p
            if p < 0.0:
                if r > t1:
                    return False
                if r > t0:
                    t0 = r
            else:
                if r < t0:
                    return False
                if r < t1:
                    t1 = r
    if t1 <= t0 + 1e-12:
        return False
    tm = 0.5 * (t0 + t1)
    mx = a[0] + tm * dx
    my = a[1] + tm * dy
    return rx0 + 1e-12 < mx < rx1 - 1e-12 and ry0 + 1e-12 < my < ry1 - 1e-12


def _point_in_polygon_nonzero(
    pt: tuple[float, float],
    poly: Sequence[tuple[float, float]],
) -> bool:
    """Return True iff ``pt`` lies inside ``poly`` under the nonzero-winding rule."""
    px, py = pt
    winding = 0
    n = len(poly)
    for idx in range(n):
        ax, ay = poly[idx]
        bx, by = poly[(idx + 1) % n]
        if ay <= py:
            if by > py and ((bx - ax) * (py - ay) - (px - ax) * (by - ay)) > 0.0:
                winding += 1
        elif by <= py and ((bx - ax) * (py - ay) - (px - ax) * (by - ay)) < 0.0:
            winding -= 1
    return winding != 0


def _rect_polygon_signed_clearance(
    rect: tuple[float, float, float, float],
    poly: Sequence[tuple[float, float]],
) -> float:
    """Return signed clearance between ``rect`` and ``poly`` (<0 on overlap, >=0 when clear)."""
    if len(poly) < 3:
        return 1.0
    rx0, ry0, rx1, ry1 = rect
    # Fast AABB disjoint check before exact nonzero-winding scanline intersection.
    px_min = min(p[0] for p in poly)
    px_max = max(p[0] for p in poly)
    py_min = min(p[1] for p in poly)
    py_max = max(p[1] for p in poly)
    if (
        px_max > rx0 + 1e-12
        and px_min < rx1 - 1e-12
        and py_max > ry0 + 1e-12
        and py_min < ry1 - 1e-12
    ):
        inter_area = _polygon_unsigned_area(poly, rect=rect)
        if inter_area > _AREA_EPS:
            return -math.sqrt(inter_area)
        # Catch zero-width degenerate spikes or edges slicing across the open interior of rect.
        n_poly = len(poly)
        if _point_in_polygon_nonzero(((rx0 + rx1) * 0.5, (ry0 + ry1) * 0.5), poly) or any(
            _segment_crosses_rect_interior(poly[i], poly[(i + 1) % n_poly], rect)
            for i in range(n_poly)
        ):
            return -1e-6

    corners = ((rx0, ry0), (rx1, ry0), (rx1, ry1), (rx0, ry1))
    best = min(_point_to_rect_dist(pt, rect) for pt in poly)
    n = len(poly)
    for idx in range(n):
        a = poly[idx]
        b = poly[(idx + 1) % n]
        for corner in corners:
            d = _point_to_segment_dist(corner, a, b)
            if d < best:
                best = d
    return best


def _polygon_aabb(poly: Sequence[tuple[float, float]]) -> tuple[float, float, float, float]:
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    return (min(xs), min(ys), max(xs), max(ys))


@dataclass(frozen=True, slots=True)
class TrackedPolygonObstacle:
    """Timed source-space obstacle polygon with explicit tracking-error uncertainty."""

    obstacle_id: str
    kind: str
    start_ms: int
    end_ms: int
    polygon_src_norm: tuple[tuple[float, float], ...]
    tracking_error_norm: float
    mandatory_avoid: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.obstacle_id, str) or not self.obstacle_id.strip():
            raise ValueError("obstacle_id must be a non-empty string")
        if not isinstance(self.kind, str) or not self.kind.strip():
            raise ValueError("kind must be a non-empty string")
        if type(self.start_ms) is not int or type(self.end_ms) is not int:
            raise TypeError("start_ms and end_ms must be exact integers")
        if self.start_ms < 0 or self.end_ms <= self.start_ms:
            raise ValueError(
                f"invalid obstacle interval [{self.start_ms}, {self.end_ms}] for {self.obstacle_id}"
            )
        if len(self.polygon_src_norm) < 3:
            raise ValueError(
                f"polygon_src_norm must have >= 3 vertices, got {len(self.polygon_src_norm)}"
            )
        for vertex in self.polygon_src_norm:
            if len(vertex) != 2:
                raise ValueError(f"polygon vertex must be (x, y), got {vertex!r}")
            vx, vy = vertex
            if not (_is_real_number(vx) and _is_real_number(vy)):
                raise TypeError(f"polygon vertex coordinates must be numeric: {vertex!r}")
            if not (math.isfinite(float(vx)) and math.isfinite(float(vy))):
                raise ValueError(f"polygon vertex coordinates must be finite: {vertex!r}")
            if not (0.0 <= float(vx) <= 1.0 and 0.0 <= float(vy) <= 1.0):
                raise ValueError(f"polygon vertex out of [0, 1] bounds: {vertex!r}")
        if _polygon_area(self.polygon_src_norm) <= _AREA_EPS:
            raise ValueError(f"polygon_src_norm for {self.obstacle_id} has zero area")
        if not _is_real_number(self.tracking_error_norm) or not math.isfinite(
            float(self.tracking_error_norm)
        ):
            raise ValueError("tracking_error_norm must be a finite float")
        if not (0.0 <= float(self.tracking_error_norm) <= 0.5):
            raise ValueError(
                f"tracking_error_norm must be in [0.0, 0.5], got {self.tracking_error_norm!r}"
            )
        if not isinstance(self.mandatory_avoid, bool):
            raise TypeError("mandatory_avoid must be a bool")

    @classmethod
    def from_box(
        cls,
        obstacle_id: str,
        kind: str,
        start_ms: int,
        end_ms: int,
        box: tuple[float, float, float, float],
        *,
        tracking_error_norm: float = 0.0,
        mandatory_avoid: bool = True,
    ) -> TrackedPolygonObstacle:
        """Create an axis-aligned polygon obstacle from a normalized ``(x0, y0, x1, y1)`` box."""
        _validate_norm_box(box, field_name=f"TrackedPolygonObstacle({obstacle_id}).box")
        x0, y0, x1, y1 = box
        return cls(
            obstacle_id=obstacle_id,
            kind=kind,
            start_ms=start_ms,
            end_ms=end_ms,
            polygon_src_norm=((x0, y0), (x1, y0), (x1, y1), (x0, y1)),
            tracking_error_norm=tracking_error_norm,
            mandatory_avoid=mandatory_avoid,
        )

    @classmethod
    def from_protected_region(
        cls,
        region: ProtectedContentRegion,
        *,
        default_duration_ms: int,
        tracking_error_norm: float = 0.0,
        mandatory_avoid: bool = True,
    ) -> TrackedPolygonObstacle:
        """Convert a ``visual_saliency`` / ``shot_plan`` ``ProtectedContentRegion``."""
        if type(default_duration_ms) is not int or default_duration_ms <= 0:
            raise ValueError(f"default_duration_ms must be > 0, got {default_duration_ms!r}")
        s_ms = 0 if region.start_ms is None else region.start_ms
        e_ms = default_duration_ms if region.end_ms is None else region.end_ms
        return cls.from_box(
            obstacle_id=region.region_id,
            kind=region.kind.value,
            start_ms=s_ms,
            end_ms=e_ms,
            box=region.box,
            tracking_error_norm=tracking_error_norm,
            mandatory_avoid=mandatory_avoid,
        )


def obstacles_from_protected_regions(
    regions: Sequence[ProtectedContentRegion],
    *,
    default_duration_ms: int,
    tracking_error_norm: float = 0.0,
    mandatory_avoid: bool = True,
) -> tuple[TrackedPolygonObstacle, ...]:
    """Batch-convert ``ProtectedContentRegion`` records to ``TrackedPolygonObstacle`` tuples."""
    return tuple(
        TrackedPolygonObstacle.from_protected_region(
            reg,
            default_duration_ms=default_duration_ms,
            tracking_error_norm=tracking_error_norm,
            mandatory_avoid=mandatory_avoid,
        )
        for reg in regions
    )


@dataclass(frozen=True, slots=True)
class CandidateCrop:
    """Verified framing crop window in normalized ``[0, 1]`` source coordinates."""

    crop_id: str
    x0_norm: float
    y0_norm: float
    x1_norm: float
    y1_norm: float
    crop_cost: float = 0.0

    def __post_init__(self) -> None:
        if not isinstance(self.crop_id, str) or not self.crop_id.strip():
            raise ValueError("crop_id must be a non-empty string")
        _validate_norm_box(
            (self.x0_norm, self.y0_norm, self.x1_norm, self.y1_norm),
            field_name=f"CandidateCrop({self.crop_id})",
        )
        if not _is_real_number(self.crop_cost) or not math.isfinite(float(self.crop_cost)):
            raise ValueError("crop_cost must be a finite number")
        if float(self.crop_cost) < 0.0:
            raise ValueError(f"crop_cost must be >= 0.0, got {self.crop_cost!r}")

    @property
    def width_norm(self) -> float:
        return self.x1_norm - self.x0_norm

    @property
    def height_norm(self) -> float:
        return self.y1_norm - self.y0_norm

    def project_polygon_to_crop(
        self,
        polygon_src_norm: Sequence[tuple[float, float]],
        *,
        tracking_error_norm: float = 0.0,
        dilate_uncertainty: bool = True,
    ) -> tuple[tuple[float, float], ...]:
        """Project a source polygon into this crop's ``[0, 1]`` output frame."""
        return project_polygon_to_crop(
            polygon_src_norm,
            self,
            tracking_error_norm=tracking_error_norm,
            dilate_uncertainty=dilate_uncertainty,
        )


def project_polygon_to_crop(
    polygon_src_norm: Sequence[tuple[float, float]],
    crop: CandidateCrop,
    *,
    tracking_error_norm: float = 0.0,
    dilate_uncertainty: bool = True,
) -> tuple[tuple[float, float], ...]:
    """Project a source-frame polygon into ``crop`` 9:16 coordinates with optional dilation.

    Uncertainty dilation happens in unbounded projected output space before clipping to
    ``[0, 1] x [0, 1]``, so tracked obstacles just outside the crop border whose tracking error
    could drift into frame remain conservatively protected.
    """
    if len(polygon_src_norm) < 3:
        raise ValueError(f"polygon_src_norm must have >= 3 vertices, got {len(polygon_src_norm)}")
    if not _is_real_number(tracking_error_norm) or not math.isfinite(float(tracking_error_norm)):
        raise ValueError("tracking_error_norm must be a finite number")
    if float(tracking_error_norm) < 0.0:
        raise ValueError(f"tracking_error_norm must be >= 0.0, got {tracking_error_norm!r}")

    validated_src: list[tuple[float, float]] = []
    for vertex in polygon_src_norm:
        if len(vertex) != 2:
            raise ValueError(f"polygon vertex must be an (x, y) 2-tuple, got {vertex!r}")
        sx, sy = vertex
        if not (_is_real_number(sx) and _is_real_number(sy)):
            raise TypeError(f"polygon vertex coordinates must be numeric: {vertex!r}")
        fsx = float(sx)
        fsy = float(sy)
        if not (math.isfinite(fsx) and math.isfinite(fsy)):
            raise ValueError(f"polygon vertex coordinates must be finite: {vertex!r}")
        if not (0.0 <= fsx <= 1.0 and 0.0 <= fsy <= 1.0):
            raise ValueError(f"polygon vertex out of [0, 1] source bounds: {vertex!r}")
        validated_src.append((fsx, fsy))
    if _polygon_area(validated_src) <= _AREA_EPS:
        raise ValueError("polygon_src_norm must have positive area")

    cw = crop.width_norm
    ch = crop.height_norm
    projected: list[tuple[float, float]] = [
        ((sx - crop.x0_norm) / cw, (sy - crop.y0_norm) / ch) for sx, sy in validated_src
    ]

    if dilate_uncertainty and tracking_error_norm > 0.0:
        dx = float(tracking_error_norm) / cw
        dy = float(tracking_error_norm) / ch
        # Minkowski sum of the projected polygon with [-dx, dx] x [-dy, dy] (exact for convex
        # polygons, safely conservative outer envelope for concave polygons).
        expanded: list[tuple[float, float]] = []
        for ox, oy in projected:
            expanded.append((ox - dx, oy - dy))
            expanded.append((ox + dx, oy - dy))
            expanded.append((ox + dx, oy + dy))
            expanded.append((ox - dx, oy + dy))
        working = _convex_hull(expanded)
    else:
        working = _ensure_ccw(projected)

    return _clip_polygon_to_rect(working, (0.0, 0.0, 1.0, 1.0))


@dataclass(frozen=True, slots=True)
class OverlayRequest:
    """Single timed overlay event whose size, font floor, and speech text must not degrade."""

    overlay_id: str
    kind: OverlayKind
    start_ms: int
    end_ms: int
    width_norm: float
    height_norm: float
    mandatory: bool
    min_font_px: int = 36
    canonical_text: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.overlay_id, str) or not self.overlay_id.strip():
            raise ValueError("overlay_id must be a non-empty string")
        if self.kind not in ("subtitle", "card", "hook_banner", "speaker_tag"):
            raise ValueError(f"unsupported overlay kind: {self.kind!r}")
        if type(self.start_ms) is not int or type(self.end_ms) is not int:
            raise TypeError("start_ms and end_ms must be exact integers")
        if self.start_ms < 0 or self.end_ms <= self.start_ms:
            raise ValueError(f"invalid overlay interval [{self.start_ms}, {self.end_ms}]")
        if not (_is_real_number(self.width_norm) and _is_real_number(self.height_norm)):
            raise TypeError("width_norm and height_norm must be numeric")
        if not (math.isfinite(float(self.width_norm)) and math.isfinite(float(self.height_norm))):
            raise ValueError("width_norm and height_norm must be finite")
        if not (0.0 < float(self.width_norm) <= 1.0 and 0.0 < float(self.height_norm) <= 1.0):
            raise ValueError(
                f"overlay dimensions must be in (0, 1], got ({self.width_norm}, {self.height_norm})"
            )
        if not isinstance(self.mandatory, bool):
            raise TypeError("mandatory must be a bool")
        if type(self.min_font_px) is not int or self.min_font_px <= 0:
            raise ValueError(f"min_font_px must be a positive integer, got {self.min_font_px!r}")
        if not isinstance(self.canonical_text, str):
            raise TypeError("canonical_text must be a str")


@dataclass(frozen=True, slots=True)
class PlacementDecision:
    """Traceable per-overlay placement, suppression, or review-escalation decision."""

    overlay_id: str
    kind: OverlayKind
    start_ms: int
    end_ms: int
    status: PlacementStatus
    crop_id: str | None
    box_norm: tuple[float, float, float, float] | None
    clearance_margin: float
    movement_cost: float
    crop_cost: float
    font_px: int
    canonical_text: str
    used_alternate_crop: bool = False
    suppression_reason: str | None = None
    colliding_obstacle_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "overlay_id": self.overlay_id,
            "kind": self.kind,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "status": self.status,
            "crop_id": self.crop_id,
            "box_norm": [round(float(c), 4) for c in self.box_norm]
            if self.box_norm is not None
            else None,
            "clearance_margin": round(float(self.clearance_margin), 6),
            "movement_cost": round(float(self.movement_cost), 6),
            "crop_cost": round(float(self.crop_cost), 6),
            "font_px": self.font_px,
            "canonical_text": self.canonical_text,
            "used_alternate_crop": self.used_alternate_crop,
            "suppression_reason": self.suppression_reason,
            "colliding_obstacle_ids": list(self.colliding_obstacle_ids),
        }


@dataclass(frozen=True, slots=True)
class PlacementOptimizationResult:
    """Complete result of spatial-temporal overlay and framing optimization."""

    platform: PlatformProfile
    decisions: tuple[PlacementDecision, ...]
    worst_uninterrupted_overlap_ms: int
    review_count: int
    suppressed_count: int
    placed_count: int
    total_movement_cost: float
    total_crop_cost: float
    min_clearance_margin: float
    dilate_uncertainty: bool
    temporal_coupling: bool

    def decision_for(self, overlay_id: str) -> PlacementDecision:
        for dec in self.decisions:
            if dec.overlay_id == overlay_id:
                return dec
        raise KeyError(f"no placement decision for overlay_id={overlay_id!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "worst_uninterrupted_overlap_ms": self.worst_uninterrupted_overlap_ms,
            "review_count": self.review_count,
            "suppressed_count": self.suppressed_count,
            "placed_count": self.placed_count,
            "total_movement_cost": round(float(self.total_movement_cost), 6),
            "total_crop_cost": round(float(self.total_crop_cost), 6),
            "min_clearance_margin": round(float(self.min_clearance_margin), 6),
            "dilate_uncertainty": self.dilate_uncertainty,
            "temporal_coupling": self.temporal_coupling,
            "decisions": [d.to_dict() for d in self.decisions],
        }


@dataclass(frozen=True, slots=True)
class _ProjectedObstacle:
    obstacle_id: str
    polygon: tuple[tuple[float, float], ...]
    aabb: tuple[float, float, float, float]
    start_ms: int | None
    end_ms: int | None
    mandatory_avoid: bool


@dataclass(frozen=True, slots=True)
class _CandidatePlacement:
    crop_idx: int
    crop_id: str
    crop_cost: float
    box: tuple[float, float, float, float]
    hard_clearance: float
    effective_clearance: float
    colliding_hard_ids: tuple[str, ...]

    @property
    def center(self) -> tuple[float, float]:
        return ((self.box[0] + self.box[2]) * 0.5, (self.box[1] + self.box[3]) * 0.5)


def _merge_intervals_float(intervals: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged: list[tuple[float, float]] = [ordered[0]]
    for lo, hi in ordered[1:]:
        prev_lo, prev_hi = merged[-1]
        if lo <= prev_hi + 1e-9:
            merged[-1] = (prev_lo, max(prev_hi, hi))
        else:
            merged.append((lo, hi))
    return merged


def _merge_intervals_ms(intervals: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged: list[tuple[int, int]] = [ordered[0]]
    for lo, hi in ordered[1:]:
        prev_lo, prev_hi = merged[-1]
        if lo <= prev_hi:
            merged[-1] = (prev_lo, max(prev_hi, hi))
        else:
            merged.append((lo, hi))
    return merged


def _free_1d_gaps(
    blocked: Sequence[tuple[float, float]],
    *,
    lo: float = 0.0,
    hi: float = 1.0,
    min_span: float,
) -> list[tuple[float, float]]:
    merged = _merge_intervals_float(
        [(max(lo, a), min(hi, b)) for a, b in blocked if b > lo and a < hi]
    )
    cursor = lo
    gaps: list[tuple[float, float]] = []
    for b_lo, b_hi in merged:
        if b_lo - cursor >= min_span - 1e-9:
            gaps.append((cursor, b_lo))
        cursor = max(cursor, b_hi)
    if hi - cursor >= min_span - 1e-9:
        gaps.append((cursor, hi))
    return gaps


def _box_movement(a: _CandidatePlacement, b: _CandidatePlacement) -> float:
    ax, ay = a.center
    bx, by = b.center
    dist = math.hypot(bx - ax, by - ay)
    if a.crop_id != b.crop_id:
        dist += _CROP_SWITCH_MOVEMENT_COST
    return dist


def _collect_active_obstacles(
    overlay: OverlayRequest,
    crop: CandidateCrop,
    obstacles: Sequence[TrackedPolygonObstacle],
    ui_exclusions: Sequence[PlatformUiExclusion],
    extra_hard_boxes: Sequence[tuple[str, int, int, tuple[float, float, float, float]]],
    *,
    dilate_uncertainty: bool,
) -> tuple[_ProjectedObstacle, ...]:
    active: list[_ProjectedObstacle] = []
    for ui in ui_exclusions:
        active.append(
            _ProjectedObstacle(
                obstacle_id=ui.zone_id,
                polygon=ui.to_polygon(),
                aabb=ui.box,
                start_ms=None,
                end_ms=None,
                mandatory_avoid=True,
            )
        )
    for obs in obstacles:
        if obs.end_ms <= overlay.start_ms or obs.start_ms >= overlay.end_ms:
            continue
        proj = project_polygon_to_crop(
            obs.polygon_src_norm,
            crop,
            tracking_error_norm=obs.tracking_error_norm,
            dilate_uncertainty=dilate_uncertainty,
        )
        if not proj:
            continue
        active.append(
            _ProjectedObstacle(
                obstacle_id=obs.obstacle_id,
                polygon=proj,
                aabb=_polygon_aabb(proj),
                start_ms=obs.start_ms,
                end_ms=obs.end_ms,
                mandatory_avoid=obs.mandatory_avoid,
            )
        )
    for box_id, s_ms, e_ms, box in extra_hard_boxes:
        if e_ms <= overlay.start_ms or s_ms >= overlay.end_ms:
            continue
        x0, y0, x1, y1 = box
        active.append(
            _ProjectedObstacle(
                obstacle_id=box_id,
                polygon=((x0, y0), (x1, y0), (x1, y1), (x0, y1)),
                aabb=box,
                start_ms=s_ms,
                end_ms=e_ms,
                mandatory_avoid=True,
            )
        )
    return tuple(active)


def _generate_crop_candidates(
    overlay: OverlayRequest,
    crop_idx: int,
    crop: CandidateCrop,
    active_obstacles: Sequence[_ProjectedObstacle],
    ui_exclusions: Sequence[PlatformUiExclusion],
) -> tuple[_CandidatePlacement, ...]:
    w = float(overlay.width_norm)
    h = float(overlay.height_norm)
    max_y0 = max(0.0, 1.0 - h)
    max_x0 = max(0.0, 1.0 - w)

    y0_set: list[float] = []

    def _add_y0(val: float) -> None:
        clamped = max(0.0, min(max_y0, val))
        if all(abs(clamped - existing) > 1e-4 for existing in y0_set):
            y0_set.append(clamped)

    for yc in _DISCRETE_Y_CENTERS:
        _add_y0(yc - h * 0.5)

    # Anchors aligned cleanly against top/bottom UI chrome borders.
    top_border = max((ui.box[3] for ui in ui_exclusions if ui.box[1] <= 0.05), default=0.0)
    bot_border = min((ui.box[1] for ui in ui_exclusions if ui.box[3] >= 0.95), default=1.0)
    for margin in (0.015, 0.035):
        _add_y0(bot_border - h - margin)
        _add_y0(top_border + margin)

    # Dynamic vertical gap midpoints from full-span and wide hard obstacles.
    hard_y_blocks = [
        (obs.aabb[1], obs.aabb[3])
        for obs in active_obstacles
        if obs.mandatory_avoid and (obs.aabb[2] - obs.aabb[0]) >= 0.35
    ]
    for g_lo, g_hi in _free_1d_gaps(hard_y_blocks, min_span=h):
        _add_y0((g_lo + g_hi - h) * 0.5)

    # Also test vertical corridors around every individual active obstacle and concave vertex Ys.
    all_hard_y = [(obs.aabb[1], obs.aabb[3]) for obs in active_obstacles if obs.mandatory_avoid]
    for g_lo, g_hi in _free_1d_gaps(all_hard_y, min_span=h):
        _add_y0((g_lo + g_hi - h) * 0.5)

    crit_ys = sorted(
        {
            0.0,
            1.0,
            *(
                round(vy, 6)
                for obs in active_obstacles
                if obs.mandatory_avoid
                for _, vy in obs.polygon
            ),
        }
    )
    for idx_a in range(len(crit_ys)):
        ya = crit_ys[idx_a]
        for margin in (0.015, 0.035):
            _add_y0(ya + margin)
            _add_y0(ya - h - margin)
        for idx_b in range(idx_a + 1, len(crit_ys)):
            yb = crit_ys[idx_b]
            if yb - ya >= h - 1e-9:
                _add_y0((ya + yb - h) * 0.5)

    seen_boxes: set[tuple[int, int, int, int]] = set()
    candidates: list[_CandidatePlacement] = []

    for y0 in y0_set:
        y1 = y0 + h
        x_blocks: list[tuple[float, float]] = []
        for obs in active_obstacles:
            if not obs.mandatory_avoid:
                continue
            if obs.aabb[3] <= y0 + 1e-9 or obs.aabb[1] >= y1 - 1e-9:
                continue
            x_blocks.extend(_polygon_strip_x_intervals(obs.polygon, y0, y1))
        x0_choices: list[float] = [max_x0 * 0.5]
        for gx0, gx1 in _free_1d_gaps(x_blocks, min_span=w):
            x0_choices.append((gx0 + gx1 - w) * 0.5)
            x0_choices.append(gx0)
            x0_choices.append(gx1 - w)

        for raw_x0 in x0_choices:
            x0 = max(0.0, min(max_x0, raw_x0))
            x1 = x0 + w
            key = (round(x0 * 10_000), round(y0 * 10_000), round(x1 * 10_000), round(y1 * 10_000))
            if key in seen_boxes:
                continue
            seen_boxes.add(key)
            box = (x0, y0, x1, y1)

            hard_clearance = min(x0, y0, 1.0 - x1, 1.0 - y1)
            soft_clearance = hard_clearance
            colliding_hard: list[str] = []

            for obs in active_obstacles:
                c = _rect_polygon_signed_clearance(box, obs.polygon)
                if obs.mandatory_avoid:
                    if c < 0.0:
                        colliding_hard.append(obs.obstacle_id)
                    if c < hard_clearance:
                        hard_clearance = c
                if c < soft_clearance:
                    soft_clearance = c

            effective_clearance = min(hard_clearance, soft_clearance)
            candidates.append(
                _CandidatePlacement(
                    crop_idx=crop_idx,
                    crop_id=crop.crop_id,
                    crop_cost=float(crop.crop_cost),
                    box=box,
                    hard_clearance=hard_clearance,
                    effective_clearance=effective_clearance,
                    colliding_hard_ids=tuple(sorted(set(colliding_hard))),
                )
            )

    return tuple(candidates)


def _preferred_y_dist(kind: OverlayKind, cand: _CandidatePlacement) -> float:
    return abs(cand.center[1] - _PREFERRED_Y_CENTER_BY_KIND[kind])


def _solve_sequence_dp(
    seq_overlays: Sequence[OverlayRequest],
    seq_candidates: Sequence[tuple[_CandidatePlacement, ...]],
    *,
    temporal_coupling: bool,
    movement_weight: float,
    crop_weight: float,
    safe_clearance_cap: float,
) -> list[_CandidatePlacement | None]:
    """Solve an ordered sequence of overlays with exact bottleneck + Viterbi DP."""
    n = len(seq_overlays)
    if n == 0:
        return []

    feasible_lists: list[list[_CandidatePlacement]] = [
        [c for c in cands if c.hard_clearance >= 0.0] for cands in seq_candidates
    ]

    if not temporal_coupling:
        chosen: list[_CandidatePlacement | None] = []
        for idx, feas in enumerate(feasible_lists):
            if not feas:
                chosen.append(None)
                continue
            kind = seq_overlays[idx].kind
            best = max(
                feas,
                key=lambda c: (
                    round(min(c.effective_clearance, safe_clearance_cap), 6),
                    -(
                        crop_weight * c.crop_cost
                        + 0.02 * _preferred_y_dist(kind, c)
                        - 0.002 * c.effective_clearance
                    ),
                    -c.crop_cost,
                    -c.crop_idx,
                ),
            )
            chosen.append(best)
        return chosen

    # Split into contiguous feasible segments so an unresolvable event never disrupts DP elsewhere.
    result: list[_CandidatePlacement | None] = [None] * n
    seg_start = 0
    while seg_start < n:
        if not feasible_lists[seg_start]:
            seg_start += 1
            continue
        seg_end = seg_start
        while seg_end < n and feasible_lists[seg_end]:
            seg_end += 1

        seg_len = seg_end - seg_start
        seg_feas = feasible_lists[seg_start:seg_end]
        seg_ov = seq_overlays[seg_start:seg_end]

        # Pass 1: exact max-min bottleneck safe clearance over the segment.
        step_bottlenecks = [
            max(min(c.effective_clearance, safe_clearance_cap) for c in feas) for feas in seg_feas
        ]
        tau_star = min(step_bottlenecks)

        restricted: list[list[_CandidatePlacement]] = [
            [c for c in feas if min(c.effective_clearance, safe_clearance_cap) >= tau_star - 1e-9]
            for feas in seg_feas
        ]

        # Pass 2: exact Viterbi DP minimizing weighted movement + crop cost on the tau*-optimal DAG.
        # Each DP value is (primary_cost, crop_cost_sum, -raw_clearance_sum, crop_idx_sum).
        dp_cost: list[list[tuple[float, float, float, int]]] = []
        dp_prev: list[list[int]] = []

        first_kind = seg_ov[0].kind
        row0: list[tuple[float, float, float, int]] = []
        for c in restricted[0]:
            p_cost = (
                crop_weight * c.crop_cost
                + 0.02 * _preferred_y_dist(first_kind, c)
                - 0.002 * c.effective_clearance
            )
            row0.append((p_cost, c.crop_cost, -c.effective_clearance, c.crop_idx))
        dp_cost.append(row0)
        dp_prev.append([-1] * len(restricted[0]))

        for step in range(1, seg_len):
            prev_cands = restricted[step - 1]
            curr_cands = restricted[step]
            kind = seg_ov[step].kind
            prev_costs = dp_cost[step - 1]
            curr_row: list[tuple[float, float, float, int]] = []
            curr_back: list[int] = []

            for c in curr_cands:
                node_cost = (
                    crop_weight * c.crop_cost
                    + 0.02 * _preferred_y_dist(kind, c)
                    - 0.002 * c.effective_clearance
                )
                best_val: tuple[float, float, float, int] | None = None
                best_pi = 0
                for pi, pc in enumerate(prev_cands):
                    move = _box_movement(pc, c)
                    pv = prev_costs[pi]
                    cand_val = (
                        pv[0] + movement_weight * move + node_cost,
                        pv[1] + c.crop_cost,
                        pv[2] - c.effective_clearance,
                        pv[3] + c.crop_idx,
                    )
                    if best_val is None or cand_val < best_val:
                        best_val = cand_val
                        best_pi = pi
                assert best_val is not None
                curr_row.append(best_val)
                curr_back.append(best_pi)

            dp_cost.append(curr_row)
            dp_prev.append(curr_back)

        last_row = dp_cost[-1]
        best_last = min(range(len(last_row)), key=lambda i: last_row[i])
        picks: list[_CandidatePlacement] = [restricted[-1][best_last]]
        cursor = best_last
        for step in range(seg_len - 1, 0, -1):
            cursor = dp_prev[step][cursor]
            picks.append(restricted[step - 1][cursor])
        picks.reverse()

        for offset, pick in enumerate(picks):
            result[seg_start + offset] = pick
        seg_start = seg_end

    return result


def _partition_non_overlapping_tracks(
    items: Sequence[OverlayRequest],
    priority_map: dict[OverlayKind, int],
) -> list[list[OverlayRequest]]:
    """Greedily partition overlays into non-overlapping chronological tracks by priority."""
    ordered = sorted(
        items, key=lambda o: (priority_map[o.kind], o.start_ms, o.end_ms, o.overlay_id)
    )
    tracks: list[list[OverlayRequest]] = []
    for ov in ordered:
        placed = False
        for track in tracks:
            if track[0].kind == ov.kind and track[-1].end_ms <= ov.start_ms:
                track.append(ov)
                placed = True
                break
        if not placed:
            tracks.append([ov])
    return tracks


def _collect_colliding_ids(
    candidates: Sequence[_CandidatePlacement],
    active_obstacles: Sequence[_ProjectedObstacle],
) -> tuple[str, ...]:
    ids: set[str] = set()
    for cand in candidates:
        ids.update(cand.colliding_hard_ids)
    if not ids:
        for obs in active_obstacles:
            if obs.mandatory_avoid:
                ids.add(obs.obstacle_id)
    return tuple(sorted(ids))


def optimize_spatial_temporal_placement(
    overlays: Sequence[OverlayRequest],
    obstacles: Sequence[TrackedPolygonObstacle],
    candidate_crops: Sequence[CandidateCrop],
    *,
    platform: PlatformProfile = "reels",
    dilate_uncertainty: bool = True,
    temporal_coupling: bool = True,
    movement_weight: float = 0.35,
    crop_weight: float = 0.25,
    canvas_height_px: int = DEFAULT_CANVAS_HEIGHT_PX,
) -> PlacementOptimizationResult:
    """Optimize 2D overlay boxes and framing crops across time with uncertainty dilation.

    Strict fail-stop invariants:
    - Never shrinks font size below ``overlay.min_font_px`` or resizes
      ``width_norm``/``height_norm``.
    - Never mutates ``overlay.canonical_text`` (Kurdish Invariant #1).
    - Never silently places an overlapping overlay: mandatory collisions across all crops escalate
      to ``status="needs_review"`` listing every colliding ``obstacle_id``; optional collisions
      receive ``status="suppressed"`` with explicit ``suppression_reason`` and colliding IDs.
    """
    if platform not in PLATFORM_UI_EXCLUSIONS:
        raise PlacementOptimizerError(f"unsupported platform profile: {platform!r}")
    if not candidate_crops:
        raise PlacementOptimizerError("candidate_crops must be non-empty")
    if not _is_real_number(movement_weight) or not math.isfinite(float(movement_weight)):
        raise ValueError("movement_weight must be a finite number")
    if float(movement_weight) < 0.0:
        raise ValueError(f"movement_weight must be >= 0.0, got {movement_weight!r}")
    if not _is_real_number(crop_weight) or not math.isfinite(float(crop_weight)):
        raise ValueError("crop_weight must be a finite number")
    if float(crop_weight) < 0.0:
        raise ValueError(f"crop_weight must be >= 0.0, got {crop_weight!r}")
    if type(canvas_height_px) is not int or canvas_height_px <= 0:
        raise ValueError(f"canvas_height_px must be a positive integer, got {canvas_height_px!r}")

    seen_crop_ids: set[str] = set()
    for crop in candidate_crops:
        if crop.crop_id in seen_crop_ids:
            raise PlacementOptimizerError(f"duplicate crop_id: {crop.crop_id!r}")
        seen_crop_ids.add(crop.crop_id)

    seen_overlay_ids: set[str] = set()
    for ov in overlays:
        if ov.overlay_id in seen_overlay_ids:
            raise PlacementOptimizerError(f"duplicate overlay_id: {ov.overlay_id!r}")
        seen_overlay_ids.add(ov.overlay_id)

    if not overlays:
        return PlacementOptimizationResult(
            platform=platform,
            decisions=(),
            worst_uninterrupted_overlap_ms=0,
            review_count=0,
            suppressed_count=0,
            placed_count=0,
            total_movement_cost=0.0,
            total_crop_cost=0.0,
            min_clearance_margin=0.0,
            dilate_uncertainty=dilate_uncertainty,
            temporal_coupling=temporal_coupling,
        )

    ui_exclusions = PLATFORM_UI_EXCLUSIONS[platform]
    primary_crop_id = candidate_crops[0].crop_id

    decisions_by_id: dict[str, PlacementDecision] = {}
    placed_hard_boxes: list[tuple[str, int, int, tuple[float, float, float, float]]] = []
    committed_crops: list[tuple[int, int, str]] = []
    review_overlap_intervals: list[tuple[int, int]] = []

    def _locked_crops_for(ov: OverlayRequest) -> tuple[str, ...]:
        locked = {
            cid for s_ms, e_ms, cid in committed_crops if e_ms > ov.start_ms and s_ms < ov.end_ms
        }
        return tuple(sorted(locked))

    def _solve_track(track: Sequence[OverlayRequest]) -> None:
        valid_overlays: list[OverlayRequest] = []
        valid_candidates: list[tuple[_CandidatePlacement, ...]] = []
        all_obstacles_by_id: dict[str, list[_ProjectedObstacle]] = {}

        for ov in track:
            box_height_px = float(ov.height_norm) * float(canvas_height_px)
            if box_height_px + 1e-6 < float(ov.min_font_px):
                if ov.mandatory:
                    decisions_by_id[ov.overlay_id] = PlacementDecision(
                        overlay_id=ov.overlay_id,
                        kind=ov.kind,
                        start_ms=ov.start_ms,
                        end_ms=ov.end_ms,
                        status="needs_review",
                        crop_id=primary_crop_id,
                        box_norm=None,
                        clearance_margin=-1.0,
                        movement_cost=0.0,
                        crop_cost=float(candidate_crops[0].crop_cost),
                        font_px=ov.min_font_px,
                        canonical_text=ov.canonical_text,
                        used_alternate_crop=False,
                        suppression_reason="below_min_reading_size",
                        colliding_obstacle_ids=("min_reading_size",),
                    )
                    review_overlap_intervals.append((ov.start_ms, ov.end_ms))
                else:
                    decisions_by_id[ov.overlay_id] = PlacementDecision(
                        overlay_id=ov.overlay_id,
                        kind=ov.kind,
                        start_ms=ov.start_ms,
                        end_ms=ov.end_ms,
                        status="suppressed",
                        crop_id=None,
                        box_norm=None,
                        clearance_margin=-1.0,
                        movement_cost=0.0,
                        crop_cost=0.0,
                        font_px=ov.min_font_px,
                        canonical_text=ov.canonical_text,
                        used_alternate_crop=False,
                        suppression_reason="below_min_reading_size",
                        colliding_obstacle_ids=("min_reading_size",),
                    )
                continue

            locked_crop_ids = _locked_crops_for(ov)
            if len(locked_crop_ids) > 1:
                # Fail closed: an overlay spanning conflicting committed crops cannot silently
                # fall back to an arbitrary third crop or ignore framing cuts.
                conflict_ids = tuple(f"crop_conflict:{cid}" for cid in locked_crop_ids)
                if ov.mandatory:
                    decisions_by_id[ov.overlay_id] = PlacementDecision(
                        overlay_id=ov.overlay_id,
                        kind=ov.kind,
                        start_ms=ov.start_ms,
                        end_ms=ov.end_ms,
                        status="needs_review",
                        crop_id=None,
                        box_norm=None,
                        clearance_margin=-1.0,
                        movement_cost=0.0,
                        crop_cost=0.0,
                        font_px=ov.min_font_px,
                        canonical_text=ov.canonical_text,
                        used_alternate_crop=False,
                        suppression_reason="conflicting_committed_crops",
                        colliding_obstacle_ids=conflict_ids,
                    )
                    review_overlap_intervals.append((ov.start_ms, ov.end_ms))
                else:
                    decisions_by_id[ov.overlay_id] = PlacementDecision(
                        overlay_id=ov.overlay_id,
                        kind=ov.kind,
                        start_ms=ov.start_ms,
                        end_ms=ov.end_ms,
                        status="suppressed",
                        crop_id=None,
                        box_norm=None,
                        clearance_margin=-1.0,
                        movement_cost=0.0,
                        crop_cost=0.0,
                        font_px=ov.min_font_px,
                        canonical_text=ov.canonical_text,
                        used_alternate_crop=False,
                        suppression_reason="conflicting_committed_crops",
                        colliding_obstacle_ids=conflict_ids,
                    )
                continue

            crop_indices = (
                [i for i, c in enumerate(candidate_crops) if c.crop_id == locked_crop_ids[0]]
                if len(locked_crop_ids) == 1
                else list(range(len(candidate_crops)))
            )
            ov_cands: list[_CandidatePlacement] = []
            ov_obs: list[_ProjectedObstacle] = []
            for ci in crop_indices:
                crop = candidate_crops[ci]
                active_obs = _collect_active_obstacles(
                    ov,
                    crop,
                    obstacles,
                    ui_exclusions,
                    placed_hard_boxes,
                    dilate_uncertainty=dilate_uncertainty,
                )
                ov_obs.extend(active_obs)
                ov_cands.extend(_generate_crop_candidates(ov, ci, crop, active_obs, ui_exclusions))

            valid_overlays.append(ov)
            valid_candidates.append(tuple(ov_cands))
            all_obstacles_by_id[ov.overlay_id] = ov_obs

        if not valid_overlays:
            return

        picks = _solve_sequence_dp(
            valid_overlays,
            valid_candidates,
            temporal_coupling=temporal_coupling,
            movement_weight=float(movement_weight),
            crop_weight=float(crop_weight),
            safe_clearance_cap=DEFAULT_SAFE_CLEARANCE_CAP,
        )

        prev_pick: _CandidatePlacement | None = None
        for idx, ov in enumerate(valid_overlays):
            pick = picks[idx]
            cands = valid_candidates[idx]
            ov_active_obs = all_obstacles_by_id[ov.overlay_id]

            if pick is not None:
                move_cost = 0.0 if prev_pick is None else _box_movement(prev_pick, pick)
                decisions_by_id[ov.overlay_id] = PlacementDecision(
                    overlay_id=ov.overlay_id,
                    kind=ov.kind,
                    start_ms=ov.start_ms,
                    end_ms=ov.end_ms,
                    status="placed",
                    crop_id=pick.crop_id,
                    box_norm=pick.box,
                    clearance_margin=pick.hard_clearance,
                    movement_cost=move_cost,
                    crop_cost=pick.crop_cost,
                    font_px=ov.min_font_px,
                    canonical_text=ov.canonical_text,
                    used_alternate_crop=(pick.crop_id != primary_crop_id),
                    suppression_reason=None,
                    colliding_obstacle_ids=(),
                )
                placed_hard_boxes.append(
                    (f"overlay:{ov.overlay_id}", ov.start_ms, ov.end_ms, pick.box)
                )
                committed_crops.append((ov.start_ms, ov.end_ms, pick.crop_id))
                prev_pick = pick
            else:
                colliding_ids = _collect_colliding_ids(cands, ov_active_obs)
                if ov.mandatory:
                    # Report diagnostic least-overlap candidate without mutating text/font.
                    primary_cands = [c for c in cands if c.crop_id == primary_crop_id] or list(
                        cands
                    )
                    best_diag = max(primary_cands, key=lambda c: c.hard_clearance)
                    decisions_by_id[ov.overlay_id] = PlacementDecision(
                        overlay_id=ov.overlay_id,
                        kind=ov.kind,
                        start_ms=ov.start_ms,
                        end_ms=ov.end_ms,
                        status="needs_review",
                        crop_id=best_diag.crop_id,
                        box_norm=best_diag.box,
                        clearance_margin=best_diag.hard_clearance,
                        movement_cost=0.0,
                        crop_cost=best_diag.crop_cost,
                        font_px=ov.min_font_px,
                        canonical_text=ov.canonical_text,
                        used_alternate_crop=(best_diag.crop_id != primary_crop_id),
                        suppression_reason=None,
                        colliding_obstacle_ids=colliding_ids,
                    )
                    # Record exact temporal overlap against the diagnostic placement's collisions.
                    diag_col_ids = best_diag.colliding_hard_ids or colliding_ids
                    obs_intervals: list[tuple[int, int]] = []
                    for obs in ov_active_obs:
                        if obs.obstacle_id not in diag_col_ids:
                            continue
                        s = ov.start_ms if obs.start_ms is None else max(ov.start_ms, obs.start_ms)
                        e = ov.end_ms if obs.end_ms is None else min(ov.end_ms, obs.end_ms)
                        if e > s:
                            obs_intervals.append((s, e))
                    if obs_intervals:
                        review_overlap_intervals.extend(obs_intervals)
                    else:
                        review_overlap_intervals.append((ov.start_ms, ov.end_ms))
                else:
                    decisions_by_id[ov.overlay_id] = PlacementDecision(
                        overlay_id=ov.overlay_id,
                        kind=ov.kind,
                        start_ms=ov.start_ms,
                        end_ms=ov.end_ms,
                        status="suppressed",
                        crop_id=None,
                        box_norm=None,
                        clearance_margin=max((c.hard_clearance for c in cands), default=-1.0),
                        movement_cost=0.0,
                        crop_cost=0.0,
                        font_px=ov.min_font_px,
                        canonical_text=ov.canonical_text,
                        used_alternate_crop=False,
                        suppression_reason="all_placements_occluded",
                        colliding_obstacle_ids=colliding_ids,
                    )
                prev_pick = None

    mandatory_overlays = [o for o in overlays if o.mandatory]
    optional_overlays = [o for o in overlays if not o.mandatory]

    for track in _partition_non_overlapping_tracks(mandatory_overlays, _MANDATORY_PRIORITY):
        _solve_track(track)
    for track in _partition_non_overlapping_tracks(optional_overlays, _OPTIONAL_PRIORITY):
        _solve_track(track)

    ordered_decisions = tuple(decisions_by_id[ov.overlay_id] for ov in overlays)

    # Strict Invariant #1 + minimum-reading-size post-verification.
    for ov, dec in zip(overlays, ordered_decisions, strict=True):
        if dec.canonical_text != ov.canonical_text:
            raise PlacementOptimizerError(
                f"Invariant #1 violation on {ov.overlay_id}: canonical_text mutated"
            )
        if dec.font_px < ov.min_font_px:
            raise PlacementOptimizerError(
                f"Font shrink violation on {ov.overlay_id}: {dec.font_px} < {ov.min_font_px}"
            )

    merged_overlaps = _merge_intervals_ms(review_overlap_intervals)
    worst_overlap_ms = max((e - s for s, e in merged_overlaps), default=0)
    placed_decisions = [d for d in ordered_decisions if d.status == "placed"]
    active_clearances = [
        d.clearance_margin for d in ordered_decisions if d.status in ("placed", "needs_review")
    ]

    return PlacementOptimizationResult(
        platform=platform,
        decisions=ordered_decisions,
        worst_uninterrupted_overlap_ms=worst_overlap_ms,
        review_count=sum(1 for d in ordered_decisions if d.status == "needs_review"),
        suppressed_count=sum(1 for d in ordered_decisions if d.status == "suppressed"),
        placed_count=len(placed_decisions),
        total_movement_cost=sum(d.movement_cost for d in placed_decisions),
        total_crop_cost=sum(d.crop_cost for d in placed_decisions),
        min_clearance_margin=min(active_clearances) if active_clearances else 0.0,
        dilate_uncertainty=dilate_uncertainty,
        temporal_coupling=temporal_coupling,
    )
