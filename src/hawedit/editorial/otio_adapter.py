"""Pure-Python OpenTimelineIO 0.18.1 JSON exporter, importer, loss tracker, roundtrip verifier."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Final, Literal, TypeVar

from hawedit.atomic_fs import reject_duplicate_json_keys, write_text_atomic
from hawedit.editorial.compile import (
    _fps_float_to_rational,
    _resolve_plan_fps,
    _resolve_plan_sample_rate,
)
from hawedit.editorial.plan import Beat, Decision, EditorialPlan, SpanUse, TrackKind
from hawedit.editorial.source import (
    DisplayNormalizationView,
    Observation,
    Source,
    Token,
    TokenRevision,
)
from hawedit.editorial.time import (
    RationalInterval,
    RationalSeconds,
    StreamTimebase,
    map_rational_endpoints_to_frames,
    map_rational_endpoints_to_samples,
)

__all__ = [
    "OTIO_TARGET_VERSION",
    "OtioAdapterError",
    "OtioImportResult",
    "OtioLossDeclaration",
    "OtioRoundtripReport",
    "export_plan_to_otio_json",
    "import_otio_json",
    "verify_otio_roundtrip",
]

OTIO_TARGET_VERSION: Final[str] = "0.18.1"
_T = TypeVar("_T")
_LOSS_SEVERITIES: Final[frozenset[str]] = frozenset({"info", "warning", "lossy"})
_BEAT_MARKER_COLORS: Final[dict[str, str]] = {
    "hook": "RED",
    "cold_open": "ORANGE",
    "setup": "GREEN",
    "escalation": "YELLOW",
    "payoff": "BLUE",
    "reaction": "CYAN",
    "outro": "PURPLE",
}
_STANDARD_OTIO_RATES: Final[tuple[tuple[float, RationalSeconds], ...]] = (
    (24000.0 / 1001.0, RationalSeconds(24_000, 1_001)),
    (30000.0 / 1001.0, RationalSeconds(30_000, 1_001)),
    (60000.0 / 1001.0, RationalSeconds(60_000, 1_001)),
    (24.0, RationalSeconds(24, 1)),
    (25.0, RationalSeconds(25, 1)),
    (30.0, RationalSeconds(30, 1)),
    (50.0, RationalSeconds(50, 1)),
    (60.0, RationalSeconds(60, 1)),
    (44100.0, RationalSeconds(44_100, 1)),
    (48000.0, RationalSeconds(48_000, 1)),
    (96000.0, RationalSeconds(96_000, 1)),
)


class OtioAdapterError(ValueError):
    """Raised on any strict fail-stop OTIO 0.18.1 schema, provenance, or roundtrip error."""


@dataclass(frozen=True, slots=True)
class OtioLossDeclaration:
    """Explicit declaration of an editorial effect OTIO cannot represent natively."""

    entity_id: str
    effect_kind: str
    reason: str
    severity: Literal["info", "warning", "lossy"] = "lossy"
    fallback_representation: str = "metadata_only"

    def __post_init__(self) -> None:
        if not isinstance(self.entity_id, str) or not self.entity_id.strip():
            raise OtioAdapterError("OtioLossDeclaration.entity_id must be a non-empty string")
        if not isinstance(self.effect_kind, str) or not self.effect_kind.strip():
            raise OtioAdapterError("OtioLossDeclaration.effect_kind must be a non-empty string")
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise OtioAdapterError("OtioLossDeclaration.reason must be a non-empty string")
        if self.severity not in _LOSS_SEVERITIES:
            raise OtioAdapterError(f"OtioLossDeclaration.severity invalid: {self.severity!r}")
        if (
            not isinstance(self.fallback_representation, str)
            or not self.fallback_representation.strip()
        ):
            raise OtioAdapterError(
                "OtioLossDeclaration.fallback_representation must be a non-empty string"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity_id": self.entity_id,
            "effect_kind": self.effect_kind,
            "reason": self.reason,
            "severity": self.severity,
            "fallback_representation": self.fallback_representation,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> OtioLossDeclaration:
        if not isinstance(data, Mapping):
            raise OtioAdapterError("OtioLossDeclaration JSON must be an object")
        req = frozenset({"entity_id", "effect_kind", "reason"})
        opt = frozenset({"severity", "fallback_representation"})
        keys = set(data.keys())
        if missing := req - keys:
            raise OtioAdapterError(f"OtioLossDeclaration missing field(s): {sorted(missing)}")
        if unknown := keys - (req | opt):
            raise OtioAdapterError(f"OtioLossDeclaration unknown field(s): {sorted(unknown)}")
        return cls(
            entity_id=data["entity_id"],
            effect_kind=data["effect_kind"],
            reason=data["reason"],
            severity=data.get("severity", "lossy"),
            fallback_representation=data.get("fallback_representation", "metadata_only"),
        )


@dataclass(frozen=True, slots=True)
class OtioImportResult:
    """Result of importing an OpenTimelineIO 0.18.1 JSON document into ``EditorialPlan``."""

    plan: EditorialPlan
    timeline_name: str
    loss_declarations: tuple[OtioLossDeclaration, ...]
    imported_markers: tuple[dict[str, Any], ...]


@dataclass(frozen=True, slots=True)
class OtioRoundtripReport:
    """Quantitative verification report for OTIO 0.18.1 export -> import roundtrip fidelity."""

    passed: bool
    max_video_dst_error_frames: float
    max_video_src_error_frames: float
    max_audio_dst_error_samples: float
    max_audio_src_error_samples: float
    source_hashes_preserved: bool
    span_count_matched: bool
    loss_declarations: tuple[OtioLossDeclaration, ...]
    issues: tuple[str, ...] = ()

    def raise_if_failed(self) -> None:
        if not self.passed:
            raise OtioAdapterError("; ".join(self.issues) or "OTIO roundtrip verification failed")


def _reject_json_constant(value: str) -> None:
    raise OtioAdapterError(f"Non-standard JSON numeric constant {value!r} is forbidden")


def _rt(value: int | float, rate: float) -> dict[str, Any]:
    return {
        "OTIO_SCHEMA": "RationalTime.1",
        "rate": float(rate),
        "value": float(value),
    }


def _tr(start_val: int | float, dur_val: int | float, rate: float) -> dict[str, Any]:
    return {
        "OTIO_SCHEMA": "TimeRange.1",
        "start_time": _rt(start_val, rate),
        "duration": _rt(dur_val, rate),
    }


def _marker_v2(
    *,
    name: str,
    color: str,
    start_val: int | float,
    dur_val: int | float,
    rate: float,
    comment: str = "",
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "OTIO_SCHEMA": "Marker.2",
        "name": name,
        "color": color.upper(),
        "marked_range": _tr(start_val, dur_val, rate),
        "comment": comment,
        "metadata": metadata or {},
    }


def _external_ref(source: Source) -> dict[str, Any]:
    return {
        "OTIO_SCHEMA": "ExternalReference.1",
        "name": source.stream_id,
        "available_range": None,
        "available_image_bounds": None,
        "target_url": source.uri
        if source.uri is not None
        else f"urn:hawedit:sha256:{source.asset_hash}",
        "metadata": {
            "hawedit": {
                "source_id": source.stream_id,
                "asset_hash": source.asset_hash,
                "pts_map_hash": source.pts_map_hash,
                "rights_id": source.rights_id,
                "timebase": source.timebase.to_dict() if source.timebase is not None else None,
            }
        },
    }


def _gap(name: str, dur_ticks: int, rate: float) -> dict[str, Any]:
    return {
        "OTIO_SCHEMA": "Gap.1",
        "name": name,
        "source_range": _tr(0, dur_ticks, rate),
        "effects": [],
        "markers": [],
        "enabled": True,
        "metadata": {},
    }


def _pack_non_overlapping_lanes(
    spans: Sequence[SpanUse],
    tick_bounds: Sequence[tuple[int, int]],
) -> list[list[tuple[SpanUse, int, int]]]:
    """Greedily pack spans into non-overlapping sequential OTIO tracks."""
    lanes: list[list[tuple[SpanUse, int, int]]] = []
    lane_ends: list[int] = []
    ordered = sorted(
        zip(spans, tick_bounds, strict=True),
        key=lambda item: (item[1][0], item[1][1], item[0].id),
    )
    for su, (s_tick, e_tick) in ordered:
        placed = False
        for lane_idx, end_tick in enumerate(lane_ends):
            if s_tick >= end_tick:
                lanes[lane_idx].append((su, s_tick, e_tick))
                lane_ends[lane_idx] = e_tick
                placed = True
                break
        if not placed:
            lanes.append([(su, s_tick, e_tick)])
            lane_ends.append(e_tick)
    return lanes


def _build_track_children(
    lane_items: Sequence[tuple[SpanUse, int, int]],
    *,
    plan: EditorialPlan,
    rate_rat: RationalSeconds,
    rate_float: float,
    is_audio: bool,
    losses: list[OtioLossDeclaration],
) -> list[dict[str, Any]]:
    children: list[dict[str, Any]] = []
    cursor = 0
    gap_idx = 0
    for su, dst_s_tick, dst_e_tick in lane_items:
        if dst_s_tick < 0:
            raise OtioAdapterError(
                f"SpanUse {su.id!r} destination start tick ({dst_s_tick}) must be >= 0"
            )
        if dst_s_tick < cursor:
            raise OtioAdapterError(
                f"SpanUse {su.id!r} destination start tick ({dst_s_tick}) "
                f"precedes cursor ({cursor})"
            )
        dur_ticks = dst_e_tick - dst_s_tick
        if dur_ticks <= 0:
            raise OtioAdapterError(
                f"SpanUse {su.id!r} quantized to non-positive OTIO duration ({dur_ticks} ticks)"
            )
        if dst_s_tick > cursor:
            children.append(_gap(f"gap_{gap_idx}", dst_s_tick - cursor, rate_float))
            gap_idx += 1

        src = plan.source_by_id(su.source_id)
        origin = src.timebase.start_pts if src.timebase is not None else RationalSeconds.zero()
        quantized_dst_dur = RationalSeconds(dur_ticks, 1) / rate_rat
        rel_src_start = su.src_range.start - origin
        rel_src_end = su.src_range.end - origin
        is_unit_speed = su.speed_ratio == RationalSeconds(1, 1)
        if is_unit_speed:
            # Midpoint between src_start and (src_end - quantized_dst_dur) guarantees BOTH
            # src_start and src_end roundtrip within <= 1 tick for every 1x-speed clip.
            target_rel_src_start = (rel_src_start + (rel_src_end - quantized_dst_dur)) / 2
            if not rel_src_start.is_negative and target_rel_src_start.is_negative:
                target_rel_src_start = RationalSeconds.zero()
        else:
            target_rel_src_start = rel_src_start

        if is_audio:
            sr = rate_rat.num // rate_rat.den
            src_s_tick = target_rel_src_start.to_ticks_rounded(sr)
        else:
            src_s_tick = target_rel_src_start.to_ticks_rounded(rate_rat)

        effects: list[dict[str, Any]] = []
        if not is_unit_speed:
            effective_speed = su.src_range.duration / quantized_dst_dur
            effects.append(
                {
                    "OTIO_SCHEMA": "LinearTimeWarp.1",
                    "name": f"speed_{su.id}",
                    "effect_name": "LinearTimeWarp",
                    "time_scalar": effective_speed.to_float(),
                    "metadata": {
                        "hawedit": {"speed_ratio": effective_speed.to_dict()},
                    },
                }
            )
            losses.append(
                OtioLossDeclaration(
                    entity_id=su.id,
                    effect_kind="speed_ramp",
                    reason=(
                        f"SpanUse {su.id!r} has non-unit speed_ratio {su.speed_ratio}; "
                        f"represented as LinearTimeWarp.1"
                    ),
                    severity="warning",
                    fallback_representation="LinearTimeWarp.1",
                )
            )

        clip_meta: dict[str, Any] = {
            "hawedit": {
                "span_use_id": su.id,
                "source_id": su.source_id,
                "track": su.track,
                "role": su.role,
                "is_repeat": su.is_repeat,
                "span_metadata": su.to_dict().get("metadata", {}),
            }
        }
        clip: dict[str, Any] = {
            "OTIO_SCHEMA": "Clip.2",
            "name": su.id,
            "source_range": _tr(src_s_tick, dur_ticks, rate_float),
            "effects": effects,
            "markers": [],
            "enabled": True,
            "active_media_reference_key": "DEFAULT_MEDIA",
            "media_references": {
                "DEFAULT_MEDIA": _external_ref(src),
            },
            "metadata": clip_meta,
        }
        children.append(clip)
        cursor = dst_e_tick
    return children


def export_plan_to_otio_json(
    plan: EditorialPlan,
    out_path: Path | None = None,
    *,
    timeline_name: str | None = None,
) -> dict[str, Any]:
    """Export an ``EditorialPlan`` to a pure-Python OpenTimelineIO 0.18.1 JSON dictionary.

    Video tracks use exact drift-free mapped video frame coordinates at ``fps``, while audio tracks
    use exact drift-free mapped sample coordinates at ``sample_rate`` so mid-frame audio boundary
    edits and picture-zero J-cuts round-trip within ``<= 1`` frame and ``<= 1`` sample.
    """
    if not isinstance(plan, EditorialPlan):
        raise OtioAdapterError(f"Expected EditorialPlan, got {type(plan).__name__}")

    fps = _resolve_plan_fps(plan)
    fps_float = fps.to_float()
    sample_rate = _resolve_plan_sample_rate(plan)
    sr_rat = RationalSeconds(sample_rate, 1)
    sr_float = float(sample_rate)

    losses: list[OtioLossDeclaration] = []
    tracks: list[dict[str, Any]] = []

    # --- Video tracks (drift-free mapped absolute frame endpoints) ---
    video_spans = sorted(
        (su for su in plan.span_uses if su.track == "video"),
        key=lambda su: (su.dst_range.start, su.dst_range.end, su.id),
    )
    if video_spans:
        v_pts = sorted(
            {RationalSeconds.zero()}
            | {pt for su in video_spans for pt in (su.dst_range.start, su.dst_range.end)}
        )
        v_bmap = map_rational_endpoints_to_frames(v_pts, fps=fps)
        v_lookup = dict(zip(v_pts, v_bmap.endpoints, strict=True))
        v_bounds = [
            (v_lookup[su.dst_range.start], v_lookup[su.dst_range.end]) for su in video_spans
        ]
        v_lanes = _pack_non_overlapping_lanes(video_spans, v_bounds)
        if len(v_lanes) > 1:
            losses.append(
                OtioLossDeclaration(
                    entity_id="video_tracks",
                    effect_kind="multi_lane_video_composite",
                    reason=(
                        f"{len(v_lanes)} overlapping video lanes exported as separate OTIO "
                        f"Video tracks; compositor geometry is preserved only in metadata"
                    ),
                    severity="lossy",
                    fallback_representation="stacked_video_tracks",
                )
            )
        for lane_idx, lane_items in enumerate(v_lanes, start=1):
            children = _build_track_children(
                lane_items,
                plan=plan,
                rate_rat=fps,
                rate_float=fps_float,
                is_audio=False,
                losses=losses,
            )
            tracks.append(
                {
                    "OTIO_SCHEMA": "Track.1",
                    "name": f"V{lane_idx}",
                    "kind": "Video",
                    "source_range": None,
                    "effects": [],
                    "markers": [],
                    "enabled": True,
                    "metadata": {
                        "hawedit": {
                            "track": "video",
                            "lane": lane_idx,
                            "rate_rational": fps.to_dict(),
                        }
                    },
                    "children": children,
                }
            )

    # --- Audio tracks (drift-free mapped absolute sample endpoints for mid-frame edits) ---
    audio_spans = sorted(
        (su for su in plan.span_uses if su.track == "audio"),
        key=lambda su: (su.dst_range.start, su.dst_range.end, su.id),
    )
    if audio_spans:
        a_pts = sorted(
            {RationalSeconds.zero()}
            | {pt for su in audio_spans for pt in (su.dst_range.start, su.dst_range.end)}
        )
        a_bmap = map_rational_endpoints_to_samples(a_pts, sample_rate=sample_rate)
        a_lookup = dict(zip(a_pts, a_bmap.endpoints, strict=True))
        a_bounds = [
            (a_lookup[su.dst_range.start], a_lookup[su.dst_range.end]) for su in audio_spans
        ]
        a_lanes = _pack_non_overlapping_lanes(audio_spans, a_bounds)
        for lane_idx, lane_items in enumerate(a_lanes, start=1):
            children = _build_track_children(
                lane_items,
                plan=plan,
                rate_rat=sr_rat,
                rate_float=sr_float,
                is_audio=True,
                losses=losses,
            )
            tracks.append(
                {
                    "OTIO_SCHEMA": "Track.1",
                    "name": f"A{lane_idx}",
                    "kind": "Audio",
                    "source_range": None,
                    "effects": [],
                    "markers": [],
                    "enabled": True,
                    "metadata": {
                        "hawedit": {
                            "track": "audio",
                            "lane": lane_idx,
                            "rate_rational": sr_rat.to_dict(),
                        }
                    },
                    "children": children,
                }
            )

    # --- Markers for beats + explicit loss declarations for graphic/subtitle overlays & camera ---
    stack_markers: list[dict[str, Any]] = []
    for beat in plan.beats:
        dst_starts: list[RationalSeconds] = []
        dst_ends: list[RationalSeconds] = []
        for tid in beat.token_ids:
            for occ in plan.map_token_to_dest_occurrences(tid, track="audio"):
                if not occ.is_repeat:
                    dst_starts.append(occ.dst_range.start)
                    dst_ends.append(occ.dst_range.end)
        if not dst_starts:
            for tid in beat.token_ids:
                for occ in plan.map_token_to_dest_occurrences(tid, track="audio"):
                    dst_starts.append(occ.dst_range.start)
                    dst_ends.append(occ.dst_range.end)
        if dst_starts and dst_ends:
            b_start = min(dst_starts)
            b_end = max(dst_ends)
            f_map = map_rational_endpoints_to_frames([b_start, b_end], fps=fps)
            stack_markers.append(
                _marker_v2(
                    name=f"Beat:{beat.id}",
                    color=_BEAT_MARKER_COLORS.get(beat.purpose, "GREEN"),
                    start_val=f_map.endpoints[0],
                    dur_val=max(1, f_map.durations[0]),
                    rate=fps_float,
                    comment=f"purpose={beat.purpose}",
                    metadata={"hawedit": {"kind": "beat", "beat": beat.to_dict()}},
                )
            )

    for su in plan.span_uses:
        if su.track in ("graphic", "subtitle"):
            f_map = map_rational_endpoints_to_frames(
                [su.dst_range.start, su.dst_range.end], fps=fps
            )
            stack_markers.append(
                _marker_v2(
                    name=f"{su.track}:{su.id}",
                    color="MAGENTA" if su.track == "graphic" else "WHITE",
                    start_val=f_map.endpoints[0],
                    dur_val=max(1, f_map.durations[0]),
                    rate=fps_float,
                    comment=f"role={su.role}",
                    metadata={"hawedit": {"kind": su.track, "span_use": su.to_dict()}},
                )
            )
            losses.append(
                OtioLossDeclaration(
                    entity_id=su.id,
                    effect_kind=f"{su.track}_overlay",
                    reason=(
                        f"OTIO 0.18.1 has no native renderer for HawEdit {su.track} overlay "
                        f"{su.id!r} (role={su.role!r})"
                    ),
                    severity="lossy",
                    fallback_representation="Marker.2",
                )
            )

    for dec in plan.decisions:
        if dec.actual_choice not in ("locked", "keep", "none"):
            losses.append(
                OtioLossDeclaration(
                    entity_id=dec.id,
                    effect_kind="editorial_decision_effect",
                    reason=(
                        f"Decision {dec.id!r} (choice={dec.actual_choice!r}) requires HawEdit "
                        f"compositor/reframe runtime; exported in timeline metadata only"
                    ),
                    severity="warning",
                    fallback_representation="metadata_only",
                )
            )

    clip_id = str(plan.target_profile.get("clip_id", "hawedit_plan"))
    resolved_name = timeline_name or f"HawEdit_{clip_id}"

    timeline: dict[str, Any] = {
        "OTIO_SCHEMA": "Timeline.1",
        "name": resolved_name,
        "global_start_time": _rt(0, fps_float),
        "tracks": {
            "OTIO_SCHEMA": "Stack.1",
            "name": "tracks",
            "source_range": None,
            "effects": [],
            "markers": stack_markers,
            "enabled": True,
            "metadata": {},
            "children": tracks,
        },
        "metadata": {
            "hawedit": {
                "otio_target_version": OTIO_TARGET_VERSION,
                "plan_version": plan.plan_version,
                "plan_digest": plan.plan_digest(),
                "constraints_version": plan.constraints_version,
                "target_profile": plan.to_dict()["target_profile"],
                "sources": [s.to_dict() for s in plan.sources],
                "tokens": [t.to_dict() for t in plan.tokens],
                "revisions": [r.to_dict() for r in plan.revisions],
                "observations": [o.to_dict() for o in plan.observations],
                "beats": [b.to_dict() for b in plan.beats],
                "decisions": [d.to_dict() for d in plan.decisions],
                "display_views": [v.to_dict() for v in plan.display_views],
                "loss_declarations": [loss.to_dict() for loss in losses],
            }
        },
    }

    if out_path is not None:
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(
            dest,
            json.dumps(timeline, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )

    return timeline


def _parse_otio_rate(
    raw_rate: object,
    hint: Mapping[str, Any] | None = None,
) -> RationalSeconds:
    if isinstance(raw_rate, bool) or not isinstance(raw_rate, int | float):
        raise OtioAdapterError(f"OTIO RationalTime.rate must be numeric, got {raw_rate!r}")
    rate_f = float(raw_rate)
    if not math.isfinite(rate_f) or rate_f <= 0.0:
        raise OtioAdapterError(f"OTIO RationalTime.rate must be positive finite, got {raw_rate!r}")
    if isinstance(hint, Mapping) and set(hint.keys()) == {"num", "den"}:
        cand = RationalSeconds.from_dict(hint)
        if cand.is_positive and abs(cand.to_float() - rate_f) <= 1e-6:
            return cand
    for target, rat in _STANDARD_OTIO_RATES:
        if abs(rate_f - target) <= 1e-4:
            return rat
    return _fps_float_to_rational(rate_f)


def _parse_rational_time(
    obj: object,
    label: str,
    *,
    rate_hint: Mapping[str, Any] | None = None,
) -> tuple[RationalSeconds, RationalSeconds]:
    """Parse ``RationalTime.1`` into ``(exact_seconds, exact_rate)``."""
    if not isinstance(obj, Mapping) or obj.get("OTIO_SCHEMA") != "RationalTime.1":
        raise OtioAdapterError(f"{label} must be an OTIO RationalTime.1 object")
    raw_val = obj.get("value")
    if (
        isinstance(raw_val, bool)
        or not isinstance(raw_val, int | float)
        or not math.isfinite(float(raw_val))
    ):
        raise OtioAdapterError(f"{label}.value must be a finite number, got {raw_val!r}")
    rate_rat = _parse_otio_rate(obj.get("rate"), hint=rate_hint)
    val_frac = Fraction(float(raw_val)).limit_denominator(1_000_000)
    seconds = RationalSeconds.from_fraction(val_frac) / rate_rat
    return seconds, rate_rat


def _parse_time_range(
    obj: object,
    label: str,
    *,
    rate_hint: Mapping[str, Any] | None = None,
) -> tuple[RationalSeconds, RationalSeconds, RationalSeconds]:
    """Parse ``TimeRange.1`` into ``(start_seconds, duration_seconds, rate)``."""
    if not isinstance(obj, Mapping) or obj.get("OTIO_SCHEMA") != "TimeRange.1":
        raise OtioAdapterError(f"{label} must be an OTIO TimeRange.1 object")
    start_s, rate_s = _parse_rational_time(
        obj.get("start_time"), f"{label}.start_time", rate_hint=rate_hint
    )
    dur_s, rate_d = _parse_rational_time(
        obj.get("duration"), f"{label}.duration", rate_hint=rate_hint
    )
    if dur_s.is_negative:
        raise OtioAdapterError(f"{label}.duration cannot be negative ({dur_s})")
    return start_s, dur_s, rate_d if rate_d == rate_s else rate_s


def _load_otio_payload(payload: Mapping[str, Any] | str | Path) -> Mapping[str, Any]:
    if isinstance(payload, Path):
        if not payload.is_file():
            raise FileNotFoundError(f"OTIO file not found: {payload}")
        raw_str = payload.read_text(encoding="utf-8")
        return _load_otio_payload(raw_str)
    if isinstance(payload, str):
        try:
            decoded: object = json.loads(
                payload,
                object_pairs_hook=lambda pairs: reject_duplicate_json_keys(
                    pairs, error_cls=OtioAdapterError, label="duplicate JSON key in OTIO"
                ),
                parse_constant=_reject_json_constant,
            )
        except json.JSONDecodeError as exc:
            raise OtioAdapterError(f"Invalid OTIO JSON: {exc.msg}") from exc
        if not isinstance(decoded, Mapping):
            raise OtioAdapterError("OTIO JSON root must be an object")
        return decoded
    if isinstance(payload, Mapping):
        return payload
    raise OtioAdapterError(f"Unsupported OTIO payload type: {type(payload).__name__}")


def import_otio_json(payload: Mapping[str, Any] | str | Path) -> OtioImportResult:
    """Import an OpenTimelineIO 0.18.1 JSON document strictly from OTIO timeline geometry."""
    doc = _load_otio_payload(payload)
    if doc.get("OTIO_SCHEMA") != "Timeline.1":
        raise OtioAdapterError(f"Expected OTIO_SCHEMA 'Timeline.1', got {doc.get('OTIO_SCHEMA')!r}")
    timeline_name = str(doc.get("name") or "imported_timeline")
    tracks_obj = doc.get("tracks")
    if not isinstance(tracks_obj, Mapping) or tracks_obj.get("OTIO_SCHEMA") != "Stack.1":
        raise OtioAdapterError("Timeline.tracks must be an OTIO Stack.1 object")

    raw_children = tracks_obj.get("children")
    if not isinstance(raw_children, list):
        raise OtioAdapterError("Stack.1.children must be a list")

    root_meta = doc.get("metadata", {})
    hw_root = root_meta.get("hawedit", {}) if isinstance(root_meta, Mapping) else {}
    if not isinstance(hw_root, Mapping):
        hw_root = {}

    raw_losses = hw_root.get("loss_declarations", ())
    if not isinstance(raw_losses, list | tuple):
        raise OtioAdapterError("metadata.hawedit.loss_declarations must be a list")
    losses: list[OtioLossDeclaration] = []
    for l_idx, raw_loss in enumerate(raw_losses):
        if not isinstance(raw_loss, Mapping):
            raise OtioAdapterError(f"metadata.hawedit.loss_declarations[{l_idx}] must be an object")
        losses.append(OtioLossDeclaration.from_dict(raw_loss))

    imported_markers: list[dict[str, Any]] = []
    raw_stack_markers = tracks_obj.get("markers", [])
    if isinstance(raw_stack_markers, list):
        for m in raw_stack_markers:
            if isinstance(m, Mapping):
                schema = m.get("OTIO_SCHEMA")
                if schema not in ("Marker.2", "Marker.1"):
                    raise OtioAdapterError(f"Unsupported marker OTIO_SCHEMA: {schema!r}")
                imported_markers.append(dict(m))

    sources_by_id: dict[str, Source] = {}
    span_uses: list[SpanUse] = []
    clip_counter = 0

    for t_idx, trk in enumerate(raw_children):
        if not isinstance(trk, Mapping) or trk.get("OTIO_SCHEMA") != "Track.1":
            raise OtioAdapterError(f"Stack.children[{t_idx}] must be an OTIO Track.1 object")
        kind = trk.get("kind")
        if kind == "Video":
            track_kind: TrackKind = "video"
        elif kind == "Audio":
            track_kind = "audio"
        else:
            raise OtioAdapterError(f"Track[{t_idx}].kind must be 'Video' or 'Audio', got {kind!r}")

        trk_meta = trk.get("metadata", {})
        hw_trk = trk_meta.get("hawedit", {}) if isinstance(trk_meta, Mapping) else {}
        rate_hint = hw_trk.get("rate_rational") if isinstance(hw_trk, Mapping) else None

        trk_children = trk.get("children")
        if not isinstance(trk_children, list):
            raise OtioAdapterError(f"Track[{t_idx}].children must be a list")

        cursor = RationalSeconds.zero()
        for c_idx, item in enumerate(trk_children):
            if not isinstance(item, Mapping):
                raise OtioAdapterError(f"Track[{t_idx}].children[{c_idx}] must be an object")
            schema = item.get("OTIO_SCHEMA")
            if schema == "Gap.1":
                _, gap_dur, _ = _parse_time_range(
                    item.get("source_range"),
                    f"Track[{t_idx}].Gap[{c_idx}].source_range",
                    rate_hint=rate_hint,
                )
                cursor = cursor + gap_dur
                continue
            if schema == "Transition.1":
                losses.append(
                    OtioLossDeclaration(
                        entity_id=str(item.get("name") or f"transition_{t_idx}_{c_idx}"),
                        effect_kind="Transition.1",
                        reason="OTIO Transition.1 has no direct SpanUse representation",
                        severity="lossy",
                        fallback_representation="omitted",
                    )
                )
                continue
            if schema != "Clip.2":
                raise OtioAdapterError(
                    f"Unsupported OTIO item schema at Track[{t_idx}].children[{c_idx}]: {schema!r}"
                )

            src_start, dst_dur, _item_rate = _parse_time_range(
                item.get("source_range"),
                f"Track[{t_idx}].Clip[{c_idx}].source_range",
                rate_hint=rate_hint,
            )
            if dst_dur.is_zero:
                raise OtioAdapterError(f"Clip[{c_idx}] has zero duration")

            # Inspect OTIO effects: support LinearTimeWarp.1 and declare any unknown effect loss.
            speed_ratio = RationalSeconds(1, 1)
            raw_effects = item.get("effects", [])
            if not isinstance(raw_effects, list):
                raise OtioAdapterError(f"Clip[{c_idx}].effects must be a list")
            for e_idx, eff in enumerate(raw_effects):
                if not isinstance(eff, Mapping):
                    raise OtioAdapterError(f"Clip[{c_idx}].effects[{e_idx}] must be an object")
                eff_schema = str(eff.get("OTIO_SCHEMA") or "UnknownEffect")
                if eff_schema == "LinearTimeWarp.1":
                    eff_meta = eff.get("metadata", {})
                    hw_eff = eff_meta.get("hawedit", {}) if isinstance(eff_meta, Mapping) else {}
                    if isinstance(hw_eff, Mapping) and "speed_ratio" in hw_eff:
                        try:
                            eff_ratio = RationalSeconds.from_dict(hw_eff["speed_ratio"])
                        except (ValueError, TypeError) as exc:
                            raise OtioAdapterError(
                                f"Clip[{c_idx}].effects[{e_idx}] invalid speed_ratio: {exc}"
                            ) from exc
                    else:
                        raw_scalar = eff.get("time_scalar", 1.0)
                        if isinstance(raw_scalar, bool) or not isinstance(raw_scalar, int | float):
                            raise OtioAdapterError(
                                f"Clip[{c_idx}].effects[{e_idx}].time_scalar must be numeric, "
                                f"got {raw_scalar!r}"
                            )
                        scalar = float(raw_scalar)
                        if not math.isfinite(scalar) or scalar <= 0.0:
                            raise OtioAdapterError(
                                f"Clip[{c_idx}].effects[{e_idx}].time_scalar must be positive "
                                f"finite, got {raw_scalar!r}"
                            )
                        eff_ratio = RationalSeconds.from_fraction(
                            Fraction(scalar).limit_denominator(10_000)
                        )
                    if not eff_ratio.is_positive:
                        raise OtioAdapterError(
                            f"Clip[{c_idx}].effects[{e_idx}] speed_ratio must be positive, "
                            f"got {eff_ratio}"
                        )
                    speed_ratio = speed_ratio * eff_ratio
                else:
                    losses.append(
                        OtioLossDeclaration(
                            entity_id=str(item.get("name") or f"clip_{clip_counter}"),
                            effect_kind=eff_schema,
                            reason=(
                                f"Unsupported OTIO effect {eff_schema!r} on clip "
                                f"{item.get('name')!r}"
                            ),
                            severity="lossy",
                            fallback_representation="omitted",
                        )
                    )

            # Validate ExternalReference.1 first so StreamTimebase.start_pts offsets src_range.
            active_key = item.get("active_media_reference_key", "DEFAULT_MEDIA")
            media_refs = item.get("media_references")
            if not isinstance(media_refs, Mapping) or active_key not in media_refs:
                raise OtioAdapterError(
                    f"Clip.2 {item.get('name')!r} missing active media reference {active_key!r}"
                )
            ref = media_refs[active_key]
            if not isinstance(ref, Mapping) or ref.get("OTIO_SCHEMA") != "ExternalReference.1":
                raise OtioAdapterError(
                    f"Clip.2 {item.get('name')!r} requires ExternalReference.1 media reference"
                )
            ref_meta = ref.get("metadata", {})
            hw_ref = ref_meta.get("hawedit", {}) if isinstance(ref_meta, Mapping) else {}
            if not isinstance(hw_ref, Mapping) or not hw_ref.get("asset_hash"):
                raise OtioAdapterError(
                    f"ExternalReference.1 for clip {item.get('name')!r} missing required "
                    f"metadata.hawedit.asset_hash"
                )
            source_id = str(hw_ref.get("source_id") or ref.get("name") or f"src_{clip_counter}")
            asset_hash = str(hw_ref["asset_hash"])
            pts_map_hash = str(hw_ref.get("pts_map_hash") or asset_hash)
            rights_id = str(hw_ref.get("rights_id") or "otio:imported")
            raw_tb = hw_ref.get("timebase")
            tb: StreamTimebase | None = None
            if raw_tb is not None:
                if not isinstance(raw_tb, Mapping):
                    raise OtioAdapterError(
                        f"ExternalReference.1 timebase for {source_id!r} must be an object or null"
                    )
                try:
                    tb = StreamTimebase.from_dict(raw_tb)
                except (ValueError, TypeError) as exc:
                    raise OtioAdapterError(
                        f"Invalid ExternalReference.1 timebase for {source_id!r}: {exc}"
                    ) from exc
            target_url = ref.get("target_url")
            uri = str(target_url) if isinstance(target_url, str) and target_url.strip() else None

            try:
                src_obj = Source(
                    asset_hash=asset_hash,
                    stream_id=source_id,
                    pts_map_hash=pts_map_hash,
                    rights_id=rights_id,
                    uri=uri,
                    timebase=tb,
                )
            except (ValueError, TypeError) as exc:
                raise OtioAdapterError(
                    f"Invalid ExternalReference.1 Source for {source_id!r}: {exc}"
                ) from exc

            if source_id in sources_by_id:
                existing = sources_by_id[source_id]
                if (
                    existing.asset_hash != src_obj.asset_hash
                    or existing.pts_map_hash != src_obj.pts_map_hash
                    or existing.rights_id != src_obj.rights_id
                ):
                    raise OtioAdapterError(
                        f"Conflicting ExternalReference.1 provenance for source_id {source_id!r}"
                    )
            else:
                sources_by_id[source_id] = src_obj

            src_origin = tb.start_pts if tb is not None else RationalSeconds.zero()
            abs_src_start = src_start + src_origin
            src_dur = dst_dur * speed_ratio
            dst_range = RationalInterval(cursor, cursor + dst_dur)
            src_range = RationalInterval(abs_src_start, abs_src_start + src_dur)
            cursor = cursor + dst_dur

            item_meta = item.get("metadata", {})
            hw_clip = item_meta.get("hawedit", {}) if isinstance(item_meta, Mapping) else {}
            if not isinstance(hw_clip, Mapping):
                hw_clip = {}

            span_id = str(hw_clip.get("span_use_id") or item.get("name") or f"clip_{clip_counter}")
            role = str(hw_clip.get("role") or ("body" if track_kind == "video" else "dialogue"))
            raw_is_repeat = hw_clip.get("is_repeat", False)
            if type(raw_is_repeat) is not bool:
                raise OtioAdapterError(
                    f"Clip[{c_idx}] metadata.hawedit.is_repeat must be bool, "
                    f"got {type(raw_is_repeat).__name__} ({raw_is_repeat!r})"
                )
            is_repeat = raw_is_repeat
            span_meta = hw_clip.get("span_metadata", {})
            if not isinstance(span_meta, Mapping):
                span_meta = {}

            try:
                span_uses.append(
                    SpanUse(
                        id=span_id,
                        source_id=source_id,
                        src_range=src_range,
                        dst_range=dst_range,
                        track=track_kind,
                        role=role,
                        is_repeat=is_repeat,
                        metadata=span_meta,
                    )
                )
            except (ValueError, TypeError) as exc:
                raise OtioAdapterError(f"Invalid imported SpanUse {span_id!r}: {exc}") from exc
            clip_counter += 1

    def _parse_hw_list(field: str, parser: Callable[[Mapping[str, Any]], _T]) -> tuple[_T, ...]:
        raw_seq = hw_root.get(field, ())
        if not isinstance(raw_seq, list | tuple):
            raise OtioAdapterError(f"metadata.hawedit.{field} must be a list")
        out: list[_T] = []
        for idx, elem in enumerate(raw_seq):
            if not isinstance(elem, Mapping):
                raise OtioAdapterError(f"metadata.hawedit.{field}[{idx}] must be an object")
            try:
                out.append(parser(elem))
            except (ValueError, TypeError, KeyError) as exc:
                raise OtioAdapterError(f"Invalid metadata.hawedit.{field}[{idx}]: {exc}") from exc
        return tuple(out)

    # Restore any unclipped sources (e.g. token/observation/marker-only streams) preserved in
    # metadata.hawedit.sources without overriding clip ExternalReference.1 provenance.
    for meta_src in _parse_hw_list("sources", Source.from_dict):
        if meta_src.stream_id not in sources_by_id:
            sources_by_id[meta_src.stream_id] = meta_src

    if not sources_by_id:
        raise OtioAdapterError("OTIO Timeline contains zero imported clips/sources")

    tokens = _parse_hw_list("tokens", Token.from_dict)
    revisions = _parse_hw_list("revisions", TokenRevision.from_dict)
    observations = _parse_hw_list("observations", Observation.from_dict)
    beats = _parse_hw_list("beats", Beat.from_dict)
    decisions = _parse_hw_list("decisions", Decision.from_dict)
    display_views = _parse_hw_list("display_views", DisplayNormalizationView.from_dict)

    # Restore graphic/subtitle SpanUses preserved inside stack markers if their source exists.
    existing_span_ids = {su.id for su in span_uses}
    for m_idx, m in enumerate(imported_markers):
        m_meta = m.get("metadata", {})
        hw_m = m_meta.get("hawedit", {}) if isinstance(m_meta, Mapping) else {}
        if isinstance(hw_m, Mapping) and isinstance(hw_m.get("span_use"), Mapping):
            try:
                su = SpanUse.from_dict(hw_m["span_use"])
            except (ValueError, TypeError, KeyError) as exc:
                raise OtioAdapterError(
                    f"Invalid marker[{m_idx}] metadata.hawedit.span_use: {exc}"
                ) from exc
            if su.source_id in sources_by_id and su.id not in existing_span_ids:
                span_uses.append(su)
                existing_span_ids.add(su.id)

    target_profile = hw_root.get("target_profile", {})
    if not isinstance(target_profile, Mapping):
        raise OtioAdapterError("metadata.hawedit.target_profile must be an object")

    try:
        plan = EditorialPlan(
            plan_version=str(hw_root.get("plan_version") or "1.0"),
            sources=tuple(sources_by_id.values()),
            tokens=tokens,
            revisions=revisions,
            observations=observations,
            span_uses=tuple(span_uses),
            beats=beats,
            decisions=decisions,
            target_profile=target_profile,
            constraints_version=str(hw_root.get("constraints_version") or "otio.0.18.1"),
            display_views=display_views,
        )
    except (ValueError, TypeError) as exc:
        raise OtioAdapterError(f"Imported OTIO failed EditorialPlan validation: {exc}") from exc

    return OtioImportResult(
        plan=plan,
        timeline_name=timeline_name,
        loss_declarations=tuple(losses),
        imported_markers=tuple(imported_markers),
    )


def verify_otio_roundtrip(
    plan: EditorialPlan,
    otio_payload: Mapping[str, Any] | str | Path,
    *,
    raise_on_failure: bool = False,
) -> OtioRoundtripReport:
    """Verify OTIO 0.18.1 roundtrip within <= 1 video frame, <= 1 audio sample, and exact hashes."""
    imported = import_otio_json(otio_payload)
    imp_plan = imported.plan
    fps = _resolve_plan_fps(plan)
    sample_rate = _resolve_plan_sample_rate(plan)
    one = RationalSeconds(1, 1)

    issues: list[str] = []
    orig_av = {su.id: su for su in plan.span_uses if su.track in ("video", "audio")}
    imp_av = {su.id: su for su in imp_plan.span_uses if su.track in ("video", "audio")}

    span_count_matched = set(orig_av.keys()) == set(imp_av.keys())
    if not span_count_matched:
        missing = sorted(set(orig_av.keys()) - set(imp_av.keys()))
        extra = sorted(set(imp_av.keys()) - set(orig_av.keys()))
        issues.append(f"SpanUse ID mismatch on OTIO roundtrip: missing={missing}, extra={extra}")

    source_hashes_preserved = True
    max_v_dst_err = RationalSeconds.zero()
    max_v_src_err = RationalSeconds.zero()
    max_a_dst_err = RationalSeconds.zero()
    max_a_src_err = RationalSeconds.zero()

    for span_id, orig_su in sorted(orig_av.items()):
        imp_su = imp_av.get(span_id)
        if imp_su is None:
            continue
        if imp_su.track != orig_su.track or imp_su.source_id != orig_su.source_id:
            issues.append(
                f"SpanUse {span_id!r} track/source changed: "
                f"({orig_su.track}, {orig_su.source_id}) -> ({imp_su.track}, {imp_su.source_id})"
            )
            source_hashes_preserved = False
            continue
        if imp_su.is_repeat != orig_su.is_repeat or imp_su.role != orig_su.role:
            issues.append(
                f"SpanUse {span_id!r} role/is_repeat changed: "
                f"({orig_su.role}, {orig_su.is_repeat}) -> ({imp_su.role}, {imp_su.is_repeat})"
            )

        orig_src = plan.source_by_id(orig_su.source_id)
        imp_src = imp_plan.source_by_id(imp_su.source_id)
        if (
            imp_src.asset_hash != orig_src.asset_hash
            or imp_src.pts_map_hash != orig_src.pts_map_hash
            or imp_src.rights_id != orig_src.rights_id
        ):
            source_hashes_preserved = False
            issues.append(
                f"Source provenance hash drift on {orig_su.source_id!r}: "
                f"asset_hash {orig_src.asset_hash!r} -> {imp_src.asset_hash!r}"
            )

        dst_err_s = max(
            abs(imp_su.dst_range.start - orig_su.dst_range.start),
            abs(imp_su.dst_range.end - orig_su.dst_range.end),
        )
        src_err_s = max(
            abs(imp_su.src_range.start - orig_su.src_range.start),
            abs(imp_su.src_range.end - orig_su.src_range.end),
        )

        if orig_su.track == "video":
            dst_err_f = dst_err_s * fps
            src_err_f = src_err_s * fps
            if dst_err_f > max_v_dst_err:
                max_v_dst_err = dst_err_f
            if src_err_f > max_v_src_err:
                max_v_src_err = src_err_f
            if dst_err_f > one:
                issues.append(
                    f"Video SpanUse {span_id!r} destination drift {dst_err_f.to_float():.4f} "
                    f"frames exceeds <= 1 frame bound"
                )
            if src_err_f > one:
                issues.append(
                    f"Video SpanUse {span_id!r} source drift {src_err_f.to_float():.4f} "
                    f"frames exceeds <= 1 frame bound"
                )
        else:
            dst_err_smp = dst_err_s * sample_rate
            src_err_smp = src_err_s * sample_rate
            if dst_err_smp > max_a_dst_err:
                max_a_dst_err = dst_err_smp
            if src_err_smp > max_a_src_err:
                max_a_src_err = src_err_smp
            if dst_err_smp > one:
                issues.append(
                    f"Audio SpanUse {span_id!r} destination drift {dst_err_smp.to_float():.4f} "
                    f"samples exceeds <= 1 sample bound"
                )
            if src_err_smp > one:
                issues.append(
                    f"Audio SpanUse {span_id!r} source drift {src_err_smp.to_float():.4f} "
                    f"samples exceeds <= 1 sample bound"
                )

    report = OtioRoundtripReport(
        passed=not issues,
        max_video_dst_error_frames=max_v_dst_err.to_float(),
        max_video_src_error_frames=max_v_src_err.to_float(),
        max_audio_dst_error_samples=max_a_dst_err.to_float(),
        max_audio_src_error_samples=max_a_src_err.to_float(),
        source_hashes_preserved=source_hashes_preserved,
        span_count_matched=span_count_matched,
        loss_declarations=imported.loss_declarations,
        issues=tuple(issues),
    )
    if raise_on_failure:
        report.raise_if_failed()
    return report
