"""Immutable EditorialPlan IR, per-occurrence SpanUse mapping, and content-addressed caching."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final, Literal

from hawedit.atomic_fs import reject_duplicate_json_keys
from hawedit.editorial.source import (
    DisplayNormalizationView,
    Observation,
    Source,
    Token,
    TokenRevision,
)
from hawedit.editorial.time import RationalInterval, RationalSeconds

__all__ = [
    "Beat",
    "CacheArtifactKind",
    "Decision",
    "EditorialPlan",
    "SourceOccurrenceMapping",
    "SpanUse",
    "TrackKind",
]

TrackKind = Literal["video", "audio", "graphic", "subtitle"]
_TRACK_KINDS: Final[frozenset[str]] = frozenset({"video", "audio", "graphic", "subtitle"})

CacheArtifactKind = Literal[
    "transcript",
    "editorial_timing",
    "audio_splice",
    "clean_base_video",
    "subtitle_overlay",
    "graphic_overlay",
    "otio_export",
    "final_delivery",
    "qc_report",
]
_CACHE_ARTIFACT_KINDS: Final[frozenset[str]] = frozenset(
    {
        "transcript",
        "editorial_timing",
        "audio_splice",
        "clean_base_video",
        "subtitle_overlay",
        "graphic_overlay",
        "otio_export",
        "final_delivery",
        "qc_report",
    }
)

_TIMING_PROFILE_KEYS: Final[frozenset[str]] = frozenset(
    {"fps", "sample_rate", "timebase", "pts_timebase"}
)
_GEOMETRY_PROFILE_KEYS: Final[frozenset[str]] = frozenset(
    {"width", "height", "aspect_ratio", "platform", "anchor_y", "color_space", "codec"}
)
_STYLE_PROFILE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "style_preset",
        "accent_color",
        "brand_accent_hex",
        "font_family",
        "font_size",
        "theme",
        "subtitle_style",
        "sub_engine",
        "show_hook_banner",
        "show_cards",
        "progress_bar",
        "hook_title_ckb",
        "speaker_name_ckb",
        "speaker_role_ckb",
        "end_card_title_ckb",
        "end_card_subtitle_ckb",
        "end_card_handle",
    }
)
_STYLE_KEY_PREFIXES: Final[tuple[str, ...]] = ("style_", "color_", "font_", "theme_", "visual_")
_EMPTY_METADATA: Final[Mapping[str, Any]] = MappingProxyType({})


def _reject_lone_surrogates(value: str, label: str) -> str:
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
        raise ValueError(f"{label} must not contain lone UTF-16 surrogates")
    return value


def _req_non_empty_str(value: object, label: str, *, single_line: bool = True) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    if "\x00" in value:
        raise ValueError(f"{label} must not contain NUL bytes")
    _reject_lone_surrogates(value, label)
    if single_line and value.splitlines() != [value]:
        raise ValueError(f"{label} must be a single line, got {value!r}")
    return value


def _req_str_tuple(value: object, label: str, *, allow_empty: bool = True) -> tuple[str, ...]:
    if not isinstance(value, tuple):
        raise TypeError(f"{label} must be a tuple[str, ...], got {type(value).__name__}")
    if not allow_empty and not value:
        raise ValueError(f"{label} must be non-empty")
    seen: set[str] = set()
    for idx, item in enumerate(value):
        s = _req_non_empty_str(item, f"{label}[{idx}]")
        if s in seen:
            raise ValueError(f"{label} contains duplicate entry {s!r}")
        seen.add(s)
    return value


def _req_obj(
    data: object,
    label: str,
    required: frozenset[str],
    optional: frozenset[str] = frozenset(),
) -> Mapping[str, Any]:
    if not isinstance(data, Mapping):
        raise ValueError(f"{label} JSON must be an object, got {type(data).__name__}")
    keys = set(data.keys())
    if missing := required - keys:
        raise ValueError(f"{label} missing required field(s): {sorted(missing)}")
    if unknown := keys - (required | optional):
        raise ValueError(f"{label} contains unknown field(s): {sorted(unknown)}")
    return data


def _freeze_json_value(value: Any, label: str) -> Any:
    """Recursively validate and freeze JSON-compatible metadata values."""
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, str):
        return _reject_lone_surrogates(value, label)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{label} float must be finite, got {value!r}")
        return value
    if isinstance(value, RationalSeconds):
        return MappingProxyType(value.to_dict())
    if isinstance(value, RationalInterval):
        return MappingProxyType(
            {
                "start": MappingProxyType(value.start.to_dict()),
                "end": MappingProxyType(value.end.to_dict()),
            }
        )
    if isinstance(value, Mapping):
        frozen_dict: dict[str, Any] = {}
        for k, v in sorted(value.items(), key=lambda pair: str(pair[0])):
            if not isinstance(k, str):
                raise TypeError(f"{label} keys must be strings, got {type(k).__name__}")
            _reject_lone_surrogates(k, f"{label} key")
            frozen_dict[k] = _freeze_json_value(v, f"{label}.{k}")
        return MappingProxyType(frozen_dict)
    if isinstance(value, list | tuple):
        return tuple(_freeze_json_value(item, f"{label}[{i}]") for i, item in enumerate(value))
    raise TypeError(f"{label} contains non-JSON-serializable value of type {type(value).__name__}")


def _thaw_json_value(value: Any) -> Any:
    """Convert recursively frozen metadata back to plain JSON-serializable dicts/lists."""
    if isinstance(value, Mapping):
        return {k: _thaw_json_value(v) for k, v in sorted(value.items())}
    if isinstance(value, tuple):
        return [_thaw_json_value(item) for item in value]
    return value


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Non-standard JSON numeric constant {value!r} is forbidden")


def _canonical_json_str(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_canonical(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json_str(payload).encode("utf-8")).hexdigest()


def _is_style_profile_key(key: str) -> bool:
    return key in _STYLE_PROFILE_KEYS or key.startswith(_STYLE_KEY_PREFIXES)


@dataclass(frozen=True, slots=True)
class SpanUse:
    """Per-occurrence source<->destination timeline mapping supporting repeats & L/J-cuts."""

    id: str
    source_id: str
    src_range: RationalInterval
    dst_range: RationalInterval
    track: TrackKind
    role: str
    is_repeat: bool = False
    metadata: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_METADATA)

    def __post_init__(self) -> None:
        _req_non_empty_str(self.id, "SpanUse.id")
        _req_non_empty_str(self.source_id, "SpanUse.source_id")
        if not isinstance(self.src_range, RationalInterval) or self.src_range.is_empty:
            raise ValueError("SpanUse.src_range must be a non-empty RationalInterval")
        if not isinstance(self.dst_range, RationalInterval) or self.dst_range.is_empty:
            raise ValueError("SpanUse.dst_range must be a non-empty RationalInterval")
        if self.src_range.start.is_negative:
            raise ValueError(
                f"SpanUse {self.id!r} src_range.start ({self.src_range.start}) must be >= 0"
            )
        if self.dst_range.start.is_negative:
            raise ValueError(
                f"SpanUse {self.id!r} dst_range.start ({self.dst_range.start}) must be >= 0"
            )
        if self.track not in _TRACK_KINDS:
            raise ValueError(f"SpanUse.track invalid: {self.track!r}")
        _req_non_empty_str(self.role, "SpanUse.role")
        if type(self.is_repeat) is not bool:
            raise TypeError(f"SpanUse.is_repeat must be bool, got {type(self.is_repeat).__name__}")
        if not isinstance(self.metadata, Mapping):
            raise TypeError("SpanUse.metadata must be a mapping")
        object.__setattr__(self, "metadata", _freeze_json_value(self.metadata, "SpanUse.metadata"))

    @property
    def speed_ratio(self) -> RationalSeconds:
        """Return exact ``src_duration / dst_duration`` (``1/1`` for normal playback speed)."""
        return self.src_range.duration / self.dst_range.duration

    def map_source_time(self, src_time: RationalSeconds) -> RationalSeconds | None:
        """Map an exact source timestamp inside ``[src_range.start, src_range.end]`` to dst time."""
        if not isinstance(src_time, RationalSeconds):
            raise TypeError(f"Expected RationalSeconds, got {type(src_time).__name__}")
        if src_time < self.src_range.start or src_time > self.src_range.end:
            return None
        offset = src_time - self.src_range.start
        if self.src_range.duration == self.dst_range.duration:
            return self.dst_range.start + offset
        return self.dst_range.start + (offset * self.dst_range.duration) / self.src_range.duration

    def map_dest_time(self, dst_time: RationalSeconds) -> RationalSeconds | None:
        """Map an exact destination timestamp inside ``[dst_range.start, dst_range.end]`` to src."""
        if not isinstance(dst_time, RationalSeconds):
            raise TypeError(f"Expected RationalSeconds, got {type(dst_time).__name__}")
        if dst_time < self.dst_range.start or dst_time > self.dst_range.end:
            return None
        offset = dst_time - self.dst_range.start
        if self.src_range.duration == self.dst_range.duration:
            return self.src_range.start + offset
        return self.src_range.start + (offset * self.src_range.duration) / self.dst_range.duration

    def map_source_interval(self, interval: RationalInterval) -> RationalInterval | None:
        """Intersect ``interval`` with ``src_range`` and map it onto destination time."""
        clipped = self.src_range.intersection(interval)
        if clipped is None:
            return None
        dst_s = self.map_source_time(clipped.start)
        dst_e = self.map_source_time(clipped.end)
        assert dst_s is not None and dst_e is not None
        return RationalInterval(dst_s, dst_e)

    def map_dest_interval(self, interval: RationalInterval) -> RationalInterval | None:
        """Intersect ``interval`` with ``dst_range`` and map it back onto source time."""
        clipped = self.dst_range.intersection(interval)
        if clipped is None:
            return None
        src_s = self.map_dest_time(clipped.start)
        src_e = self.map_dest_time(clipped.end)
        assert src_s is not None and src_e is not None
        return RationalInterval(src_s, src_e)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "source_id": self.source_id,
            "src_range": self.src_range.to_dict(),
            "dst_range": self.dst_range.to_dict(),
            "track": self.track,
            "role": self.role,
            "is_repeat": self.is_repeat,
        }
        if self.metadata:
            payload["metadata"] = _thaw_json_value(self.metadata)
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SpanUse:
        obj = _req_obj(
            data,
            "SpanUse",
            frozenset({"id", "source_id", "src_range", "dst_range", "track", "role"}),
            frozenset({"is_repeat", "metadata"}),
        )
        return cls(
            id=obj["id"],
            source_id=obj["source_id"],
            src_range=RationalInterval.from_dict(obj["src_range"]),
            dst_range=RationalInterval.from_dict(obj["dst_range"]),
            track=obj["track"],
            role=obj["role"],
            is_repeat=obj.get("is_repeat", False),
            metadata=obj.get("metadata", {}),
        )


@dataclass(frozen=True, slots=True)
class SourceOccurrenceMapping:
    """One destination timeline occurrence of a queried source interval."""

    span_use_id: str
    source_id: str
    track: TrackKind
    role: str
    is_repeat: bool
    matched_src_range: RationalInterval
    dst_range: RationalInterval


@dataclass(frozen=True, slots=True)
class Beat:
    """Editorial story beat linking delivered speech tokens and required context dependencies."""

    id: str
    purpose: str
    token_ids: tuple[str, ...]
    context_dependencies: tuple[str, ...] = ()
    reviewed_on_screen_context_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _req_non_empty_str(self.id, "Beat.id")
        _req_non_empty_str(self.purpose, "Beat.purpose")
        _req_str_tuple(self.token_ids, "Beat.token_ids", allow_empty=True)
        _req_str_tuple(self.context_dependencies, "Beat.context_dependencies", allow_empty=True)
        _req_str_tuple(
            self.reviewed_on_screen_context_ids,
            "Beat.reviewed_on_screen_context_ids",
            allow_empty=True,
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "purpose": self.purpose,
            "token_ids": list(self.token_ids),
            "context_dependencies": list(self.context_dependencies),
        }
        if self.reviewed_on_screen_context_ids:
            payload["reviewed_on_screen_context_ids"] = list(self.reviewed_on_screen_context_ids)
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Beat:
        obj = _req_obj(
            data,
            "Beat",
            frozenset({"id", "purpose", "token_ids", "context_dependencies"}),
            frozenset({"reviewed_on_screen_context_ids"}),
        )
        raw_toks = obj["token_ids"]
        raw_deps = obj["context_dependencies"]
        raw_rev = obj.get("reviewed_on_screen_context_ids", ())
        if not isinstance(raw_toks, list | tuple):
            raise ValueError("Beat.token_ids must be a list")
        if not isinstance(raw_deps, list | tuple):
            raise ValueError("Beat.context_dependencies must be a list")
        if not isinstance(raw_rev, list | tuple):
            raise ValueError("Beat.reviewed_on_screen_context_ids must be a list")
        return cls(
            id=obj["id"],
            purpose=obj["purpose"],
            token_ids=tuple(raw_toks),
            context_dependencies=tuple(raw_deps),
            reviewed_on_screen_context_ids=tuple(raw_rev),
        )


@dataclass(frozen=True, slots=True)
class Decision:
    """Auditable editorial decision recording chosen arm, alternatives, evidence, propensities."""

    id: str
    actual_choice: str
    permitted_alternatives: tuple[str, ...]
    evidence_ids: tuple[str, ...]
    constraints_version: str
    assignment_probabilities: Mapping[str, float] | None = None

    def __post_init__(self) -> None:
        _req_non_empty_str(self.id, "Decision.id")
        _req_non_empty_str(self.actual_choice, "Decision.actual_choice")
        alts = _req_str_tuple(
            self.permitted_alternatives, "Decision.permitted_alternatives", allow_empty=False
        )
        if self.actual_choice not in alts:
            raise ValueError(
                f"Decision {self.id!r} actual_choice ({self.actual_choice!r}) "
                f"must be in permitted_alternatives {alts!r}"
            )
        _req_str_tuple(self.evidence_ids, "Decision.evidence_ids", allow_empty=True)
        _req_non_empty_str(self.constraints_version, "Decision.constraints_version")
        if self.assignment_probabilities is not None:
            if not isinstance(self.assignment_probabilities, Mapping):
                raise TypeError("Decision.assignment_probabilities must be a mapping or None")
            alt_set = set(alts)
            frozen_probs: dict[str, float] = {}
            total = 0.0
            for arm, raw_p in sorted(self.assignment_probabilities.items()):
                if not isinstance(arm, str) or arm not in alt_set:
                    raise ValueError(
                        f"Decision {self.id!r} propensity arm {arm!r} is not in "
                        f"permitted_alternatives"
                    )
                if isinstance(raw_p, bool) or not isinstance(raw_p, int | float):
                    raise TypeError(f"Decision {self.id!r} propensity for {arm!r} must be numeric")
                p = float(raw_p)
                if not math.isfinite(p) or not (0.0 <= p <= 1.0):
                    raise ValueError(
                        f"Decision {self.id!r} propensity for {arm!r} must be in [0, 1], got {p!r}"
                    )
                frozen_probs[arm] = p
                total += p
            if self.actual_choice not in frozen_probs or frozen_probs[self.actual_choice] <= 0.0:
                raise ValueError(
                    f"Decision {self.id!r} actual_choice ({self.actual_choice!r}) must have "
                    f"positive assignment probability"
                )
            if abs(total - 1.0) > 1e-6:
                raise ValueError(
                    f"Decision {self.id!r} assignment_probabilities must sum to 1.0 "
                    f"(got {total:.8f})"
                )
            object.__setattr__(self, "assignment_probabilities", MappingProxyType(frozen_probs))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "actual_choice": self.actual_choice,
            "permitted_alternatives": list(self.permitted_alternatives),
            "evidence_ids": list(self.evidence_ids),
            "constraints_version": self.constraints_version,
            "assignment_probabilities": (
                dict(self.assignment_probabilities)
                if self.assignment_probabilities is not None
                else None
            ),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Decision:
        obj = _req_obj(
            data,
            "Decision",
            frozenset(
                {
                    "id",
                    "actual_choice",
                    "permitted_alternatives",
                    "evidence_ids",
                    "constraints_version",
                }
            ),
            frozenset({"assignment_probabilities"}),
        )
        raw_alts = obj["permitted_alternatives"]
        raw_ev = obj["evidence_ids"]
        if not isinstance(raw_alts, list | tuple):
            raise ValueError("Decision.permitted_alternatives must be a list")
        if not isinstance(raw_ev, list | tuple):
            raise ValueError("Decision.evidence_ids must be a list")
        return cls(
            id=obj["id"],
            actual_choice=obj["actual_choice"],
            permitted_alternatives=tuple(raw_alts),
            evidence_ids=tuple(raw_ev),
            constraints_version=obj["constraints_version"],
            assignment_probabilities=obj.get("assignment_probabilities"),
        )


def _check_unique_tuple(items: object, item_cls: type[Any], id_attr: str, label: str) -> None:
    if not isinstance(items, tuple):
        raise TypeError(f"{label} must be a tuple[{item_cls.__name__}, ...]")
    seen: set[str] = set()
    for idx, item in enumerate(items):
        if not isinstance(item, item_cls):
            raise TypeError(
                f"{label}[{idx}] must be {item_cls.__name__}, got {type(item).__name__}"
            )
        key = getattr(item, id_attr)
        if key in seen:
            raise ValueError(f"{label} contains duplicate {id_attr} {key!r}")
        seen.add(key)


@dataclass(frozen=True, slots=True)
class EditorialPlan:
    """Immutable, canonically serializable, content-addressed HawEdit vNext Editorial IR."""

    plan_version: str
    sources: tuple[Source, ...]
    tokens: tuple[Token, ...]
    revisions: tuple[TokenRevision, ...]
    observations: tuple[Observation, ...]
    span_uses: tuple[SpanUse, ...]
    beats: tuple[Beat, ...]
    decisions: tuple[Decision, ...]
    target_profile: Mapping[str, Any]
    constraints_version: str
    display_views: tuple[DisplayNormalizationView, ...] = ()
    signature: str | None = None

    def __post_init__(self) -> None:
        _req_non_empty_str(self.plan_version, "EditorialPlan.plan_version")
        _req_non_empty_str(self.constraints_version, "EditorialPlan.constraints_version")
        _check_unique_tuple(self.sources, Source, "stream_id", "EditorialPlan.sources")
        if not self.sources:
            raise ValueError("EditorialPlan.sources must be non-empty")
        _check_unique_tuple(self.tokens, Token, "id", "EditorialPlan.tokens")
        if not isinstance(self.revisions, tuple) or any(
            not isinstance(r, TokenRevision) for r in self.revisions
        ):
            raise TypeError("EditorialPlan.revisions must be a tuple[TokenRevision, ...]")
        _check_unique_tuple(self.observations, Observation, "id", "EditorialPlan.observations")
        _check_unique_tuple(self.span_uses, SpanUse, "id", "EditorialPlan.span_uses")
        _check_unique_tuple(self.beats, Beat, "id", "EditorialPlan.beats")
        _check_unique_tuple(self.decisions, Decision, "id", "EditorialPlan.decisions")
        if not isinstance(self.display_views, tuple) or any(
            not isinstance(v, DisplayNormalizationView) for v in self.display_views
        ):
            raise TypeError(
                "EditorialPlan.display_views must be a tuple[DisplayNormalizationView, ...]"
            )
        if not isinstance(self.target_profile, Mapping):
            raise TypeError("EditorialPlan.target_profile must be a mapping")
        object.__setattr__(
            self,
            "target_profile",
            _freeze_json_value(self.target_profile, "EditorialPlan.target_profile"),
        )
        if self.signature is not None:
            _req_non_empty_str(self.signature, "EditorialPlan.signature")

        source_ids = {s.stream_id for s in self.sources}
        for tok in self.tokens:
            if tok.source_id is not None and tok.source_id not in source_ids:
                raise ValueError(f"Token {tok.id!r} references unknown source_id {tok.source_id!r}")
        for obs in self.observations:
            if obs.source_id is not None and obs.source_id not in source_ids:
                raise ValueError(
                    f"Observation {obs.id!r} references unknown source_id {obs.source_id!r}"
                )
        for su in self.span_uses:
            if su.source_id not in source_ids:
                raise ValueError(f"SpanUse {su.id!r} references unknown source_id {su.source_id!r}")

        token_ids = {t.id for t in self.tokens}
        for beat in self.beats:
            for tid in beat.token_ids:
                if tid not in token_ids:
                    raise ValueError(f"Beat {beat.id!r} references unknown token_id {tid!r}")

        # Validate non-destructive revision chain without mutating canonical base tokens.
        if self.revisions:
            if not self.tokens:
                raise ValueError("EditorialPlan.revisions requires canonical tokens")
            base_versions = {t.transcript_version for t in self.tokens}
            if len(base_versions) != 1:
                raise ValueError(
                    "EditorialPlan.revisions requires all base tokens to share one base version"
                )
            known_versions = set(base_versions)
            for rev in self.revisions:
                if rev.base_version not in known_versions:
                    raise ValueError(
                        f"TokenRevision base_version {rev.base_version!r} not in known versions "
                        f"{sorted(known_versions)}"
                    )
                if rev.new_version in known_versions:
                    raise ValueError(
                        f"TokenRevision new_version {rev.new_version!r} already exists"
                    )
                if missing := set(rev.token_map.keys()) - token_ids:
                    raise ValueError(
                        f"TokenRevision {rev.new_version!r} references unknown token(s): "
                        f"{sorted(missing)}"
                    )
                known_versions.add(rev.new_version)

    def source_by_id(self, source_id: str) -> Source:
        for src in self.sources:
            if src.stream_id == source_id:
                return src
        raise KeyError(f"Unknown source_id: {source_id!r}")

    def token_by_id(self, token_id: str) -> Token:
        for tok in self.tokens:
            if tok.id == token_id:
                return tok
        raise KeyError(f"Unknown token_id: {token_id!r}")

    def effective_tokens(self, version: str | None = None) -> tuple[Token, ...]:
        """Return canonical tokens or a revised versioned projection without mutating base."""
        if not self.tokens:
            return ()
        current = self.tokens
        if version is not None and all(t.transcript_version == version for t in current):
            return current
        if not self.revisions:
            if version is not None:
                raise ValueError(f"Unknown transcript version: {version!r}")
            return current
        by_version: dict[str, tuple[Token, ...]] = {current[0].transcript_version: current}
        latest = current
        for rev in self.revisions:
            base_tokens = by_version[rev.base_version]
            revised = rev.apply(base_tokens)
            by_version[rev.new_version] = revised
            latest = revised
            if version is not None and rev.new_version == version:
                return revised
        if version is not None:
            raise ValueError(f"Unknown transcript version: {version!r}")
        return latest

    def map_source_to_dest_occurrences(
        self,
        source_id: str,
        src_interval: RationalInterval,
        *,
        track: TrackKind | None = None,
    ) -> tuple[SourceOccurrenceMapping, ...]:
        """Return every destination occurrence of ``(source_id, src_interval)`` across the plan."""
        if track is not None and track not in _TRACK_KINDS:
            raise ValueError(f"Invalid track filter: {track!r}")
        if not isinstance(src_interval, RationalInterval):
            raise TypeError("src_interval must be RationalInterval")
        if src_interval.is_empty:
            return ()
        occurrences: list[SourceOccurrenceMapping] = []
        for su in self.span_uses:
            if su.source_id != source_id:
                continue
            if track is not None and su.track != track:
                continue
            matched_src = su.src_range.intersection(src_interval)
            if matched_src is None:
                continue
            dst_mapped = su.map_source_interval(matched_src)
            assert dst_mapped is not None
            occurrences.append(
                SourceOccurrenceMapping(
                    span_use_id=su.id,
                    source_id=su.source_id,
                    track=su.track,
                    role=su.role,
                    is_repeat=su.is_repeat,
                    matched_src_range=matched_src,
                    dst_range=dst_mapped,
                )
            )
        occurrences.sort(key=lambda m: (m.dst_range.start, m.dst_range.end, m.track, m.span_use_id))
        return tuple(occurrences)

    def map_token_to_dest_occurrences(
        self,
        token_id: str,
        *,
        track: TrackKind | None = "audio",
    ) -> tuple[SourceOccurrenceMapping, ...]:
        """Return every destination occurrence of canonical token ``token_id``."""
        tok = self.token_by_id(token_id)
        if tok.source_id is not None:
            return self.map_source_to_dest_occurrences(
                tok.source_id, tok.source_interval, track=track
            )
        occurrences: list[SourceOccurrenceMapping] = []
        for su in self.span_uses:
            if track is not None and su.track != track:
                continue
            matched_src = su.src_range.intersection(tok.source_interval)
            if matched_src is None:
                continue
            dst_mapped = su.map_source_interval(matched_src)
            assert dst_mapped is not None
            occurrences.append(
                SourceOccurrenceMapping(
                    span_use_id=su.id,
                    source_id=su.source_id,
                    track=su.track,
                    role=su.role,
                    is_repeat=su.is_repeat,
                    matched_src_range=matched_src,
                    dst_range=dst_mapped,
                )
            )
        occurrences.sort(key=lambda m: (m.dst_range.start, m.dst_range.end, m.track, m.span_use_id))
        return tuple(occurrences)

    def _unsigned_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "plan_version": self.plan_version,
            "sources": [s.to_dict() for s in self.sources],
            "tokens": [t.to_dict() for t in self.tokens],
            "revisions": [r.to_dict() for r in self.revisions],
            "observations": [o.to_dict() for o in self.observations],
            "span_uses": [su.to_dict() for su in self.span_uses],
            "beats": [b.to_dict() for b in self.beats],
            "decisions": [d.to_dict() for d in self.decisions],
            "target_profile": _thaw_json_value(self.target_profile),
            "constraints_version": self.constraints_version,
        }
        if self.display_views:
            payload["display_views"] = [v.to_dict() for v in self.display_views]
        return payload

    def to_dict(self) -> dict[str, Any]:
        payload = self._unsigned_payload()
        if self.signature is not None:
            payload["signature"] = self.signature
        return payload

    def to_canonical_json(self) -> str:
        """Return deterministic canonical JSON for signing and SHA-256 content addressing."""
        return _canonical_json_str(self._unsigned_payload())

    def plan_digest(self) -> str:
        """Return SHA-256 hex digest of the canonical unsigned EditorialPlan document."""
        return hashlib.sha256(self.to_canonical_json().encode("utf-8")).hexdigest()

    def _partitioned_profile(self) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        thawed: dict[str, Any] = _thaw_json_value(self.target_profile)
        timing: dict[str, Any] = {}
        geometry: dict[str, Any] = {}
        style: dict[str, Any] = {}
        for k, v in thawed.items():
            if k in _TIMING_PROFILE_KEYS:
                timing[k] = v
            elif k in _GEOMETRY_PROFILE_KEYS:
                geometry[k] = v
            elif _is_style_profile_key(k):
                style[k] = v
            else:
                timing[k] = v
                geometry[k] = v
        return timing, geometry, style

    def content_addressed_cache_key(
        self,
        artifact_kind: CacheArtifactKind,
        style_digest: str | None = None,
    ) -> str:
        """Compute a fine-grained SHA-256 cache key isolating timing/claim vs visual style deps."""
        if artifact_kind not in _CACHE_ARTIFACT_KINDS:
            raise ValueError(f"Unsupported cache artifact_kind: {artifact_kind!r}")
        if style_digest is not None:
            _req_non_empty_str(style_digest, "style_digest")

        timing_prof, geom_prof, style_prof = self._partitioned_profile()

        def _timing_span_summary(su: SpanUse) -> dict[str, Any]:
            return {
                "id": su.id,
                "source_id": su.source_id,
                "src_range": su.src_range.to_dict(),
                "dst_range": su.dst_range.to_dict(),
                "track": su.track,
                "role": su.role,
                "is_repeat": su.is_repeat,
            }

        deps: dict[str, Any]
        if artifact_kind == "transcript":
            deps = {
                "sources": [
                    {
                        "asset_hash": s.asset_hash,
                        "stream_id": s.stream_id,
                        "pts_map_hash": s.pts_map_hash,
                    }
                    for s in self.sources
                ],
                "tokens": [t.to_dict() for t in self.tokens],
            }
        elif artifact_kind == "audio_splice":
            audio_spans = [su for su in self.span_uses if su.track == "audio"]
            audio_src_ids = {su.source_id for su in audio_spans}
            deps = {
                "sources": [s.to_dict() for s in self.sources if s.stream_id in audio_src_ids],
                "audio_spans": [su.to_dict() for su in audio_spans],
                "timing_profile": timing_prof,
            }
        elif artifact_kind == "editorial_timing":
            av_spans = [
                _timing_span_summary(su) for su in self.span_uses if su.track in ("video", "audio")
            ]
            deps = {
                "plan_version": self.plan_version,
                "constraints_version": self.constraints_version,
                "sources": [s.to_dict() for s in self.sources],
                "tokens": [t.to_dict() for t in self.tokens],
                "av_spans": av_spans,
                "beats": [b.to_dict() for b in self.beats],
                "timing_profile": timing_prof,
            }
        elif artifact_kind == "clean_base_video":
            av_spans = [su.to_dict() for su in self.span_uses if su.track in ("video", "audio")]
            av_src_ids = {su.source_id for su in self.span_uses if su.track in ("video", "audio")}
            deps = {
                "plan_version": self.plan_version,
                "constraints_version": self.constraints_version,
                "sources": [s.to_dict() for s in self.sources if s.stream_id in av_src_ids],
                "av_spans": av_spans,
                "observations": [o.to_dict() for o in self.observations],
                "decisions": [d.to_dict() for d in self.decisions],
                "timing_profile": timing_prof,
                "geometry_profile": geom_prof,
            }
        elif artifact_kind == "subtitle_overlay":
            sub_audio_spans = [
                su.to_dict() for su in self.span_uses if su.track in ("subtitle", "audio")
            ]
            deps = {
                "tokens": [t.to_dict() for t in self.tokens],
                "revisions": [r.to_dict() for r in self.revisions],
                "display_views": [v.to_dict() for v in self.display_views],
                "spans": sub_audio_spans,
                "beats": [b.to_dict() for b in self.beats],
                "observations": [o.to_dict() for o in self.observations],
                "timing_profile": timing_prof,
                "geometry_profile": geom_prof,
                "style_profile": style_prof,
                "style_digest": style_digest,
            }
        elif artifact_kind == "graphic_overlay":
            gfx_video_spans = [
                su.to_dict() for su in self.span_uses if su.track in ("graphic", "video")
            ]
            deps = {
                "sources": [s.to_dict() for s in self.sources],
                "spans": gfx_video_spans,
                "beats": [b.to_dict() for b in self.beats],
                "observations": [o.to_dict() for o in self.observations],
                "decisions": [d.to_dict() for d in self.decisions],
                "timing_profile": timing_prof,
                "geometry_profile": geom_prof,
                "style_profile": style_prof,
                "style_digest": style_digest,
            }
        elif artifact_kind == "otio_export":
            deps = {
                "plan_version": self.plan_version,
                "constraints_version": self.constraints_version,
                "sources": [s.to_dict() for s in self.sources],
                "tokens": [t.to_dict() for t in self.tokens],
                "revisions": [r.to_dict() for r in self.revisions],
                "observations": [o.to_dict() for o in self.observations],
                "span_uses": [su.to_dict() for su in self.span_uses],
                "beats": [b.to_dict() for b in self.beats],
                "decisions": [d.to_dict() for d in self.decisions],
                "display_views": [v.to_dict() for v in self.display_views],
                "timing_profile": timing_prof,
            }
        else:
            # final_delivery & qc_report depend on both timing/claims and visual style
            deps = {
                "plan_digest": self.plan_digest(),
                "style_digest": style_digest,
            }

        return _sha256_canonical({"artifact_kind": artifact_kind, "deps": deps})

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EditorialPlan:
        obj = _req_obj(
            data,
            "EditorialPlan",
            frozenset(
                {
                    "plan_version",
                    "sources",
                    "tokens",
                    "revisions",
                    "observations",
                    "span_uses",
                    "beats",
                    "decisions",
                    "target_profile",
                    "constraints_version",
                }
            ),
            frozenset({"display_views", "signature"}),
        )

        def _list(field: str) -> list[Any]:
            val = obj[field]
            if not isinstance(val, list | tuple):
                raise ValueError(f"EditorialPlan.{field} must be a list")
            return list(val)

        raw_views = obj.get("display_views", ())
        if not isinstance(raw_views, list | tuple):
            raise ValueError("EditorialPlan.display_views must be a list")

        return cls(
            plan_version=obj["plan_version"],
            sources=tuple(Source.from_dict(x) for x in _list("sources")),
            tokens=tuple(Token.from_dict(x) for x in _list("tokens")),
            revisions=tuple(TokenRevision.from_dict(x) for x in _list("revisions")),
            observations=tuple(Observation.from_dict(x) for x in _list("observations")),
            span_uses=tuple(SpanUse.from_dict(x) for x in _list("span_uses")),
            beats=tuple(Beat.from_dict(x) for x in _list("beats")),
            decisions=tuple(Decision.from_dict(x) for x in _list("decisions")),
            target_profile=obj["target_profile"],
            constraints_version=obj["constraints_version"],
            display_views=tuple(DisplayNormalizationView.from_dict(x) for x in raw_views),
            signature=obj.get("signature"),
        )

    @classmethod
    def from_json(cls, raw: str) -> EditorialPlan:
        if not isinstance(raw, str):
            raise ValueError("EditorialPlan JSON payload must be a string")
        try:
            decoded: object = json.loads(
                raw,
                object_pairs_hook=lambda pairs: reject_duplicate_json_keys(
                    pairs, error_cls=ValueError, label="duplicate JSON key in EditorialPlan"
                ),
                parse_constant=_reject_json_constant,
            )
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid EditorialPlan JSON: {exc.msg}") from exc
        if not isinstance(decoded, Mapping):
            raise ValueError("EditorialPlan JSON root must be an object")
        return cls.from_dict(decoded)
