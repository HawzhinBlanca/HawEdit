"""Strict fail-stop editorial plan verification (tokens, repeats, context, sync, placement)."""

from __future__ import annotations

import hmac
import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

from hawedit.editorial.plan import EditorialPlan, SpanUse
from hawedit.editorial.source import Observation, Token
from hawedit.editorial.time import RationalInterval, RationalSeconds

__all__ = [
    "DEFAULT_MAX_AUDIO_OVERLAP",
    "DEFAULT_MAX_CONTEMPORANEOUS_SKEW",
    "DEFAULT_MAX_LJ_CUT_OVERLAP",
    "EditorialVerificationError",
    "PlacementCheckResult",
    "PlacementDecision",
    "PlacementEnvelope",
    "VerificationIssue",
    "VerificationReport",
    "verify_editorial_plan",
]

DEFAULT_MAX_CONTEMPORANEOUS_SKEW: Final[RationalSeconds] = RationalSeconds(1, 4)
DEFAULT_MAX_LJ_CUT_OVERLAP: Final[RationalSeconds] = RationalSeconds(2, 1)
DEFAULT_MAX_AUDIO_OVERLAP: Final[RationalSeconds] = RationalSeconds(1, 4)

_NON_SPEECH_AUDIO_ROLES: Final[frozenset[str]] = frozenset(
    {"music_bed", "room_tone", "sfx", "ambience"}
)
_REACTION_VIDEO_ROLES: Final[frozenset[str]] = frozenset(
    {"reaction", "reaction_cutaway", "listener_reaction"}
)
_EXEMPT_VIDEO_ROLES: Final[frozenset[str]] = frozenset({"broll", "title_card", "end_card"})
_REACTION_EVIDENCE_OBS_KINDS: Final[frozenset[str]] = frozenset(
    {
        "camera_frame",
        "listener_face",
        "speaker_face",
        "reaction",
        "face",
        "head_nod",
        "smile_reaction",
        "expressive_shift",
    }
)

IssueSeverity = Literal["error", "warning"]
PlacementDecision = Literal["approved", "suppress", "needs_review"]
PlacementEnvelopeKind = Literal["subtitle", "graphic", "hook_banner", "callout", "platform_ui"]
_ENVELOPE_KINDS: Final[frozenset[str]] = frozenset(
    {"subtitle", "graphic", "hook_banner", "callout", "platform_ui"}
)
_REVIEW_DECISIONS: Final[frozenset[str]] = frozenset({"approved", "suppress", "needs_review"})


@dataclass(frozen=True, slots=True)
class PlacementEnvelope:
    """Normalized ``[0, 1]`` output-space overlay box verified against tracked observations."""

    envelope_id: str
    kind: PlacementEnvelopeKind
    dst_interval: RationalInterval
    box_norm: tuple[float, float, float, float]
    mandatory: bool = True
    suppressed: bool = False
    suppression_reason: str | None = None
    reviewed: bool = False
    review_decision: PlacementDecision | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.envelope_id, str) or not self.envelope_id.strip():
            raise ValueError("PlacementEnvelope.envelope_id must be a non-empty string")
        if self.kind not in _ENVELOPE_KINDS:
            raise ValueError(f"PlacementEnvelope.kind invalid: {self.kind!r}")
        if not isinstance(self.dst_interval, RationalInterval) or self.dst_interval.is_empty:
            raise ValueError("PlacementEnvelope.dst_interval must be a non-empty RationalInterval")
        if not isinstance(self.box_norm, tuple) or len(self.box_norm) != 4:
            raise ValueError("PlacementEnvelope.box_norm must be a (x0, y0, x1, y1) 4-tuple")
        x0, y0, x1, y1 = self.box_norm
        for val in (x0, y0, x1, y1):
            if isinstance(val, bool) or not isinstance(val, int | float) or not math.isfinite(val):
                raise ValueError(f"PlacementEnvelope.box_norm coordinate invalid: {val!r}")
            if not (0.0 <= float(val) <= 1.0):
                raise ValueError(f"PlacementEnvelope.box_norm coordinate outside [0, 1]: {val!r}")
        if x1 <= x0 or y1 <= y0:
            raise ValueError(f"PlacementEnvelope.box_norm must have positive area: {self.box_norm}")
        if type(self.mandatory) is not bool:
            raise TypeError("PlacementEnvelope.mandatory must be bool")
        if type(self.suppressed) is not bool:
            raise TypeError("PlacementEnvelope.suppressed must be bool")
        if type(self.reviewed) is not bool:
            raise TypeError("PlacementEnvelope.reviewed must be bool")
        if self.suppressed and (
            not isinstance(self.suppression_reason, str) or not self.suppression_reason.strip()
        ):
            raise ValueError("Suppressed PlacementEnvelope requires a non-empty suppression_reason")
        if self.review_decision is not None and self.review_decision not in _REVIEW_DECISIONS:
            raise ValueError(f"PlacementEnvelope.review_decision invalid: {self.review_decision!r}")


@dataclass(frozen=True, slots=True)
class PlacementCheckResult:
    """Explicit collision and suppression/review verdict for one ``PlacementEnvelope``."""

    envelope_id: str
    status: Literal["clear", "suppressed", "approved_override", "needs_review", "suppress_required"]
    colliding_region_ids: tuple[str, ...]
    decision: PlacementDecision
    reason: str


@dataclass(frozen=True, slots=True)
class VerificationIssue:
    """One structured verification failure or warning emitted by ``verify_editorial_plan``."""

    severity: IssueSeverity
    code: str
    message: str
    entity_id: str | None = None
    colliding_region_ids: tuple[str, ...] = ()
    recommended_decision: PlacementDecision | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "severity": self.severity,
            "code": self.code,
            "message": self.message,
        }
        if self.entity_id is not None:
            payload["entity_id"] = self.entity_id
        if self.colliding_region_ids:
            payload["colliding_region_ids"] = list(self.colliding_region_ids)
        if self.recommended_decision is not None:
            payload["recommended_decision"] = self.recommended_decision
        return payload


@dataclass(frozen=True, slots=True)
class VerificationReport:
    """Structured result of verifying an ``EditorialPlan``."""

    passed: bool
    plan_digest: str
    issues: tuple[VerificationIssue, ...]
    placement_results: tuple[PlacementCheckResult, ...] = ()
    covered_token_ids: tuple[str, ...] = ()
    repeated_token_ids: tuple[str, ...] = ()

    @property
    def errors(self) -> tuple[VerificationIssue, ...]:
        return tuple(i for i in self.issues if i.severity == "error")

    @property
    def warnings(self) -> tuple[VerificationIssue, ...]:
        return tuple(i for i in self.issues if i.severity == "warning")

    def raise_if_failed(self) -> None:
        if not self.passed:
            raise EditorialVerificationError(self)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "plan_digest": self.plan_digest,
            "issues": [i.to_dict() for i in self.issues],
            "placement_results": [
                {
                    "envelope_id": r.envelope_id,
                    "status": r.status,
                    "colliding_region_ids": list(r.colliding_region_ids),
                    "decision": r.decision,
                    "reason": r.reason,
                }
                for r in self.placement_results
            ],
            "covered_token_ids": list(self.covered_token_ids),
            "repeated_token_ids": list(self.repeated_token_ids),
        }


class EditorialVerificationError(ValueError):
    """Raised when an ``EditorialPlan`` fails one or more strict verification invariants."""

    def __init__(self, report: VerificationReport) -> None:
        self.report = report
        error_lines = [f"[{i.code}] {i.message}" for i in report.errors]
        summary = "; ".join(error_lines) if error_lines else "Editorial plan verification failed"
        super().__init__(summary)


def _extract_handle_seconds(su: SpanUse, key_base: str) -> RationalSeconds | None:
    """Parse optional audio handle metadata (``handle_in`` / ``handle_in_ms``)."""
    ms_key = f"{key_base}_ms"
    if key_base in su.metadata:
        raw = su.metadata[key_base]
        if isinstance(raw, Mapping) and set(raw.keys()) == {"num", "den"}:
            return RationalSeconds.from_dict(raw)
        raise ValueError(f"SpanUse {su.id!r} metadata.{key_base} must be RationalSeconds dict")
    if ms_key in su.metadata:
        raw_ms = su.metadata[ms_key]
        if isinstance(raw_ms, bool) or not isinstance(raw_ms, int):
            raise ValueError(f"SpanUse {su.id!r} metadata.{ms_key} must be an integer")
        return RationalSeconds.from_ms(raw_ms)
    return None


def _polygon_box_overlap_area(
    poly: tuple[tuple[float, float], ...],
    box: tuple[float, float, float, float],
) -> float:
    """Exact 2D overlap area between ``poly`` (nonzero winding, any topology) and ``box``.

    Partitions ``[by0, by1]`` into horizontal slabs at all polygon vertices, edge-edge
    intersections, and edge-vertical-box intersections so every slab has linear non-crossing
    edge segments and exact midpoint trapezoidal integration (immune to signed Shoelace
    cancellation on bowties/figure-8 polygons while keeping 0-area boundary touches at 0.0).
    """
    n = len(poly)
    if n < 3:
        return 0.0
    bx0, by0, bx1, by1 = box
    if bx1 <= bx0 or by1 <= by0:
        return 0.0
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    if max(xs) <= bx0 or min(xs) >= bx1 or max(ys) <= by0 or min(ys) >= by1:
        return 0.0

    edges: list[tuple[float, float, float, float]] = [
        (poly[i][0], poly[i][1], poly[(i + 1) % n][0], poly[(i + 1) % n][1]) for i in range(n)
    ]

    crit_ys: list[float] = [by0, by1]
    for _ax, ay, _bx, _by in edges:
        if by0 < ay < by1:
            crit_ys.append(ay)

    # Edge crossings against box vertical lines x = bx0, bx1.
    for ax, ay, bx, by in edges:
        dx = bx - ax
        if abs(dx) > 1e-15:
            for xb in (bx0, bx1):
                t = (xb - ax) / dx
                if 0.0 < t < 1.0:
                    iy = ay + t * (by - ay)
                    if by0 < iy < by1:
                        crit_ys.append(iy)

    # Pairwise edge-edge intersections (resolves bowties / self-intersecting loops exactly).
    for i in range(n):
        p1x, p1y, p2x, p2y = edges[i]
        d1x = p2x - p1x
        d1y = p2y - p1y
        for j in range(i + 1, n):
            p3x, p3y, p4x, p4y = edges[j]
            d2x = p4x - p3x
            d2y = p4y - p3y
            denom = d1x * d2y - d1y * d2x
            if abs(denom) <= 1e-15:
                continue
            rx = p3x - p1x
            ry = p3y - p1y
            t = (rx * d2y - ry * d2x) / denom
            u = (rx * d1y - ry * d1x) / denom
            if 0.0 < t < 1.0 and 0.0 < u < 1.0:
                iy = p1y + t * d1y
                if by0 < iy < by1:
                    crit_ys.append(iy)

    crit_ys.sort()
    area = 0.0
    for k in range(len(crit_ys) - 1):
        y_lo = crit_ys[k]
        y_hi = crit_ys[k + 1]
        h = y_hi - y_lo
        if h <= 1e-15:
            continue
        ym = 0.5 * (y_lo + y_hi)
        crossings: list[tuple[float, int]] = []
        for ax, ay, bx, by in edges:
            if ay == by:
                continue
            lo_ey = ay if ay < by else by
            hi_ey = by if ay < by else ay
            if lo_ey < ym < hi_ey:
                t = (ym - ay) / (by - ay)
                x_cross = ax + t * (bx - ax)
                crossings.append((x_cross, 1 if by > ay else -1))
        if len(crossings) < 2:
            continue
        crossings.sort(key=lambda item: item[0])
        winding = 0
        slab_width = 0.0
        for idx in range(len(crossings) - 1):
            winding += crossings[idx][1]
            if winding != 0:
                seg_lo = crossings[idx][0]
                seg_hi = crossings[idx + 1][0]
                clipped_lo = seg_lo if seg_lo > bx0 else bx0
                clipped_hi = seg_hi if seg_hi < bx1 else bx1
                if clipped_hi > clipped_lo:
                    slab_width += clipped_hi - clipped_lo
        area += h * slab_width
    return area


def _polygon_intersects_box(
    poly: tuple[tuple[float, float], ...],
    box: tuple[float, float, float, float],
) -> bool:
    """Return True iff polygon and box share positive interior area (boundary touch is False)."""
    return _polygon_box_overlap_area(poly, box) > 1e-12


def _observation_dst_intervals(
    plan: EditorialPlan,
    obs: Observation,
) -> tuple[RationalInterval, ...]:
    """Resolve an observation's destination timeline interval(s)."""
    if obs.coordinate_space == "output_norm":
        return (obs.interval,)
    if obs.coordinate_space != "source_norm":
        return ()
    if obs.source_id is not None:
        mapped = plan.map_source_to_dest_occurrences(obs.source_id, obs.interval, track="video")
        return tuple(m.dst_range for m in mapped)
    out: list[RationalInterval] = []
    for su in plan.span_uses:
        if su.track != "video":
            continue
        dst_iv = su.map_source_interval(obs.interval)
        if dst_iv is not None:
            out.append(dst_iv)
    return tuple(out)


def _matching_tokens_for_audio_span(su: SpanUse, tokens: Sequence[Token]) -> list[Token]:
    return [tok for tok in tokens if tok.source_id is None or tok.source_id == su.source_id]


def verify_editorial_plan(
    plan: EditorialPlan,
    *,
    require_contemporaneous_video: bool = True,
    check_context_closure: bool = True,
    placement_envelopes: Sequence[PlacementEnvelope] = (),
    max_contemporaneous_skew: RationalSeconds = DEFAULT_MAX_CONTEMPORANEOUS_SKEW,
    max_lj_cut_overlap: RationalSeconds = DEFAULT_MAX_LJ_CUT_OVERLAP,
    max_audio_overlap: RationalSeconds = DEFAULT_MAX_AUDIO_OVERLAP,
) -> VerificationReport:
    """Strictly verify an ``EditorialPlan`` and return a full ``VerificationReport``."""
    if not isinstance(plan, EditorialPlan):
        raise TypeError(f"Expected EditorialPlan, got {type(plan).__name__}")
    if (
        max_contemporaneous_skew.is_negative
        or max_lj_cut_overlap.is_negative
        or max_audio_overlap.is_negative
    ):
        raise ValueError("Verification tolerances must be non-negative RationalSeconds")

    issues: list[VerificationIssue] = []
    plan_digest = plan.plan_digest()

    # 0. Verify embedded sha256 signature if present.
    if plan.signature is not None:
        sig = plan.signature
        expected_sig = f"sha256:{plan_digest}"
        if sig.startswith("sha256:"):
            if not hmac.compare_digest(sig, expected_sig):
                issues.append(
                    VerificationIssue(
                        severity="error",
                        code="invalid_plan_signature",
                        message=(
                            f"EditorialPlan signature mismatch: got {sig!r}, "
                            f"expected {expected_sig!r}"
                        ),
                    )
                )
        elif len(sig) == 64 and all(ch in "0123456789abcdefABCDEF" for ch in sig):
            if not hmac.compare_digest(sig.lower(), plan_digest):
                issues.append(
                    VerificationIssue(
                        severity="error",
                        code="invalid_plan_signature",
                        message=(
                            f"EditorialPlan digest signature mismatch: got {sig!r}, "
                            f"expected {plan_digest!r}"
                        ),
                    )
                )
        else:
            issues.append(
                VerificationIssue(
                    severity="error",
                    code="invalid_plan_signature",
                    message=(
                        f"EditorialPlan signature has unsupported or malformed format: "
                        f"got {sig!r}, expected {expected_sig!r}"
                    ),
                )
            )

    audio_spans = sorted(
        (su for su in plan.span_uses if su.track == "audio"),
        key=lambda su: (su.dst_range.start, su.dst_range.end, su.id),
    )
    speech_audio_spans = [su for su in audio_spans if su.role not in _NON_SPEECH_AUDIO_ROLES]
    video_spans = sorted(
        (su for su in plan.span_uses if su.track == "video"),
        key=lambda su: (su.dst_range.start, su.dst_range.end, su.id),
    )

    # 1. Ordered token coverage per occurrence + zero mid-token cuts + explicit is_repeat flags.
    token_occurrences: dict[str, list[SpanUse]] = defaultdict(list)
    occurrence_token_orders: dict[str, list[tuple[RationalSeconds, str]]] = {}

    for su in speech_audio_spans:
        candidates = _matching_tokens_for_audio_span(su, plan.tokens)
        covered_in_su: list[tuple[RationalSeconds, RationalSeconds, str]] = []
        for tok in candidates:
            iv = tok.source_interval
            # Strict E3 zero mid-word / mid-token cut check.
            if iv.start < su.src_range.start < iv.end:
                issues.append(
                    VerificationIssue(
                        severity="error",
                        code="mid_token_cut",
                        entity_id=su.id,
                        message=(
                            f"Audio SpanUse {su.id!r} src_range.start ({su.src_range.start}) "
                            f"slices token {tok.id!r} ({tok.text!r}) [{iv.start}, {iv.end})"
                        ),
                    )
                )
                continue
            if iv.start < su.src_range.end < iv.end:
                issues.append(
                    VerificationIssue(
                        severity="error",
                        code="mid_token_cut",
                        entity_id=su.id,
                        message=(
                            f"Audio SpanUse {su.id!r} src_range.end ({su.src_range.end}) "
                            f"slices token {tok.id!r} ({tok.text!r}) [{iv.start}, {iv.end})"
                        ),
                    )
                )
                continue
            if su.src_range.contains_interval(iv):
                dst_iv = su.map_source_interval(iv)
                assert dst_iv is not None
                covered_in_su.append((iv.start, dst_iv.start, tok.id))
                token_occurrences[tok.id].append(su)

        # Verify monotonic source-to-dest ordering inside this occurrence.
        covered_in_su.sort(key=lambda item: (item[0], item[2]))
        for i in range(1, len(covered_in_su)):
            if covered_in_su[i][1] < covered_in_su[i - 1][1]:
                issues.append(
                    VerificationIssue(
                        severity="error",
                        code="unordered_token_coverage",
                        entity_id=su.id,
                        message=(
                            f"SpanUse {su.id!r} reverses token order between "
                            f"{covered_in_su[i - 1][2]!r} and {covered_in_su[i][2]!r}"
                        ),
                    )
                )
        occurrence_token_orders[su.id] = [(dst_s, tid) for _, dst_s, tid in covered_in_su]

    # Check explicit is_repeat flags for repeated speech tokens.
    repeated_token_ids: list[str] = []
    for tok_id, occs in sorted(token_occurrences.items()):
        if len(occs) > 1:
            repeated_token_ids.append(tok_id)
            unflagged = [su.id for su in occs if not su.is_repeat]
            if len(unflagged) > 1:
                issues.append(
                    VerificationIssue(
                        severity="error",
                        code="undeclared_token_repeat",
                        entity_id=tok_id,
                        message=(
                            f"Source token {tok_id!r} repeats across {len(occs)} audio occurrences "
                            f"but {len(unflagged)} lack is_repeat=True: {unflagged}"
                        ),
                    )
                )

    # Check explicit is_repeat flags for repeated source video sub-intervals.
    for i in range(len(video_spans)):
        va = video_spans[i]
        for j in range(i + 1, len(video_spans)):
            vb = video_spans[j]
            if (
                va.source_id == vb.source_id
                and va.src_range.overlaps(vb.src_range)
                and not va.is_repeat
                and not vb.is_repeat
            ):
                issues.append(
                    VerificationIssue(
                        severity="error",
                        code="undeclared_video_repeat",
                        entity_id=vb.id,
                        message=(
                            f"Video SpanUse {va.id!r} and {vb.id!r} repeat overlapping source "
                            f"footage on {va.source_id!r} without is_repeat=True"
                        ),
                    )
                )

    # Check beat token coverage and intra-occurrence ordering.
    covered_token_set = set(token_occurrences.keys())
    delivered_beat_ids: set[str] = set()
    for beat in plan.beats:
        missing_toks = [tid for tid in beat.token_ids if tid not in covered_token_set]
        if missing_toks:
            issues.append(
                VerificationIssue(
                    severity="error",
                    code="uncovered_beat_token",
                    entity_id=beat.id,
                    message=(
                        f"Beat {beat.id!r} ({beat.purpose}) references token(s) not covered by "
                        f"any delivered audio SpanUse: {missing_toks}"
                    ),
                )
            )
        elif beat.token_ids:
            delivered_beat_ids.add(beat.id)

        if len(beat.token_ids) >= 2:
            # For every occurrence covering >= 2 tokens of this beat, check order matches beat.
            beat_pos = {tid: idx for idx, tid in enumerate(beat.token_ids)}
            for su_id, ordered_items in occurrence_token_orders.items():
                present_positions = [beat_pos[tid] for _, tid in ordered_items if tid in beat_pos]
                if len(present_positions) >= 2 and present_positions != sorted(present_positions):
                    issues.append(
                        VerificationIssue(
                            severity="error",
                            code="unordered_token_coverage",
                            entity_id=beat.id,
                            message=(
                                f"Beat {beat.id!r} tokens appear out of declared order in "
                                f"SpanUse {su_id!r}"
                            ),
                        )
                    )
            # Also verify non-repeat primary delivery order across occurrences.
            primary_starts: list[tuple[int, RationalSeconds, str]] = []
            for idx, tid in enumerate(beat.token_ids):
                occs = token_occurrences.get(tid, [])
                non_rep = [su for su in occs if not su.is_repeat]
                chosen = non_rep[0] if non_rep else (occs[0] if occs else None)
                if chosen is not None:
                    tok = plan.token_by_id(tid)
                    dst_iv = chosen.map_source_interval(tok.source_interval)
                    if dst_iv is not None:
                        primary_starts.append((idx, dst_iv.start, tid))
            for k in range(1, len(primary_starts)):
                if primary_starts[k][1] < primary_starts[k - 1][1]:
                    issues.append(
                        VerificationIssue(
                            severity="error",
                            code="unordered_token_coverage",
                            entity_id=beat.id,
                            message=(
                                f"Beat {beat.id!r} delivers token {primary_starts[k][2]!r} "
                                f"before earlier token {primary_starts[k - 1][2]!r} on timeline"
                            ),
                        )
                    )

    # 2. Context closure verification.
    if check_context_closure:
        reviewed_graphic_context: set[str] = set()
        for su in plan.span_uses:
            if su.track in ("graphic", "subtitle") and su.metadata.get("reviewed") is True:
                raw_ctx = su.metadata.get("satisfies_context_ids", ())
                if isinstance(raw_ctx, tuple | list):
                    for cid in raw_ctx:
                        if isinstance(cid, str) and cid.strip():
                            reviewed_graphic_context.add(cid)

        for beat in plan.beats:
            reviewed_for_beat = set(beat.reviewed_on_screen_context_ids) | reviewed_graphic_context
            for dep_id in beat.context_dependencies:
                if dep_id == beat.id:
                    issues.append(
                        VerificationIssue(
                            severity="error",
                            code="missing_context_dependency",
                            entity_id=beat.id,
                            message=(
                                f"Beat {beat.id!r} ({beat.purpose}) cannot satisfy its own "
                                f"context dependency {dep_id!r}"
                            ),
                        )
                    )
                    continue
                if (
                    dep_id not in covered_token_set
                    and dep_id not in delivered_beat_ids
                    and dep_id not in reviewed_for_beat
                ):
                    issues.append(
                        VerificationIssue(
                            severity="error",
                            code="missing_context_dependency",
                            entity_id=beat.id,
                            message=(
                                f"Beat {beat.id!r} ({beat.purpose}) depends on context {dep_id!r}, "
                                f"which is neither delivered in audio tokens nor satisfied by "
                                f"reviewed on-screen context"
                            ),
                        )
                    )

    # 3. Simultaneous source camera evidence (refuses fabricated non-contemporaneous reactions).
    if require_contemporaneous_video:
        obs_by_source: dict[str, list[Observation]] = defaultdict(list)
        unscoped_obs: list[Observation] = []
        for obs in plan.observations:
            if obs.source_id is not None:
                obs_by_source[obs.source_id].append(obs)
            else:
                unscoped_obs.append(obs)
        distinct_video_sources = {v.source_id for v in video_spans}

        non_exempt_video = [v for v in video_spans if v.role not in _EXEMPT_VIDEO_ROLES]
        overlaps_by_video: dict[
            str,
            list[
                tuple[
                    SpanUse, RationalInterval, RationalInterval, RationalInterval, RationalSeconds
                ]
            ],
        ] = {}
        video_has_contemp_body: dict[str, bool] = {}

        for v in non_exempt_video:
            pairs: list[
                tuple[
                    SpanUse, RationalInterval, RationalInterval, RationalInterval, RationalSeconds
                ]
            ] = []
            has_body = False
            for a in speech_audio_spans:
                dst_ov = v.dst_range.intersection(a.dst_range)
                if dst_ov is None:
                    continue
                v_src_ov = v.map_dest_interval(dst_ov)
                a_src_ov = a.map_dest_interval(dst_ov)
                assert v_src_ov is not None and a_src_ov is not None
                skew_start = abs(v_src_ov.start - a_src_ov.start)
                skew_end = abs(v_src_ov.end - a_src_ov.end)
                skew = skew_start if skew_start >= skew_end else skew_end
                if skew <= max_contemporaneous_skew:
                    has_body = True
                pairs.append((a, dst_ov, v_src_ov, a_src_ov, skew))
            overlaps_by_video[v.id] = pairs
            video_has_contemp_body[v.id] = has_body

        def _is_contemporaneous_lj_anchor(v: SpanUse, dst_ov: RationalInterval) -> bool:
            if video_has_contemp_body.get(v.id, False):
                return dst_ov.start == v.dst_range.start or dst_ov.end == v.dst_range.end
            # A split L-cut hold or J-cut lead span is legal only when continuously attached in
            # both destination and source time to an adjacent contemporaneous span on same source.
            for other in non_exempt_video:
                if other.id == v.id or other.source_id != v.source_id:
                    continue
                if not video_has_contemp_body.get(other.id, False):
                    continue
                # L-cut hold immediately trailing contemporaneous span `other`
                if (
                    v.dst_range.start == other.dst_range.end
                    and abs(v.src_range.start - other.src_range.end) <= max_contemporaneous_skew
                    and dst_ov.start == v.dst_range.start
                ):
                    return True
                # J-cut lead immediately preceding contemporaneous span `other`
                if (
                    v.dst_range.end == other.dst_range.start
                    and abs(v.src_range.end - other.src_range.start) <= max_contemporaneous_skew
                    and dst_ov.end == v.dst_range.end
                ):
                    return True
            return False

        for v in non_exempt_video:
            for a, dst_ov, v_src_ov, a_src_ov, skew in overlaps_by_video[v.id]:
                if skew <= max_contemporaneous_skew:
                    if v.role in _REACTION_VIDEO_ROLES:
                        source_obs = list(obs_by_source.get(v.source_id, ()))
                        if len(distinct_video_sources) == 1:
                            source_obs.extend(unscoped_obs)
                        cam_obs = [o for o in source_obs if o.kind in _REACTION_EVIDENCE_OBS_KINDS]
                        has_covering_obs = any(
                            o.interval.overlaps(
                                dst_ov
                                if o.coordinate_space in ("output_norm", "output_px")
                                else v_src_ov
                            )
                            for o in cam_obs
                        )
                        if not has_covering_obs:
                            issues.append(
                                VerificationIssue(
                                    severity="error",
                                    code="missing_reaction_camera_evidence",
                                    entity_id=v.id,
                                    message=(
                                        f"Reaction SpanUse {v.id!r} on {v.source_id!r} lacks "
                                        f"contemporaneous camera/reaction observation covering "
                                        f"[{v_src_ov.start}, {v_src_ov.end})"
                                    ),
                                )
                            )
                    continue

                if v.role in _REACTION_VIDEO_ROLES:
                    issues.append(
                        VerificationIssue(
                            severity="error",
                            code="non_contemporaneous_reaction",
                            entity_id=v.id,
                            message=(
                                f"Fabricated non-contemporaneous reaction refused: video {v.id!r} "
                                f"uses src [{v_src_ov.start}, {v_src_ov.end}) over audio {a.id!r} "
                                f"src [{a_src_ov.start}, {a_src_ov.end}) (skew={skew} > "
                                f"{max_contemporaneous_skew})"
                            ),
                        )
                    )
                    continue

                # Non-reaction video may overlap briefly only when anchored to a contemporaneous
                # body on the same source stream.
                is_legal_lj_cut = (
                    dst_ov.duration <= max_lj_cut_overlap
                    and _is_contemporaneous_lj_anchor(v, dst_ov)
                )
                if not is_legal_lj_cut:
                    issues.append(
                        VerificationIssue(
                            severity="error",
                            code="non_contemporaneous_video",
                            entity_id=v.id,
                            message=(
                                f"Non-contemporaneous video SpanUse {v.id!r} uses src "
                                f"[{v_src_ov.start}, {v_src_ov.end}) over audio {a.id!r} src "
                                f"[{a_src_ov.start}, {a_src_ov.end}) (skew={skew}, "
                                f"overlap={dst_ov.duration})"
                            ),
                        )
                    )

    # 4. Legal video lane non-overlap & audio overlaps / handles.
    video_by_lane: dict[str, list[SpanUse]] = defaultdict(list)
    for v in video_spans:
        lane = str(v.metadata.get("composite_lane", "primary"))
        video_by_lane[lane].append(v)
    for lane, lane_spans in video_by_lane.items():
        if not lane_spans:
            continue
        max_end_span = lane_spans[0]
        for cur_v in lane_spans[1:]:
            if cur_v.dst_range.start < max_end_span.dst_range.end:
                issues.append(
                    VerificationIssue(
                        severity="error",
                        code="video_track_overlap",
                        entity_id=cur_v.id,
                        message=(
                            f"Video lane {lane!r} overlaps between {max_end_span.id!r} "
                            f"[{max_end_span.dst_range.start}, {max_end_span.dst_range.end}) and "
                            f"{cur_v.id!r} [{cur_v.dst_range.start}, {cur_v.dst_range.end})"
                        ),
                    )
                )
            if cur_v.dst_range.end > max_end_span.dst_range.end:
                max_end_span = cur_v

    for a in audio_spans:
        for handle_key in ("handle_in", "handle_out"):
            try:
                h_val = _extract_handle_seconds(a, handle_key)
            except ValueError as exc:
                issues.append(
                    VerificationIssue(
                        severity="error",
                        code="invalid_audio_handle",
                        entity_id=a.id,
                        message=str(exc),
                    )
                )
                continue
            if h_val is not None:
                if h_val.is_negative:
                    issues.append(
                        VerificationIssue(
                            severity="error",
                            code="invalid_audio_handle",
                            entity_id=a.id,
                            message=(
                                f"Audio SpanUse {a.id!r} {handle_key} cannot be negative ({h_val})"
                            ),
                        )
                    )
                elif handle_key == "handle_in" and (a.src_range.start - h_val).is_negative:
                    issues.append(
                        VerificationIssue(
                            severity="error",
                            code="invalid_audio_handle",
                            entity_id=a.id,
                            message=(
                                f"Audio SpanUse {a.id!r} handle_in ({h_val}) precedes media start "
                                f"for src_range.start={a.src_range.start}"
                            ),
                        )
                    )

    speech_by_bus: dict[str, list[SpanUse]] = defaultdict(list)
    for a in speech_audio_spans:
        if a.role == "crosstalk":
            continue
        bus = str(a.metadata.get("audio_bus", "dialogue"))
        speech_by_bus[bus].append(a)
    for bus, bus_spans in speech_by_bus.items():
        for i in range(len(bus_spans)):
            a1 = bus_spans[i]
            for j in range(i + 1, len(bus_spans)):
                a2 = bus_spans[j]
                if a2.dst_range.start >= a1.dst_range.end:
                    break
                ov = a1.dst_range.overlap_duration(a2.dst_range)
                if ov > max_audio_overlap:
                    issues.append(
                        VerificationIssue(
                            severity="error",
                            code="illegal_audio_overlap",
                            entity_id=a2.id,
                            message=(
                                f"Audio bus {bus!r} spans {a1.id!r} and {a2.id!r} overlap by "
                                f"{ov} s (> max legal handle {max_audio_overlap} s)"
                            ),
                        )
                    )

    # 5. Spatial-temporal placement envelopes vs tracked observations.
    placement_results: list[PlacementCheckResult] = []
    if placement_envelopes:
        spatial_obs = [
            (obs, _observation_dst_intervals(plan, obs))
            for obs in plan.observations
            if obs.polygon and obs.coordinate_space in ("output_norm", "source_norm")
        ]
        for env in placement_envelopes:
            if not isinstance(env, PlacementEnvelope):
                raise TypeError(
                    f"placement_envelopes items must be PlacementEnvelope, got {type(env).__name__}"
                )
            hits: list[str] = []
            for obs, dst_ivs in spatial_obs:
                if not any(iv.overlaps(env.dst_interval) for iv in dst_ivs):
                    continue
                if _polygon_intersects_box(obs.polygon, env.box_norm):
                    hits.append(obs.id)
            colliding = tuple(sorted(set(hits)))
            if not colliding:
                placement_results.append(
                    PlacementCheckResult(
                        envelope_id=env.envelope_id,
                        status="clear",
                        colliding_region_ids=(),
                        decision="approved",
                        reason="No spatial-temporal collisions with tracked observations",
                    )
                )
                continue

            if env.suppressed and not env.mandatory:
                assert env.suppression_reason is not None
                placement_results.append(
                    PlacementCheckResult(
                        envelope_id=env.envelope_id,
                        status="suppressed",
                        colliding_region_ids=colliding,
                        decision="suppress",
                        reason=env.suppression_reason,
                    )
                )
                continue

            if env.reviewed and env.review_decision == "approved":
                placement_results.append(
                    PlacementCheckResult(
                        envelope_id=env.envelope_id,
                        status="approved_override",
                        colliding_region_ids=colliding,
                        decision="approved",
                        reason="Explicitly reviewed and approved placement override",
                    )
                )
                continue

            recommended: PlacementDecision = "needs_review" if env.mandatory else "suppress"
            status_val: Literal["needs_review", "suppress_required"] = (
                "needs_review" if env.mandatory else "suppress_required"
            )
            reason_msg = (
                f"Placement envelope {env.envelope_id!r} ({env.kind}) collides with "
                f"observation(s) {list(colliding)}; required decision={recommended!r}"
            )
            placement_results.append(
                PlacementCheckResult(
                    envelope_id=env.envelope_id,
                    status=status_val,
                    colliding_region_ids=colliding,
                    decision=recommended,
                    reason=reason_msg,
                )
            )
            issues.append(
                VerificationIssue(
                    severity="error",
                    code="placement_collision",
                    entity_id=env.envelope_id,
                    message=reason_msg,
                    colliding_region_ids=colliding,
                    recommended_decision=recommended,
                )
            )

    passed = not any(i.severity == "error" for i in issues)
    return VerificationReport(
        passed=passed,
        plan_digest=plan_digest,
        issues=tuple(issues),
        placement_results=tuple(placement_results),
        covered_token_ids=tuple(sorted(covered_token_set)),
        repeated_token_ids=tuple(sorted(repeated_token_ids)),
    )
