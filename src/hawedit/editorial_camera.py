"""Semi-Markov Dynamic Programming virtual camera and L/J-cut planner (vNext §3B).

Solves globally optimal shot segmentation and camera selection over `(time_idx, camera_id,
shot_duration)` with:
- Strict fail-stop refusal (`EditorialCameraError`) for any non-contemporaneous fabricated
  reaction (`source_start_ms != start_ms` or `source_end_ms != end_ms`, or missing simultaneous
  source pixels in single-camera mode).
- Pre-DP pruning of weak-identity and missing-reverse-angle camera options (never silently
  falls back to pruned/unverified feeds).
- Whole-shot scoring combining speaker visibility, synchronous listener reactions, editorial
  beat framing, semi-Markov duration cadence, 180-degree eyeline continuity (`left <-> right`
  reverse-angle coherence vs jump-cut penalty), and shot-reset costs.
- Verified L-cut and J-cut transitions with real source A/V handle coverage.
- Head-to-head `baseline_speaker_locked_shots`, full `decision_log` with counterfactual
  alternatives, and independent `allow_anticipatory_cuts` / `use_reaction_evidence` ablations.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Any, Final, Literal

__all__ = [
    "CameraAlternative",
    "CameraDecisionRecord",
    "CameraPlanResult",
    "CameraScale",
    "CameraSourceOption",
    "ContemporaneousReaction",
    "CutType",
    "EditorialBeatMarker",
    "EditorialCameraError",
    "EyelineDir",
    "PlannedCameraShot",
    "PrunedCameraOption",
    "SpeakerTurnSpan",
    "plan_camera_semi_markov",
    "snap_cuts_to_perceptual_anchors",
    "verify_contemporaneous_reactions",
]

CameraScale = Literal["wide", "medium", "closeup", "split_50_50"]
EyelineDir = Literal["left", "center", "right"]
CutType = Literal["initial", "straight", "l_cut", "j_cut"]

VALID_SCALES: Final[frozenset[str]] = frozenset({"wide", "medium", "closeup", "split_50_50"})
VALID_EYELINES: Final[frozenset[str]] = frozenset({"left", "center", "right"})

_PUNCHLINE_BEAT_ROLES: Final[frozenset[str]] = frozenset(
    {"punchline", "payoff", "climax", "laugh", "reaction", "emphasis", "reveal"}
)
_ANTICIPATORY_BEAT_ROLES: Final[frozenset[str]] = frozenset(
    {"hook", "escalation", "turn_shift", "interruption", "question", "answer", "reaction"}
)
_ESTABLISHING_BEAT_ROLES: Final[frozenset[str]] = frozenset({"setup", "intro", "establishing"})

# Scoring weights calibrated with two hard mathematical invariants:
# 1. Triangle inequality: EVERY direct cut penalty (including eyeline violation -3.70 and
#    same-track jump cut -3.85) is strictly better than 2 coherent cuts (-4.00), making
#    2-cut eyeline-bridge flash hacks mathematically unprofitable at any duration.
# 2. Strictly negative net transition cost: EVERY L-cut / J-cut bonus is capped strictly below
#    abs(best single-cut cost) (1.90 < 2.00), so every transition has score <= -0.10 < 0 and
#    self-J-cut ping-pong (cutting away and back) can NEVER beat holding the active camera.
_SPEAKER_VISIBILITY_RATE: Final[float] = 1.60
_OFF_SPEAKER_PENALTY_RATE: Final[float] = -0.90
_REACTION_CLOSE_RATE: Final[float] = 5.20
_REACTION_WIDE_RATE: Final[float] = 2.80
_CUT_BASE_PENALTY: Final[float] = -2.40
_EYELINE_COHERENT_BONUS: Final[float] = 0.40
_EYELINE_CENTER_BONUS: Final[float] = 0.10
_EYELINE_VIOLATION_PENALTY: Final[float] = -1.30
_SAME_TRACK_SAME_SCALE_JUMP_PENALTY: Final[float] = -1.45
_SAME_TRACK_SCALE_STEP_PENALTY: Final[float] = -0.35
_MAX_ANTICIPATORY_BONUS: Final[float] = 1.90
# Minimum held-shot duration on BOTH sides of an L-cut or J-cut transition so brief/flash
# shots (< 1.0 s) or forced short segments can never earn anticipatory bonuses (eliminating
# 2-leg L/J-cut bridge-flash exploits while keeping all normal >= 1.5 s L/J-cuts intact).
_MIN_ANTICIPATORY_SHOT_HOLD_MS: Final[int] = 1_000
_DURATION_RHYTHM_WEIGHT: Final[float] = 0.04
# Micro-edit seam-bridge & jump-cut masking weights (active ONLY when same_angle_seams_ms != ()).
# Net seam-bridge transition cost stays strictly negative (-2.40 + 0.40 + 1.60 = -0.40 < 0).
_UNMASKED_JUMP_CUT_PENALTY: Final[float] = -7.00
_SEAM_BRIDGE_BONUS: Final[float] = 1.60
_SEAM_PROXIMITY_GUARD_MS: Final[int] = 450


class EditorialCameraError(ValueError):
    """Strict fail-stop error for invalid camera inputs, fabricated reactions, or infeasible DP."""


@dataclass(frozen=True, slots=True)
class CameraSourceOption:
    """One verified camera feed interval available to the virtual camera planner."""

    camera_id: str
    track_id: str
    scale: CameraScale
    start_ms: int
    end_ms: int
    speaker_visible_score: float
    face_identity_confidence: float
    eyeline_dir: EyelineDir
    is_reverse_angle: bool
    has_simultaneous_pixels: bool = True
    visible_track_ids: tuple[str, ...] = ()
    speaker_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.camera_id, str) or not self.camera_id.strip():
            raise EditorialCameraError("camera_id must be a non-empty string")
        if not isinstance(self.track_id, str) or not self.track_id.strip():
            raise EditorialCameraError("track_id must be a non-empty string")
        if self.scale not in VALID_SCALES:
            raise EditorialCameraError(f"invalid camera scale: {self.scale!r}")
        if type(self.start_ms) is not int or type(self.end_ms) is not int:
            raise EditorialCameraError("start_ms and end_ms must be exact integers")
        if self.start_ms < 0 or self.end_ms <= self.start_ms:
            raise EditorialCameraError(f"invalid camera interval [{self.start_ms}, {self.end_ms}]")
        for name, value in (
            ("speaker_visible_score", self.speaker_visible_score),
            ("face_identity_confidence", self.face_identity_confidence),
        ):
            if type(value) not in (int, float) or not math.isfinite(value):
                raise EditorialCameraError(f"{name} must be a finite float")
            if not 0.0 <= float(value) <= 1.0:
                raise EditorialCameraError(f"{name} must be in [0.0, 1.0], got {value}")
        if self.eyeline_dir not in VALID_EYELINES:
            raise EditorialCameraError(f"invalid eyeline_dir: {self.eyeline_dir!r}")
        if not isinstance(self.is_reverse_angle, bool):
            raise EditorialCameraError("is_reverse_angle must be a bool")
        if not isinstance(self.has_simultaneous_pixels, bool):
            raise EditorialCameraError("has_simultaneous_pixels must be a bool")
        if not isinstance(self.visible_track_ids, tuple):
            raise EditorialCameraError("visible_track_ids must be a tuple of track IDs")
        for tid in self.visible_track_ids:
            if not isinstance(tid, str) or not tid.strip():
                raise EditorialCameraError(f"invalid visible_track_id: {tid!r}")
        if self.speaker_id is not None and not isinstance(self.speaker_id, str):
            raise EditorialCameraError(
                f"speaker_id must be a string or None, got {type(self.speaker_id).__name__}"
            )

    @property
    def effective_visible_tracks(self) -> frozenset[str]:
        if self.visible_track_ids:
            return frozenset((self.track_id, *self.visible_track_ids))
        return frozenset((self.track_id,))

    def shows_track(self, target_track_id: str) -> bool:
        return target_track_id in self.effective_visible_tracks


@dataclass(frozen=True, slots=True)
class SpeakerTurnSpan:
    """Verified active speaker turn on the timeline."""

    start_ms: int
    end_ms: int
    speaker_track_id: str

    def __post_init__(self) -> None:
        if type(self.start_ms) is not int or type(self.end_ms) is not int:
            raise EditorialCameraError("speaker turn timestamps must be exact integers")
        if self.start_ms < 0 or self.end_ms <= self.start_ms:
            raise EditorialCameraError(
                f"invalid speaker turn interval [{self.start_ms}, {self.end_ms}]"
            )
        if not isinstance(self.speaker_track_id, str) or not self.speaker_track_id.strip():
            raise EditorialCameraError("speaker_track_id must be a non-empty string")


@dataclass(frozen=True, slots=True)
class ContemporaneousReaction:
    """Listener reaction observation with explicit source-timestamp provenance."""

    start_ms: int
    end_ms: int
    source_start_ms: int
    source_end_ms: int
    listener_track_id: str
    energy: float
    kind: str

    def __post_init__(self) -> None:
        for name, val in (
            ("start_ms", self.start_ms),
            ("end_ms", self.end_ms),
            ("source_start_ms", self.source_start_ms),
            ("source_end_ms", self.source_end_ms),
        ):
            if type(val) is not int or val < 0:
                raise EditorialCameraError(f"{name} must be a non-negative integer, got {val!r}")
        if self.end_ms <= self.start_ms:
            raise EditorialCameraError(
                f"reaction end_ms ({self.end_ms}) must be > start_ms ({self.start_ms})"
            )
        if self.source_end_ms <= self.source_start_ms:
            raise EditorialCameraError(
                f"reaction source_end_ms ({self.source_end_ms}) must be > "
                f"source_start_ms ({self.source_start_ms})"
            )
        if not isinstance(self.listener_track_id, str) or not self.listener_track_id.strip():
            raise EditorialCameraError("listener_track_id must be a non-empty string")
        if type(self.energy) not in (int, float) or not math.isfinite(self.energy):
            raise EditorialCameraError("energy must be a finite float")
        if not 0.0 <= float(self.energy) <= 1.0:
            raise EditorialCameraError(f"energy must be in [0.0, 1.0], got {self.energy}")
        if not isinstance(self.kind, str) or not self.kind.strip():
            raise EditorialCameraError("kind must be a non-empty string")


@dataclass(frozen=True, slots=True)
class EditorialBeatMarker:
    """Editorial beat timestamp guiding framing emphasis and L/J-cut phrasing."""

    at_ms: int
    role: str

    def __post_init__(self) -> None:
        if type(self.at_ms) is not int or self.at_ms < 0:
            raise EditorialCameraError(f"at_ms must be a non-negative integer, got {self.at_ms!r}")
        if not isinstance(self.role, str) or not self.role.strip():
            raise EditorialCameraError("role must be a non-empty string")


@dataclass(frozen=True, slots=True)
class PrunedCameraOption:
    """Audit record for a camera source option removed before DP planning."""

    camera_id: str
    track_id: str
    start_ms: int
    end_ms: int
    reason: Literal["weak_face_identity", "missing_reverse_angle", "missing_simultaneous_pixels"]
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "camera_id": self.camera_id,
            "track_id": self.track_id,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "reason": self.reason,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class PlannedCameraShot:
    """One contiguous shot emitted by the Semi-Markov DP or speaker-locked baseline."""

    shot_index: int
    camera_id: str
    track_id: str
    scale: CameraScale
    start_ms: int
    end_ms: int
    eyeline_dir: EyelineDir
    is_reverse_angle: bool
    cut_type: CutType
    av_offset_ms: int
    handle_ms: int
    active_speaker_track_id: str | None
    reaction_captured: bool
    rationale: str

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms

    def to_dict(self) -> dict[str, Any]:
        return {
            "shot_index": self.shot_index,
            "camera_id": self.camera_id,
            "track_id": self.track_id,
            "scale": self.scale,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "duration_ms": self.duration_ms,
            "eyeline_dir": self.eyeline_dir,
            "is_reverse_angle": self.is_reverse_angle,
            "cut_type": self.cut_type,
            "av_offset_ms": self.av_offset_ms,
            "handle_ms": self.handle_ms,
            "active_speaker_track_id": self.active_speaker_track_id,
            "reaction_captured": self.reaction_captured,
            "rationale": self.rationale,
        }


@dataclass(frozen=True, slots=True)
class CameraAlternative:
    """Counterfactual feasible camera option over the same shot interval."""

    camera_id: str
    track_id: str
    scale: CameraScale
    shot_score: float
    transition_score: float
    total_delta: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "camera_id": self.camera_id,
            "track_id": self.track_id,
            "scale": self.scale,
            "shot_score": round(self.shot_score, 4),
            "transition_score": round(self.transition_score, 4),
            "total_delta": round(self.total_delta, 4),
        }


@dataclass(frozen=True, slots=True)
class CameraDecisionRecord:
    """Per-shot audit entry with chosen option, A/V cut offset, and feasible alternatives."""

    shot_index: int
    start_ms: int
    end_ms: int
    chosen_camera_id: str
    chosen_track_id: str
    chosen_scale: CameraScale
    cut_type: CutType
    av_offset_ms: int
    handle_ms: int
    shot_score: float
    transition_score: float
    feasible_alternatives: tuple[CameraAlternative, ...]
    rationale: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "shot_index": self.shot_index,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "chosen_camera_id": self.chosen_camera_id,
            "chosen_track_id": self.chosen_track_id,
            "chosen_scale": self.chosen_scale,
            "cut_type": self.cut_type,
            "av_offset_ms": self.av_offset_ms,
            "handle_ms": self.handle_ms,
            "shot_score": round(self.shot_score, 4),
            "transition_score": round(self.transition_score, 4),
            "feasible_alternatives": [alt.to_dict() for alt in self.feasible_alternatives],
            "rationale": self.rationale,
        }


@dataclass(frozen=True, slots=True)
class CameraPlanResult:
    """Complete output of the Semi-Markov DP planner alongside the speaker-locked baseline."""

    duration_ms: int
    shots: tuple[PlannedCameraShot, ...]
    baseline_speaker_locked_shots: tuple[PlannedCameraShot, ...]
    decision_log: tuple[CameraDecisionRecord, ...]
    pruned_options: tuple[PrunedCameraOption, ...]
    total_score: float
    baseline_score: float
    l_cut_count: int
    j_cut_count: int
    reaction_coverage_ms: int
    baseline_reaction_coverage_ms: int
    eyeline_violation_count: int
    allow_anticipatory_cuts: bool
    use_reaction_evidence: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "duration_ms": self.duration_ms,
            "shots": [s.to_dict() for s in self.shots],
            "baseline_speaker_locked_shots": [
                s.to_dict() for s in self.baseline_speaker_locked_shots
            ],
            "decision_log": [d.to_dict() for d in self.decision_log],
            "pruned_options": [p.to_dict() for p in self.pruned_options],
            "total_score": round(self.total_score, 4),
            "baseline_score": round(self.baseline_score, 4),
            "l_cut_count": self.l_cut_count,
            "j_cut_count": self.j_cut_count,
            "reaction_coverage_ms": self.reaction_coverage_ms,
            "baseline_reaction_coverage_ms": self.baseline_reaction_coverage_ms,
            "eyeline_violation_count": self.eyeline_violation_count,
            "allow_anticipatory_cuts": self.allow_anticipatory_cuts,
            "use_reaction_evidence": self.use_reaction_evidence,
        }


def _intervals_cover(spans: Sequence[tuple[int, int]], start_ms: int, end_ms: int) -> bool:
    """Return True iff the union of `spans` completely covers `[start_ms, end_ms)`."""
    if start_ms >= end_ms:
        return True
    ordered = sorted((s, e) for s, e in spans if e > start_ms and s < end_ms)
    cursor = start_ms
    for s, e in ordered:
        if s > cursor:
            return False
        if e > cursor:
            cursor = e
        if cursor >= end_ms:
            return True
    return cursor >= end_ms


def verify_contemporaneous_reactions(
    reactions: Sequence[ContemporaneousReaction],
    camera_options: Sequence[CameraSourceOption],
    *,
    duration_ms: int | None = None,
    single_camera_mode: bool = False,
) -> None:
    """Strictly refuse any non-contemporaneous or source-pixel-less listener reaction.

    Hard invariants:
    1. `reaction.source_start_ms == reaction.start_ms` and `reaction.source_end_ms ==
       reaction.end_ms` (zero shifted/fabricated reaction inserts).
    2. Simultaneous source pixels must exist covering `[reaction.start_ms, reaction.end_ms]` for
       `reaction.listener_track_id` (in single-camera mode, a single closeup/medium of another
       speaker lacks simultaneous listener pixels and is refused).
    """
    distinct_cams = {opt.camera_id for opt in camera_options}
    inferred_single_camera = single_camera_mode or len(distinct_cams) == 1

    for idx, rx in enumerate(reactions):
        if not isinstance(rx, ContemporaneousReaction):
            raise EditorialCameraError(
                f"expected ContemporaneousReaction at index {idx}, got {type(rx).__name__}"
            )
        if rx.source_start_ms != rx.start_ms or rx.source_end_ms != rx.end_ms:
            raise EditorialCameraError(
                f"non-contemporaneous reaction refused for listener {rx.listener_track_id!r}: "
                f"timeline [{rx.start_ms}, {rx.end_ms}] != source "
                f"[{rx.source_start_ms}, {rx.source_end_ms}]"
            )
        if duration_ms is not None and rx.end_ms > duration_ms:
            raise EditorialCameraError(
                f"reaction [{rx.start_ms}, {rx.end_ms}] exceeds duration_ms ({duration_ms})"
            )

        supporting_spans: list[tuple[int, int]] = []
        for opt in camera_options:
            if not opt.has_simultaneous_pixels:
                continue
            if opt.shows_track(rx.listener_track_id):
                supporting_spans.append((opt.start_ms, opt.end_ms))

        if not _intervals_cover(supporting_spans, rx.start_ms, rx.end_ms):
            mode_note = " (single-camera mode)" if inferred_single_camera else ""
            raise EditorialCameraError(
                f"reaction for listener {rx.listener_track_id!r} during "
                f"[{rx.start_ms}, {rx.end_ms}] lacks simultaneous source pixels{mode_note}"
            )


def _overlap_ms(a0: int, a1: int, b0: int, b1: int) -> int:
    lo = max(a0, b0)
    hi = min(a1, b1)
    return hi - lo if hi > lo else 0


@dataclass(frozen=True, slots=True)
class _CameraChannel:
    """Validated per-camera lookup over the discretized timeline grid."""

    camera_id: str
    options: tuple[CameraSourceOption, ...]
    # Elementary interval index -> active CameraSourceOption or None.
    cell_option: tuple[CameraSourceOption | None, ...]
    # Prefix sum of cells lacking valid coverage or changing framing signature across boundary.
    invalid_prefix: tuple[int, ...]
    signature_break_prefix: tuple[int, ...]
    emission_prefix: tuple[float, ...]
    reaction_ms_prefix: tuple[int, ...]
    seam_crossing_prefix: tuple[int, ...] = ()


def _eyeline_score(
    prev_opt: CameraSourceOption, next_opt: CameraSourceOption
) -> tuple[float, bool]:
    """Return `(transition_delta, is_eyeline_violation)` for cutting `prev_opt -> next_opt`."""
    pair = (prev_opt.eyeline_dir, next_opt.eyeline_dir)
    prev_spk = (prev_opt.speaker_id or "").strip()
    next_spk = (next_opt.speaker_id or "").strip()
    if prev_spk and next_spk and prev_spk == next_spk:
        # Same-speaker scale/angle cut: preserving eyeline_dir honors 180-degree screen direction;
        # flipping left <-> right on the same speaker crosses the 180-degree axis.
        if pair in {("left", "right"), ("right", "left")}:
            return (_EYELINE_VIOLATION_PENALTY, True)
        if prev_opt.scale == next_opt.scale:
            return (_SAME_TRACK_SAME_SCALE_JUMP_PENALTY, False)
        return (_SAME_TRACK_SCALE_STEP_PENALTY, False)

    if prev_opt.track_id == next_opt.track_id:
        if prev_opt.scale == next_opt.scale:
            return (_SAME_TRACK_SAME_SCALE_JUMP_PENALTY, False)
        return (_SAME_TRACK_SCALE_STEP_PENALTY, False)

    if pair in {("left", "right"), ("right", "left")}:
        return (_EYELINE_COHERENT_BONUS, False)
    if "center" in pair:
        return (_EYELINE_CENTER_BONUS, False)
    # Same-side opposing-subject cut (`left->left` or `right->right`) violates 180-degree rule.
    return (_EYELINE_VIOLATION_PENALTY, True)


def _evaluate_transition(
    prev_opt: CameraSourceOption,
    next_opt: CameraSourceOption,
    cut_ms: int,
    prev_start_ms: int,
    next_end_ms: int,
    prev_channel: _CameraChannel,
    next_channel: _CameraChannel,
    turns: tuple[SpeakerTurnSpan, ...],
    reactions: tuple[ContemporaneousReaction, ...],
    beats: tuple[EditorialBeatMarker, ...],
    *,
    allow_anticipatory_cuts: bool,
    use_reaction_evidence: bool,
    l_cut_lead_ms: int,
    j_cut_lead_ms: int,
    same_angle_seams_ms: frozenset[int] = frozenset(),
) -> tuple[float, CutType, int, int, bool, str]:
    """Score and classify the transition from `prev_opt` to `next_opt` at `cut_ms`.

    Returns `(score, cut_type, av_offset_ms, handle_ms, is_eyeline_violation, reason)`.
    """
    eye_delta, eye_violation = _eyeline_score(prev_opt, next_opt)
    base_score = _CUT_BASE_PENALTY + eye_delta

    held_both_sides = (cut_ms - prev_start_ms) >= _MIN_ANTICIPATORY_SHOT_HOLD_MS and (
        next_end_ms - cut_ms
    ) >= _MIN_ANTICIPATORY_SHOT_HOLD_MS

    best_bonus = 0.0
    best_type: CutType = "straight"
    best_offset = 0
    best_handle = 0
    best_reason = "straight cut"

    # Reverse-angle seam-bridge cut landing EXACTLY on a same-angle jump-cut masks the splice
    # without violating lip-sync or triangle inequality (net transition <= -0.40 < 0).
    if (
        same_angle_seams_ms
        and held_both_sides
        and cut_ms in same_angle_seams_ms
        and not eye_violation
        and prev_opt.track_id != next_opt.track_id
        and (prev_opt.eyeline_dir, next_opt.eyeline_dir) in {("left", "right"), ("right", "left")}
    ):
        best_bonus = _SEAM_BRIDGE_BONUS
        best_reason = (
            f"reverse-angle seam bridge at {cut_ms}ms "
            f"({prev_opt.camera_id} -> {next_opt.camera_id})"
        )

    if not allow_anticipatory_cuts or not held_both_sides:
        return (
            base_score + best_bonus,
            best_type,
            best_offset,
            best_handle,
            eye_violation,
            best_reason,
        )

    # Never place an L/J-cut 1..450 ms from a same-angle splice (prevents <= 350 ms double-cuts).
    near_seam_flash = bool(same_angle_seams_ms) and any(
        0 < abs(cut_ms - seam) <= _SEAM_PROXIMITY_GUARD_MS for seam in same_angle_seams_ms
    )
    if near_seam_flash:
        return (
            base_score + best_bonus,
            best_type,
            best_offset,
            best_handle,
            eye_violation,
            best_reason,
        )

    prev_spans = tuple((o.start_ms, o.end_ms) for o in prev_channel.options)
    next_spans = tuple((o.start_ms, o.end_ms) for o in next_channel.options)

    min_l_handle = min(200, l_cut_lead_ms) if l_cut_lead_ms > 0 else 0
    min_j_handle = min(200, j_cut_lead_ms) if j_cut_lead_ms > 0 else 0

    # 1. Check verified L-cut: hold previous picture past a genuine speaker-change turn start
    #    or past a contemporaneous listener reaction end.
    if l_cut_lead_ms > 0:
        for turn_idx, turn in enumerate(turns):
            if turn.start_ms <= 0:
                continue
            if turn_idx > 0 and turns[turn_idx - 1].speaker_track_id == turn.speaker_track_id:
                continue
            handle = cut_ms - turn.start_ms
            if not (min_l_handle <= handle <= l_cut_lead_ms):
                continue
            if prev_start_ms > turn.start_ms:
                continue
            if not next_opt.shows_track(turn.speaker_track_id):
                continue
            if prev_opt.track_id == turn.speaker_track_id:
                continue
            # Verify `prev_channel` actually has continuous non-pruned source handle.
            if not _intervals_cover(prev_spans, turn.start_ms, cut_ms):
                continue

            has_outgoing_beat = any(
                b.role.lower() in _PUNCHLINE_BEAT_ROLES
                and turn.start_ms - 1_500 <= b.at_ms <= cut_ms
                for b in beats
            )
            has_outgoing_reaction = use_reaction_evidence and any(
                prev_opt.shows_track(rx.listener_track_id)
                and _overlap_ms(rx.start_ms, rx.end_ms, turn.start_ms - 500, cut_ms) > 0
                for rx in reactions
            )
            next_lacks_preroll = j_cut_lead_ms <= 0 or not _intervals_cover(
                next_spans, max(0, turn.start_ms - min_j_handle), turn.start_ms
            )
            if has_outgoing_beat or has_outgoing_reaction or next_lacks_preroll:
                handle_s = handle / 1000.0
                bonus = min(_MAX_ANTICIPATORY_BONUS, 0.40 + 2.65 * handle_s)
                if bonus > best_bonus:
                    best_bonus = bonus
                    best_type = "l_cut"
                    best_offset = handle
                    best_handle = handle
                    best_reason = (
                        f"L-cut holding {prev_opt.camera_id} +{handle}ms across "
                        f"{turn.speaker_track_id} speech start ({turn.start_ms}ms)"
                    )

        if use_reaction_evidence:
            for rx in reactions:
                handle = cut_ms - rx.end_ms
                if not (min_l_handle <= handle <= l_cut_lead_ms):
                    continue
                if prev_start_ms > rx.start_ms:
                    continue
                if not prev_opt.shows_track(rx.listener_track_id):
                    continue
                if next_opt.shows_track(rx.listener_track_id):
                    continue
                if not _intervals_cover(prev_spans, rx.end_ms, cut_ms):
                    continue
                handle_s = handle / 1000.0
                bonus = min(
                    _MAX_ANTICIPATORY_BONUS,
                    0.40 + 2.65 * handle_s * max(0.5, float(rx.energy)),
                )
                if bonus > best_bonus:
                    best_bonus = bonus
                    best_type = "l_cut"
                    best_offset = handle
                    best_handle = handle
                    best_reason = (
                        f"L-cut holding {rx.kind} reaction on {prev_opt.camera_id} "
                        f"+{handle}ms past {rx.end_ms}ms"
                    )

    # 2. Check verified J-cut: pre-cut video before a genuine speaker change or reaction.
    if j_cut_lead_ms > 0:
        for turn_idx, turn in enumerate(turns):
            if turn.start_ms <= 0:
                continue
            if turn_idx > 0 and turns[turn_idx - 1].speaker_track_id == turn.speaker_track_id:
                continue
            handle = turn.start_ms - cut_ms
            if not (min_j_handle <= handle <= j_cut_lead_ms):
                continue
            if next_end_ms < turn.start_ms:
                continue
            if not next_opt.shows_track(turn.speaker_track_id):
                continue
            if prev_opt.track_id == turn.speaker_track_id:
                continue
            # Do not cut away early right on top of an outgoing punchline beat.
            outgoing_punchline = any(
                b.role.lower() in _PUNCHLINE_BEAT_ROLES and cut_ms < b.at_ms <= turn.start_ms
                for b in beats
            )
            if outgoing_punchline:
                continue
            # Verify `next_channel` actually has continuous non-pruned pre-roll handle.
            if not _intervals_cover(next_spans, cut_ms, turn.start_ms):
                continue

            handle_s = handle / 1000.0
            has_incoming_beat = any(
                b.role.lower() in _ANTICIPATORY_BEAT_ROLES
                and turn.start_ms - 300 <= b.at_ms <= turn.start_ms + 800
                for b in beats
            )
            bonus = min(
                _MAX_ANTICIPATORY_BONUS,
                (0.45 if has_incoming_beat else 0.35) + 2.65 * handle_s,
            )
            if bonus > best_bonus:
                best_bonus = bonus
                best_type = "j_cut"
                best_offset = -handle
                best_handle = handle
                best_reason = (
                    f"J-cut leading {next_opt.camera_id} -{handle}ms before "
                    f"{turn.speaker_track_id} speech start ({turn.start_ms}ms)"
                )

        if use_reaction_evidence:
            for rx in reactions:
                handle = rx.start_ms - cut_ms
                if not (min_j_handle <= handle <= j_cut_lead_ms):
                    continue
                if next_end_ms <= rx.start_ms:
                    continue
                if not next_opt.shows_track(rx.listener_track_id):
                    continue
                if prev_opt.shows_track(rx.listener_track_id):
                    continue
                # Do not cut away from a punchline before the punchline lands.
                outgoing_punchline = any(
                    b.role.lower() in _PUNCHLINE_BEAT_ROLES and cut_ms < b.at_ms <= rx.start_ms
                    for b in beats
                )
                if outgoing_punchline:
                    continue
                if not _intervals_cover(next_spans, cut_ms, rx.start_ms):
                    continue
                handle_s = handle / 1000.0
                bonus = min(
                    _MAX_ANTICIPATORY_BONUS,
                    0.40 + 2.65 * handle_s * max(0.5, float(rx.energy)),
                )
                if bonus > best_bonus:
                    best_bonus = bonus
                    best_type = "j_cut"
                    best_offset = -handle
                    best_handle = handle
                    best_reason = (
                        f"J-cut anticipating {rx.kind} reaction on {next_opt.camera_id} "
                        f"-{handle}ms before {rx.start_ms}ms"
                    )

    return (
        base_score + best_bonus,
        best_type,
        best_offset,
        best_handle,
        eye_violation,
        best_reason,
    )


def _duration_prior(duration_ms: int, min_hold_ms: int, max_hold_ms: int) -> float:
    """Semi-Markov explicit duration prior favoring natural editorial rhythm."""
    ideal_ms = min(max_hold_ms, max(min_hold_ms, 3_200))
    diff_s = (duration_ms - ideal_ms) / 1000.0
    return -_DURATION_RHYTHM_WEIGHT * (diff_s * diff_s)


def _active_speaker_for_span(
    start_ms: int, end_ms: int, turns: tuple[SpeakerTurnSpan, ...]
) -> str | None:
    best_track: str | None = None
    best_overlap = 0
    for turn in turns:
        ov = _overlap_ms(start_ms, end_ms, turn.start_ms, turn.end_ms)
        if ov > best_overlap:
            best_overlap = ov
            best_track = turn.speaker_track_id
    return best_track


def _build_channels(
    grid_ms: tuple[int, ...],
    valid_options: Sequence[CameraSourceOption],
    turns: tuple[SpeakerTurnSpan, ...],
    reactions: tuple[ContemporaneousReaction, ...],
    beats: tuple[EditorialBeatMarker, ...],
    *,
    use_reaction_evidence: bool,
    same_angle_seams_ms: frozenset[int] = frozenset(),
) -> tuple[_CameraChannel, ...]:
    """Precompute O(1) prefix-sum emission tables per valid camera over `grid_ms`."""
    by_cam: dict[str, list[CameraSourceOption]] = {}
    for opt in valid_options:
        by_cam.setdefault(opt.camera_id, []).append(opt)

    channels: list[_CameraChannel] = []
    n_cells = len(grid_ms) - 1

    for cam_id in sorted(by_cam):
        opts = tuple(sorted(by_cam[cam_id], key=lambda o: (o.start_ms, o.end_ms)))
        # Reject ambiguous overlapping definitions for the same camera_id.
        for prev_o, curr_o in pairwise(opts):
            if curr_o.start_ms < prev_o.end_ms:
                raise EditorialCameraError(
                    f"overlapping CameraSourceOption intervals for camera_id {cam_id!r}: "
                    f"[{prev_o.start_ms}, {prev_o.end_ms}] vs [{curr_o.start_ms}, {curr_o.end_ms}]"
                )

        cell_opt: list[CameraSourceOption | None] = []
        invalid_prefix: list[int] = [0]
        sig_break_prefix: list[int] = [0]
        emission_prefix: list[float] = [0.0]
        reaction_ms_prefix: list[int] = [0]
        seam_crossing_prefix: list[int] = [0]

        prev_sig: tuple[str, CameraScale, EyelineDir, bool, str] | None = None
        prev_active: CameraSourceOption | None = None

        for cell_idx in range(n_cells):
            c0 = grid_ms[cell_idx]
            c1 = grid_ms[cell_idx + 1]
            active: CameraSourceOption | None = None
            for opt in opts:
                if opt.start_ms <= c0 and opt.end_ms >= c1:
                    active = opt
                    break

            cell_opt.append(active)
            invalid_prefix.append(invalid_prefix[-1] + (0 if active is not None else 1))

            sig: tuple[str, CameraScale, EyelineDir, bool, str] | None = (
                (
                    active.track_id,
                    active.scale,
                    active.eyeline_dir,
                    active.is_reverse_angle,
                    (active.speaker_id or "").strip(),
                )
                if active is not None
                else None
            )
            is_break = 1 if (cell_idx > 0 and sig != prev_sig) else 0
            sig_break_prefix.append(sig_break_prefix[-1] + is_break)
            prev_sig = sig

            is_seam_cross = (
                1
                if (
                    cell_idx > 0
                    and c0 in same_angle_seams_ms
                    and active is not None
                    and prev_active is not None
                    and not is_break
                )
                else 0
            )
            seam_crossing_prefix.append(seam_crossing_prefix[-1] + is_seam_cross)
            prev_active = active

            if active is None:
                emission_prefix.append(emission_prefix[-1])
                reaction_ms_prefix.append(reaction_ms_prefix[-1])
                continue

            cell_dur_ms = c1 - c0
            cell_score = 0.0
            rx_ms = 0

            # 1. Measure ground-truth contemporaneous reaction overlap unconditionally so
            #    reported reaction_coverage_ms / reaction_captured stay honest under ablation.
            #    Only DP rewards and off-speaker penalty suppression are gated by
            #    use_reaction_evidence.
            for rx in reactions:
                ov = _overlap_ms(c0, c1, rx.start_ms, rx.end_ms)
                if ov <= 0:
                    continue
                if active.shows_track(rx.listener_track_id):
                    rx_ms = max(rx_ms, ov)
                    if use_reaction_evidence:
                        # Single-track vertical crops isolate the reacting face tightly; reserve
                        # wide-shot dilution for true multi-person frames (>= 2 visible tracks).
                        rate = (
                            _REACTION_CLOSE_RATE
                            if (
                                active.scale in {"closeup", "medium"}
                                or len(active.visible_track_ids) <= 1
                            )
                            else _REACTION_WIDE_RATE
                        )
                        cell_score += (
                            rate
                            * float(rx.energy)
                            * float(active.face_identity_confidence)
                            * (ov / 1000.0)
                        )

            # 2. Active speaker visibility reward / off-speaker penalty.
            speaker_overlap_total = 0
            for turn in turns:
                ov = _overlap_ms(c0, c1, turn.start_ms, turn.end_ms)
                if ov <= 0:
                    continue
                speaker_overlap_total += ov
                ov_s = ov / 1000.0
                if active.shows_track(turn.speaker_track_id):
                    scale_mult = (
                        1.05
                        if active.scale == "closeup"
                        else (1.00 if active.scale == "medium" else 0.90)
                    )
                    cell_score += (
                        _SPEAKER_VISIBILITY_RATE
                        * float(active.speaker_visible_score)
                        * float(active.face_identity_confidence)
                        * scale_mult
                        * ov_s
                    )
                elif not use_reaction_evidence or rx_ms < ov:
                    # Suppress off-speaker penalty only when reaction evidence is enabled.
                    unmotivated_ms = ov if not use_reaction_evidence else (ov - rx_ms)
                    cell_score += _OFF_SPEAKER_PENALTY_RATE * (unmotivated_ms / 1000.0)

            # Small confidence tie-breaker during silence gaps.
            if speaker_overlap_total < cell_dur_ms:
                gap_s = (cell_dur_ms - speaker_overlap_total) / 1000.0
                cell_score += 0.25 * float(active.face_identity_confidence) * gap_s

            # 3. Beat framing bonus.
            for beat in beats:
                if c0 <= beat.at_ms < c1:
                    role = beat.role.lower()
                    if role in _PUNCHLINE_BEAT_ROLES:
                        if active.scale == "closeup":
                            cell_score += 0.30
                        elif active.scale == "medium":
                            cell_score += 0.15
                    elif role in _ESTABLISHING_BEAT_ROLES and active.scale in {
                        "wide",
                        "medium",
                        "split_50_50",
                    }:
                        cell_score += 0.15

            emission_prefix.append(emission_prefix[-1] + cell_score)
            reaction_ms_prefix.append(reaction_ms_prefix[-1] + rx_ms)

        channels.append(
            _CameraChannel(
                camera_id=cam_id,
                options=opts,
                cell_option=tuple(cell_opt),
                invalid_prefix=tuple(invalid_prefix),
                signature_break_prefix=tuple(sig_break_prefix),
                emission_prefix=tuple(emission_prefix),
                reaction_ms_prefix=tuple(reaction_ms_prefix),
                seam_crossing_prefix=tuple(seam_crossing_prefix),
            )
        )

    return tuple(channels)


def _channel_covers_range(ch: _CameraChannel, i: int, j: int) -> bool:
    if j <= i:
        return False
    if ch.invalid_prefix[j] - ch.invalid_prefix[i] != 0:
        return False
    # Require consistent framing signature inside a single continuous shot.
    return (ch.signature_break_prefix[j] - ch.signature_break_prefix[i + 1]) == 0


def _build_speaker_locked_baseline(
    duration_ms: int,
    channels: tuple[_CameraChannel, ...],
    grid_ms: tuple[int, ...],
    turns: tuple[SpeakerTurnSpan, ...],
    reactions: tuple[ContemporaneousReaction, ...],
    beats: tuple[EditorialBeatMarker, ...],
    *,
    min_hold_ms: int,
    max_hold_ms: int,
    use_reaction_evidence: bool,
    same_angle_seams_ms: frozenset[int] = frozenset(),
) -> tuple[tuple[PlannedCameraShot, ...], float, int]:
    """Compute naive speaker-locked straight-cut baseline from the exact same validated inputs."""
    n_cells = len(grid_ms) - 1
    chosen_cam_idx: list[int] = []

    for cell_idx in range(n_cells):
        c0 = grid_ms[cell_idx]
        c1 = grid_ms[cell_idx + 1]
        active_speaker = _active_speaker_for_span(c0, c1, turns)

        best_idx = -1
        best_key: tuple[int, float, str] = (-1, -1.0, "")
        for ch_idx, ch in enumerate(channels):
            opt = ch.cell_option[cell_idx]
            if opt is None:
                continue
            shows_spk = 1 if (active_speaker is not None and opt.shows_track(active_speaker)) else 0
            # Prefer dedicated closeup/medium on the active speaker over wide.
            primary_match = (
                1 if (active_speaker is not None and opt.track_id == active_speaker) else 0
            )
            quality = float(opt.speaker_visible_score) * float(opt.face_identity_confidence)
            key = (shows_spk * 2 + primary_match, quality, ch.camera_id)
            if best_idx < 0 or (key[0], key[1]) > (best_key[0], best_key[1]):
                best_idx = ch_idx
                best_key = key

        if best_idx < 0:
            raise EditorialCameraError(
                f"no valid camera covers interval [{c0}, {c1}] for speaker-locked baseline"
            )
        chosen_cam_idx.append(best_idx)

    # Coalesce contiguous cells on the same camera AND consistent framing signature into shots.
    raw_runs: list[tuple[int, int, int]] = []  # (start_idx, end_idx, ch_idx)
    run_start = 0
    for idx in range(1, n_cells):
        cur_ch_idx = chosen_cam_idx[idx]
        cur_ch = channels[cur_ch_idx]
        sig_broken = cur_ch.signature_break_prefix[idx + 1] != cur_ch.signature_break_prefix[idx]
        if cur_ch_idx != chosen_cam_idx[run_start] or sig_broken:
            raw_runs.append((run_start, idx, chosen_cam_idx[run_start]))
            run_start = idx
    raw_runs.append((run_start, n_cells, chosen_cam_idx[run_start]))

    shots: list[PlannedCameraShot] = []
    total_score = 0.0
    total_rx_ms = 0

    for shot_idx, (si, ei, ch_idx) in enumerate(raw_runs):
        ch = channels[ch_idx]
        opt = ch.cell_option[si]
        assert opt is not None
        t0 = grid_ms[si]
        t1 = grid_ms[ei]

        shot_emission = ch.emission_prefix[ei] - ch.emission_prefix[si]
        shot_prior = _duration_prior(t1 - t0, min_hold_ms, max_hold_ms)
        shot_seam_pen = (
            (ch.seam_crossing_prefix[ei] - ch.seam_crossing_prefix[si + 1])
            * _UNMASKED_JUMP_CUT_PENALTY
            if ch.seam_crossing_prefix
            else 0.0
        )
        total_score += shot_emission + shot_prior + shot_seam_pen

        if shot_idx > 0:
            prev_si, _, prev_ch_idx = raw_runs[shot_idx - 1]
            prev_ch = channels[prev_ch_idx]
            prev_opt = prev_ch.cell_option[prev_si]
            assert prev_opt is not None
            tr_score, _, _, _, _, _ = _evaluate_transition(
                prev_opt,
                opt,
                t0,
                grid_ms[prev_si],
                t1,
                prev_ch,
                ch,
                turns,
                reactions,
                beats,
                allow_anticipatory_cuts=False,
                use_reaction_evidence=use_reaction_evidence,
                l_cut_lead_ms=0,
                j_cut_lead_ms=0,
                same_angle_seams_ms=same_angle_seams_ms,
            )
            total_score += tr_score

        rx_ms = ch.reaction_ms_prefix[ei] - ch.reaction_ms_prefix[si]
        total_rx_ms += rx_ms
        active_spk = _active_speaker_for_span(t0, t1, turns)
        shots.append(
            PlannedCameraShot(
                shot_index=shot_idx,
                camera_id=ch.camera_id,
                track_id=opt.track_id,
                scale=opt.scale,
                start_ms=t0,
                end_ms=t1,
                eyeline_dir=opt.eyeline_dir,
                is_reverse_angle=opt.is_reverse_angle,
                cut_type="initial" if shot_idx == 0 else "straight",
                av_offset_ms=0,
                handle_ms=0,
                active_speaker_track_id=active_spk,
                reaction_captured=rx_ms > 0,
                rationale=f"speaker-locked baseline on {ch.camera_id} ({active_spk or 'gap'})",
            )
        )

    assert shots[0].start_ms == 0 and shots[-1].end_ms == duration_ms
    return (tuple(shots), round(total_score, 6), total_rx_ms)


def plan_camera_semi_markov(
    duration_ms: int,
    camera_options: Sequence[CameraSourceOption],
    speaker_turns: Sequence[SpeakerTurnSpan],
    reactions: Sequence[ContemporaneousReaction] = (),
    beats: Sequence[EditorialBeatMarker] = (),
    *,
    min_hold_ms: int = 1_500,
    max_hold_ms: int = 6_000,
    min_face_identity: float = 0.55,
    allow_anticipatory_cuts: bool = True,
    use_reaction_evidence: bool = True,
    l_cut_lead_ms: int = 600,
    j_cut_lead_ms: int = 500,
    step_ms: int = 250,
    single_camera_mode: bool = False,
    same_angle_seams_ms: Sequence[int] = (),
) -> CameraPlanResult:
    """Solve globally optimal virtual camera shots via exact Semi-Markov Dynamic Programming.

    State space: `(time_idx, camera_id)` over discretized timeline + exact editorial anchors,
    optimizing whole-shot durations in `[min_hold_ms, max_hold_ms]` with speaker visibility,
    verified contemporaneous reaction rewards, eyeline continuity, and verified L/J-cuts.
    """
    if type(duration_ms) is not int or duration_ms <= 0:
        raise EditorialCameraError(f"duration_ms must be > 0, got {duration_ms!r}")
    if type(step_ms) is not int or step_ms <= 0:
        raise EditorialCameraError(f"step_ms must be > 0, got {step_ms!r}")
    if type(min_hold_ms) is not int or type(max_hold_ms) is not int:
        raise EditorialCameraError("min_hold_ms and max_hold_ms must be exact integers")
    if min_hold_ms <= 0 or max_hold_ms < min_hold_ms:
        raise EditorialCameraError(
            f"invalid hold bounds: min_hold_ms={min_hold_ms}, max_hold_ms={max_hold_ms}"
        )
    if type(min_face_identity) not in (int, float) or not math.isfinite(min_face_identity):
        raise EditorialCameraError("min_face_identity must be a finite float")
    if not 0.0 <= float(min_face_identity) <= 1.0:
        raise EditorialCameraError(
            f"min_face_identity must be in [0.0, 1.0], got {min_face_identity}"
        )
    if type(l_cut_lead_ms) is not int or l_cut_lead_ms < 0:
        raise EditorialCameraError(f"l_cut_lead_ms must be >= 0, got {l_cut_lead_ms!r}")
    if type(j_cut_lead_ms) is not int or j_cut_lead_ms < 0:
        raise EditorialCameraError(f"j_cut_lead_ms must be >= 0, got {j_cut_lead_ms!r}")
    if not camera_options:
        raise EditorialCameraError("camera_options must not be empty")
    validated_seams: set[int] = set()
    for raw_seam in same_angle_seams_ms:
        if type(raw_seam) is not int or raw_seam < 0:
            raise EditorialCameraError(
                f"same_angle_seams_ms entries must be non-negative integers, got {raw_seam!r}"
            )
        if 0 < raw_seam < duration_ms:
            validated_seams.add(raw_seam)
    seam_set = frozenset(validated_seams)

    for opt in camera_options:
        if not isinstance(opt, CameraSourceOption):
            raise EditorialCameraError(f"expected CameraSourceOption, got {type(opt).__name__}")
    ordered_turns = tuple(sorted(speaker_turns, key=lambda t: (t.start_ms, t.end_ms)))
    for turn in ordered_turns:
        if not isinstance(turn, SpeakerTurnSpan):
            raise EditorialCameraError(f"expected SpeakerTurnSpan, got {type(turn).__name__}")
    ordered_beats = tuple(sorted(beats, key=lambda b: (b.at_ms, b.role)))
    for beat in ordered_beats:
        if not isinstance(beat, EditorialBeatMarker):
            raise EditorialCameraError(f"expected EditorialBeatMarker, got {type(beat).__name__}")

    # Hard Non-Contemporaneous Refusal (runs BEFORE any ablation or DP, zero silent ignores!).
    verify_contemporaneous_reactions(
        reactions,
        camera_options,
        duration_ms=duration_ms,
        single_camera_mode=single_camera_mode,
    )
    ordered_reactions = tuple(sorted(reactions, key=lambda r: (r.start_ms, r.end_ms)))

    # Prune weak-identity and missing-reverse-angle / missing-simultaneous-pixel camera options.
    valid_options: list[CameraSourceOption] = []
    pruned_options: list[PrunedCameraOption] = []
    for opt in camera_options:
        if not opt.has_simultaneous_pixels:
            prune_reason: Literal[
                "weak_face_identity", "missing_reverse_angle", "missing_simultaneous_pixels"
            ] = "missing_reverse_angle" if opt.is_reverse_angle else "missing_simultaneous_pixels"
            pruned_options.append(
                PrunedCameraOption(
                    camera_id=opt.camera_id,
                    track_id=opt.track_id,
                    start_ms=opt.start_ms,
                    end_ms=opt.end_ms,
                    reason=prune_reason,
                    detail=f"camera {opt.camera_id} lacks simultaneous source pixels",
                )
            )
            continue
        if float(opt.face_identity_confidence) < float(min_face_identity):
            pruned_options.append(
                PrunedCameraOption(
                    camera_id=opt.camera_id,
                    track_id=opt.track_id,
                    start_ms=opt.start_ms,
                    end_ms=opt.end_ms,
                    reason="weak_face_identity",
                    detail=(
                        f"face_identity_confidence={opt.face_identity_confidence:.3f} < "
                        f"min_face_identity={min_face_identity:.3f}"
                    ),
                )
            )
            continue
        valid_options.append(opt)

    if not valid_options:
        raise EditorialCameraError(
            "all camera_options were pruned (weak identity or missing simultaneous pixels)"
        )

    effective_min_hold = min(min_hold_ms, duration_ms)

    # Construct exact discrete time grid: uniform step_ms + editorial anchor timestamps.
    grid_points: set[int] = set(range(0, duration_ms, step_ms))
    grid_points.add(0)
    grid_points.add(duration_ms)

    def _add_point(t: int) -> None:
        if 0 < t < duration_ms:
            grid_points.add(t)

    for opt in valid_options:
        _add_point(opt.start_ms)
        _add_point(opt.end_ms)
        # Ensure exact >= effective_min_hold split boundaries adjacent to source-cut edges
        # are reachable even when opt.start_ms / opt.end_ms are not aligned to step_ms.
        _add_point(opt.end_ms - effective_min_hold)
        _add_point(opt.start_ms + effective_min_hold)
    for turn in ordered_turns:
        _add_point(turn.start_ms)
        _add_point(turn.end_ms)
        if allow_anticipatory_cuts:
            if l_cut_lead_ms > 0:
                _add_point(turn.start_ms + l_cut_lead_ms)
            if j_cut_lead_ms > 0:
                _add_point(turn.start_ms - j_cut_lead_ms)
    for rx in ordered_reactions:
        _add_point(rx.start_ms)
        _add_point(rx.end_ms)
        if allow_anticipatory_cuts and use_reaction_evidence:
            if j_cut_lead_ms > 0:
                _add_point(rx.start_ms - j_cut_lead_ms)
            if l_cut_lead_ms > 0:
                _add_point(rx.end_ms + l_cut_lead_ms)
    for beat in ordered_beats:
        _add_point(beat.at_ms)
    for seam_ms in seam_set:
        _add_point(seam_ms)
        _add_point(seam_ms - effective_min_hold)
        _add_point(seam_ms + effective_min_hold)

    grid_ms = tuple(sorted(grid_points))
    m_pts = len(grid_ms)
    channels = _build_channels(
        grid_ms,
        valid_options,
        ordered_turns,
        ordered_reactions,
        ordered_beats,
        use_reaction_evidence=use_reaction_evidence,
        same_angle_seams_ms=seam_set,
    )
    n_cams = len(channels)

    # Fail-stop coverage check across the entire timeline.
    for cell_idx in range(m_pts - 1):
        if not any(ch.cell_option[cell_idx] is not None for ch in channels):
            raise EditorialCameraError(
                f"no valid non-pruned camera covers [{grid_ms[cell_idx]}, {grid_ms[cell_idx + 1]}]"
            )

    # If only one valid camera survived pruning, allow holding it continuously rather than
    # synthesizing a self-cut or failing when no alternative camera exists.
    effective_max_hold = (
        max(max_hold_ms, duration_ms) if n_cams == 1 else max(max_hold_ms, effective_min_hold)
    )

    # Precompute maximal contiguous consistent-framing runs, per-channel run-start/run-end
    # boundaries, and solo-camera stretches that exceed effective_max_hold.
    # Combined with the exact lexicographic DP objective
    # `(-short_count, -sum_deficit_sq, -over_max_non_solo_ms, score)`:
    # - Whenever ANY >= effective_min_hold tiling exists, `short_count == 0` strictly dominates
    #   every short edge (zero unforced flashes).
    # - Whenever a short shot is genuinely forced by source availability (ending either at its
    #   own run end or another camera's run start), all covering channels compete cleanly on
    #   `(-sum_deficit_sq, -over_max_non_solo_ms, total_score)` with zero mutual annihilation.
    # - Whenever a single camera is the ONLY valid camera over a contiguous stretch longer than
    #   `effective_max_hold`, holding across that solo gap is allowed while still minimizing
    #   any non-solo over-max extension (`over_max_non_solo_ms`) and still refusing infeasible
    #   multi-camera hold bounds where no solo stretch > effective_max_hold exists.
    n_cells = m_pts - 1
    cell_cam_count: list[int] = [
        sum(1 for ch in channels if ch.cell_option[k] is not None) for k in range(n_cells)
    ]

    run_bounds: list[list[tuple[int, int]]] = []
    run_start_points: list[list[bool]] = []
    run_end_points: list[list[bool]] = []
    long_solo_runs: list[list[tuple[int, int]]] = []
    non_solo_ms_prefix: list[tuple[int, ...]] = []
    allowed_short_starts: list[bool] = [False] * m_pts
    allowed_short_ends: list[bool] = [False] * m_pts
    allowed_short_starts[0] = True
    allowed_short_ends[m_pts - 1] = True
    for ch in channels:
        bounds: list[tuple[int, int]] = [(-1, -1)] * n_cells
        start_pts: list[bool] = [False] * m_pts
        end_pts: list[bool] = [False] * m_pts
        ch_long_solos: list[tuple[int, int]] = []
        ns_pref: list[int] = [0]
        for k in range(n_cells):
            cell_dur = grid_ms[k + 1] - grid_ms[k]
            is_non_solo = ch.cell_option[k] is not None and cell_cam_count[k] > 1
            ns_pref.append(ns_pref[-1] + (cell_dur if is_non_solo else 0))
        non_solo_ms_prefix.append(tuple(ns_pref))

        idx = 0
        while idx < n_cells:
            if ch.cell_option[idx] is None:
                idx += 1
                continue
            r_start = idx
            r_end = idx + 1
            while (
                r_end < n_cells
                and ch.cell_option[r_end] is not None
                and ch.signature_break_prefix[r_end + 1] == ch.signature_break_prefix[r_end]
            ):
                r_end += 1
            start_pts[r_start] = True
            end_pts[r_end] = True
            allowed_short_starts[r_start] = True
            allowed_short_starts[r_end] = True
            allowed_short_ends[r_start] = True
            allowed_short_ends[r_end] = True
            for k in range(r_start, r_end):
                bounds[k] = (r_start, r_end)

            # Identify maximal contiguous solo stretches strictly inside this consistent run.
            s_idx = r_start
            while s_idx < r_end:
                if cell_cam_count[s_idx] != 1:
                    s_idx += 1
                    continue
                s_end = s_idx + 1
                while s_end < r_end and cell_cam_count[s_end] == 1:
                    s_end += 1
                if grid_ms[s_end] - grid_ms[s_idx] > effective_max_hold:
                    ch_long_solos.append((s_idx, s_end))
                s_idx = s_end

            idx = r_end
        run_bounds.append(bounds)
        run_start_points.append(start_pts)
        run_end_points.append(end_pts)
        long_solo_runs.append(ch_long_solos)

    has_over_max_solo = any(long_solo_runs)

    def _is_boundary_short_edge(c_idx: int, i: int, j: int) -> bool:
        """True iff [grid_ms[i], grid_ms[j]) is an availability-bounded short edge on `c_idx`:
        starts at `c_idx`'s own hard run start (`i == r0`) or another channel's hard run end,
        and ends at `c_idx`'s own hard run end (`j == r1`) or another channel's hard run start."""
        ch_cand = channels[c_idx]
        if not _channel_covers_range(ch_cand, i, j):
            return False
        r0, r1 = run_bounds[c_idx][i]
        if r0 < 0:
            return False
        start_ok = i == r0 or any(
            other_c != c_idx and run_end_points[other_c][i] for other_c in range(n_cams)
        )
        if not start_ok:
            return False
        return j == r1 or any(
            other_c != c_idx and run_start_points[other_c][j] for other_c in range(n_cams)
        )

    def _is_allowed_over_max_edge(c_idx: int, i: int, j: int) -> bool:
        """True iff [grid_ms[i], grid_ms[j]) may exceed `effective_max_hold` because it covers
        a contiguous solo-camera stretch on `c_idx` that itself exceeds `effective_max_hold`."""
        solos = long_solo_runs[c_idx]
        if not solos or not _channel_covers_range(channels[c_idx], i, j):
            return False
        return any(i <= s0 and s1 <= j for s0, s1 in solos)

    # Exact lexicographic Semi-Markov DP tables:
    # dp[j][c] = (-short_count, -sum_deficit_sq, -over_max_non_solo_ms, total_score), or None.
    # back[j][c] stores (prev_i, prev_c, shot_score, trans_score, cut_type,
    #                    av_offset, handle, eye_viol, cut_reason).
    dp: list[list[tuple[int, int, int, float] | None]] = [[None] * n_cams for _ in range(m_pts)]
    back: list[list[tuple[int, int, float, float, CutType, int, int, bool, str] | None]] = [
        [None] * n_cams for _ in range(m_pts)
    ]

    for j in range(1, m_pts):
        t_end = grid_ms[j]
        # Scan backward over start indices i such that shot duration <= effective_max_hold,
        # continuing past effective_max_hold only when a solo-camera stretch > effective_max_hold
        # exists in the timeline.
        for i in range(j - 1, -1, -1):
            t_start = grid_ms[i]
            shot_dur = t_end - t_start
            is_over_max = shot_dur > effective_max_hold
            if is_over_max and not has_over_max_solo:
                break
            is_short = shot_dur < effective_min_hold
            if is_short and not (allowed_short_starts[i] and allowed_short_ends[j]):
                continue

            step_short = 1 if is_short else 0
            step_deficit = (effective_min_hold - shot_dur) if is_short else 0
            step_deficit_sq = step_deficit * step_deficit
            prior = _duration_prior(shot_dur, effective_min_hold, effective_max_hold)

            for c in range(n_cams):
                ch = channels[c]
                if is_over_max:
                    if not _is_allowed_over_max_edge(c, i, j):
                        continue
                    step_over_max_ns = non_solo_ms_prefix[c][j] - non_solo_ms_prefix[c][i]
                elif is_short:
                    if not _is_boundary_short_edge(c, i, j):
                        continue
                    step_over_max_ns = 0
                else:
                    if not _channel_covers_range(ch, i, j):
                        continue
                    step_over_max_ns = 0
                cur_opt = ch.cell_option[i]
                assert cur_opt is not None
                seam_crossings = (
                    ch.seam_crossing_prefix[j] - ch.seam_crossing_prefix[i + 1]
                    if ch.seam_crossing_prefix
                    else 0
                )
                shot_score = (
                    (ch.emission_prefix[j] - ch.emission_prefix[i])
                    + prior
                    + seam_crossings * _UNMASKED_JUMP_CUT_PENALTY
                )

                if i == 0:
                    cand_key = (-step_short, -step_deficit_sq, -step_over_max_ns, shot_score)
                    cur_best = dp[j][c]
                    if cur_best is None or cand_key > cur_best:
                        dp[j][c] = cand_key
                        back[j][c] = (
                            0,
                            -1,
                            shot_score,
                            0.0,
                            "initial",
                            0,
                            0,
                            False,
                            f"opening shot on {ch.camera_id}",
                        )
                    continue

                for prev_c in range(n_cams):
                    if (
                        prev_c == c
                        and ch.signature_break_prefix[i + 1] == ch.signature_break_prefix[i]
                    ):
                        # Same camera with unchanged framing signature extends its shot directly
                        # instead of inserting a synthetic self-cut.
                        continue
                    prev_key = dp[i][prev_c]
                    if prev_key is None:
                        continue
                    prev_back = back[i][prev_c]
                    assert prev_back is not None
                    prev_start_idx = prev_back[0]
                    prev_ch = channels[prev_c]
                    prev_opt = prev_ch.cell_option[i - 1]
                    assert prev_opt is not None

                    tr_score, ctype, av_off, handle, eye_viol, cut_reason = _evaluate_transition(
                        prev_opt,
                        cur_opt,
                        t_start,
                        grid_ms[prev_start_idx],
                        t_end,
                        prev_ch,
                        ch,
                        ordered_turns,
                        ordered_reactions,
                        ordered_beats,
                        allow_anticipatory_cuts=allow_anticipatory_cuts,
                        use_reaction_evidence=use_reaction_evidence,
                        l_cut_lead_ms=l_cut_lead_ms,
                        j_cut_lead_ms=j_cut_lead_ms,
                        same_angle_seams_ms=seam_set,
                    )
                    cand_key = (
                        prev_key[0] - step_short,
                        prev_key[1] - step_deficit_sq,
                        prev_key[2] - step_over_max_ns,
                        prev_key[3] + tr_score + shot_score,
                    )
                    cur_best = dp[j][c]
                    if cur_best is None or cand_key > cur_best:
                        dp[j][c] = cand_key
                        back[j][c] = (
                            i,
                            prev_c,
                            shot_score,
                            tr_score,
                            ctype,
                            av_off,
                            handle,
                            eye_viol,
                            cut_reason,
                        )

    best_final_c = -1
    best_final_key: tuple[int, int, int, float] | None = None
    for c in range(n_cams):
        cand_final = dp[m_pts - 1][c]
        if cand_final is not None and (best_final_key is None or cand_final > best_final_key):
            best_final_key = cand_final
            best_final_c = c

    if best_final_c < 0 or best_final_key is None or not math.isfinite(best_final_key[3]):
        raise EditorialCameraError(
            f"infeasible semi-Markov camera plan for duration_ms={duration_ms} under "
            f"hold bounds [{min_hold_ms}, {max_hold_ms}]"
        )
    best_final_score = best_final_key[3]

    # Backtrack optimal shot sequence.
    reversed_path: list[tuple[int, int, int, float, float, CutType, int, int, bool, str, int]] = []
    cur_j = m_pts - 1
    cur_c = best_final_c
    while cur_j > 0:
        entry = back[cur_j][cur_c]
        assert entry is not None
        prev_i, prev_c, s_score, tr_score, ctype, av_off, handle, eye_viol, cut_reason = entry
        reversed_path.append(
            (
                prev_i,
                cur_j,
                cur_c,
                s_score,
                tr_score,
                ctype,
                av_off,
                handle,
                eye_viol,
                cut_reason,
                prev_c,
            )
        )
        cur_j = prev_i
        cur_c = prev_c

    reversed_path.reverse()

    shots: list[PlannedCameraShot] = []
    decision_log: list[CameraDecisionRecord] = []
    l_cut_count = 0
    j_cut_count = 0
    eyeline_violations = 0
    total_rx_ms = 0

    for shot_idx, (
        si,
        ei,
        c_idx,
        s_score,
        tr_score,
        ctype,
        av_off,
        handle,
        eye_viol,
        cut_reason,
        prev_c_idx,
    ) in enumerate(reversed_path):
        ch = channels[c_idx]
        shot_opt = ch.cell_option[si]
        assert shot_opt is not None
        t0 = grid_ms[si]
        t1 = grid_ms[ei]
        rx_ms = ch.reaction_ms_prefix[ei] - ch.reaction_ms_prefix[si]
        total_rx_ms += rx_ms
        if ctype == "l_cut":
            l_cut_count += 1
        elif ctype == "j_cut":
            j_cut_count += 1
        if eye_viol:
            eyeline_violations += 1

        active_spk = _active_speaker_for_span(t0, t1, ordered_turns)
        shots.append(
            PlannedCameraShot(
                shot_index=shot_idx,
                camera_id=ch.camera_id,
                track_id=shot_opt.track_id,
                scale=shot_opt.scale,
                start_ms=t0,
                end_ms=t1,
                eyeline_dir=shot_opt.eyeline_dir,
                is_reverse_angle=shot_opt.is_reverse_angle,
                cut_type=ctype,
                av_offset_ms=av_off,
                handle_ms=handle,
                active_speaker_track_id=active_spk,
                reaction_captured=rx_ms > 0,
                rationale=cut_reason,
            )
        )

        # Compute counterfactual feasible alternatives over the exact same `[t0, t1]` interval.
        chosen_combined = s_score + tr_score
        prior = _duration_prior(t1 - t0, effective_min_hold, effective_max_hold)
        alts: list[CameraAlternative] = []
        for alt_c in range(n_cams):
            if alt_c == c_idx:
                continue
            alt_ch = channels[alt_c]
            if (t1 - t0) < effective_min_hold:
                if not _is_boundary_short_edge(alt_c, si, ei):
                    continue
            elif not _channel_covers_range(alt_ch, si, ei):
                continue
            alt_opt = alt_ch.cell_option[si]
            assert alt_opt is not None
            alt_emission = alt_ch.emission_prefix[ei] - alt_ch.emission_prefix[si]
            alt_seam_pen = (
                (alt_ch.seam_crossing_prefix[ei] - alt_ch.seam_crossing_prefix[si + 1])
                * _UNMASKED_JUMP_CUT_PENALTY
                if alt_ch.seam_crossing_prefix
                else 0.0
            )
            if shot_idx == 0 or prev_c_idx < 0:
                alt_s_score = alt_emission + prior + alt_seam_pen
                alt_tr_score = 0.0
            elif (
                alt_c == prev_c_idx
                and alt_ch.signature_break_prefix[si + 1] == alt_ch.signature_break_prefix[si]
            ):
                # Continuing the previous camera merges [prev_t0, t0] + [t0, t1]; enforce
                # max_hold_ms and coverage, and account for the incremental duration-prior delta.
                prev_si = reversed_path[shot_idx - 1][0]
                prev_t0 = grid_ms[prev_si]
                combined_dur = t1 - prev_t0
                if combined_dur > effective_max_hold or not _channel_covers_range(
                    alt_ch, prev_si, ei
                ):
                    continue
                prev_prior = _duration_prior(t0 - prev_t0, effective_min_hold, effective_max_hold)
                merged_prior = _duration_prior(combined_dur, effective_min_hold, effective_max_hold)
                merged_seam_pen = (
                    (alt_ch.seam_crossing_prefix[ei] - alt_ch.seam_crossing_prefix[si])
                    * _UNMASKED_JUMP_CUT_PENALTY
                    if alt_ch.seam_crossing_prefix
                    else 0.0
                )
                alt_s_score = alt_emission + (merged_prior - prev_prior) + merged_seam_pen
                alt_tr_score = 0.0
            else:
                prev_ch = channels[prev_c_idx]
                prev_opt = prev_ch.cell_option[si - 1]
                assert prev_opt is not None
                prev_si = reversed_path[shot_idx - 1][0]
                alt_s_score = alt_emission + prior + alt_seam_pen
                alt_tr_score, _, _, _, _, _ = _evaluate_transition(
                    prev_opt,
                    alt_opt,
                    t0,
                    grid_ms[prev_si],
                    t1,
                    prev_ch,
                    alt_ch,
                    ordered_turns,
                    ordered_reactions,
                    ordered_beats,
                    allow_anticipatory_cuts=allow_anticipatory_cuts,
                    use_reaction_evidence=use_reaction_evidence,
                    l_cut_lead_ms=l_cut_lead_ms,
                    j_cut_lead_ms=j_cut_lead_ms,
                    same_angle_seams_ms=seam_set,
                )
            alts.append(
                CameraAlternative(
                    camera_id=alt_ch.camera_id,
                    track_id=alt_opt.track_id,
                    scale=alt_opt.scale,
                    shot_score=round(alt_s_score, 6),
                    transition_score=round(alt_tr_score, 6),
                    total_delta=round((alt_s_score + alt_tr_score) - chosen_combined, 6),
                )
            )
        alts.sort(key=lambda a: (-a.total_delta, a.camera_id))

        decision_log.append(
            CameraDecisionRecord(
                shot_index=shot_idx,
                start_ms=t0,
                end_ms=t1,
                chosen_camera_id=ch.camera_id,
                chosen_track_id=shot_opt.track_id,
                chosen_scale=shot_opt.scale,
                cut_type=ctype,
                av_offset_ms=av_off,
                handle_ms=handle,
                shot_score=round(s_score, 6),
                transition_score=round(tr_score, 6),
                feasible_alternatives=tuple(alts),
                rationale=cut_reason,
            )
        )

    baseline_shots, baseline_score, baseline_rx_ms = _build_speaker_locked_baseline(
        duration_ms,
        channels,
        grid_ms,
        ordered_turns,
        ordered_reactions,
        ordered_beats,
        min_hold_ms=effective_min_hold,
        max_hold_ms=effective_max_hold,
        use_reaction_evidence=use_reaction_evidence,
        same_angle_seams_ms=seam_set,
    )

    return CameraPlanResult(
        duration_ms=duration_ms,
        shots=tuple(shots),
        baseline_speaker_locked_shots=baseline_shots,
        decision_log=tuple(decision_log),
        pruned_options=tuple(pruned_options),
        total_score=round(best_final_score, 6),
        baseline_score=baseline_score,
        l_cut_count=l_cut_count,
        j_cut_count=j_cut_count,
        reaction_coverage_ms=total_rx_ms,
        baseline_reaction_coverage_ms=baseline_rx_ms,
        eyeline_violation_count=eyeline_violations,
        allow_anticipatory_cuts=allow_anticipatory_cuts,
        use_reaction_evidence=use_reaction_evidence,
    )


def snap_cuts_to_perceptual_anchors(
    cuts_ms: Sequence[int],
    *,
    blink_windows_ms: Sequence[tuple[int, int]] = (),
    saccade_peaks_ms: Sequence[int] = (),
    max_shift_ms: int = 120,
    min_shot_ms: int = 800,
    duration_ms: int | None = None,
) -> tuple[int, ...]:
    """Micro-Edit Tier 4 perceptual cut snapping (UIST 2026 arXiv:2610.40653 + Walter Murch).

    1. Shifts any cut landing *mid-blink* (``b_start <= cut < b_end``) forward to blink completion
       (``+40..80 ms`` when blink ends within that window, or exact ``b_end`` up to
       ``max_shift_ms``).
    2. Snaps non-blink cuts within ``+-max_shift_ms`` onto the nearest head-turn saccade peak
       that is not mid-blink.
    3. Strictly preserves ``min_shot_ms`` spacing between neighboring cuts and timeline edges.
    """
    if type(max_shift_ms) is not int or max_shift_ms < 0:
        raise EditorialCameraError(
            f"max_shift_ms must be a non-negative exact int, got {max_shift_ms!r}"
        )
    if type(min_shot_ms) is not int or min_shot_ms <= 0:
        raise EditorialCameraError(f"min_shot_ms must be a positive exact int, got {min_shot_ms!r}")
    if duration_ms is not None and (type(duration_ms) is not int or duration_ms <= 0):
        raise EditorialCameraError(
            f"duration_ms must be a positive exact int or None, got {duration_ms!r}"
        )

    cuts: list[int] = []
    for idx, raw_c in enumerate(cuts_ms):
        if type(raw_c) is not int or raw_c < 0:
            raise EditorialCameraError(
                f"cuts_ms[{idx}] must be a non-negative exact int, got {raw_c!r}"
            )
        if cuts and raw_c <= cuts[-1]:
            raise EditorialCameraError(
                f"cuts_ms must be strictly increasing, got {raw_c} after {cuts[-1]}"
            )
        if duration_ms is not None and raw_c >= duration_ms:
            raise EditorialCameraError(
                f"cuts_ms[{idx}] ({raw_c}) must be < duration_ms ({duration_ms})"
            )
        cuts.append(raw_c)

    blinks: list[tuple[int, int]] = []
    for idx, win in enumerate(blink_windows_ms):
        if len(win) != 2 or type(win[0]) is not int or type(win[1]) is not int:
            raise EditorialCameraError(f"blink_windows_ms[{idx}] must be (int, int), got {win!r}")
        if win[0] < 0 or win[1] <= win[0]:
            raise EditorialCameraError(f"blink_windows_ms[{idx}] invalid interval: {win!r}")
        blinks.append((win[0], win[1]))

    saccades: list[int] = []
    for idx, pk in enumerate(saccade_peaks_ms):
        if type(pk) is not int or pk < 0:
            raise EditorialCameraError(
                f"saccade_peaks_ms[{idx}] must be a non-negative exact int, got {pk!r}"
            )
        saccades.append(pk)

    if not cuts or max_shift_ms == 0:
        return tuple(cuts)

    def _enclosing_blink(t_ms: int) -> tuple[int, int] | None:
        for b_s, b_e in blinks:
            if b_s <= t_ms < b_e:
                return (b_s, b_e)
        return None

    snapped: list[int] = []
    n_cuts = len(cuts)
    for idx, cut in enumerate(cuts):
        lo_bound = (snapped[-1] + min_shot_ms) if snapped else min_shot_ms
        if idx + 1 < n_cuts:
            hi_bound: int | None = cuts[idx + 1] - min_shot_ms
        elif duration_ms is not None:
            hi_bound = duration_ms - min_shot_ms
        else:
            hi_bound = None

        def _within_bounds(
            cand: int,
            *,
            _cut: int = cut,
            _lo: int = lo_bound,
            _hi: int | None = hi_bound,
        ) -> bool:
            if abs(cand - _cut) > max_shift_ms:
                return False
            if cand < _lo:
                return False
            return _hi is None or cand <= _hi

        chosen = cut
        blink = _enclosing_blink(cut)
        if blink is not None:
            _b_s, b_e = blink
            remain = b_e - cut
            if remain <= max_shift_ms:
                target = max(b_e, cut + min(40, max_shift_ms))
                if target - cut > max_shift_ms:
                    target = b_e
                candidates = [target, b_e]
            else:
                candidates = [cut + min(80, max_shift_ms), cut + min(40, max_shift_ms)]
            for cand in candidates:
                if _within_bounds(cand) and (
                    _enclosing_blink(cand) is None or remain > max_shift_ms
                ):
                    chosen = cand
                    break
        elif saccades:
            best_peak: int | None = None
            best_dist = max_shift_ms + 1
            for pk in saccades:
                dist = abs(pk - cut)
                if dist > max_shift_ms:
                    continue
                if _enclosing_blink(pk) is not None:
                    continue
                if not _within_bounds(pk):
                    continue
                if dist < best_dist or (
                    dist == best_dist and (best_peak is None or pk < best_peak)
                ):
                    best_dist = dist
                    best_peak = pk
            if best_peak is not None:
                chosen = best_peak

        snapped.append(chosen)

    return tuple(snapped)
