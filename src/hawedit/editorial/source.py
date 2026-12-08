"""Immutable source provenance, canonical tokens, revisions, display views, and observations."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final, Literal

from hawedit.editorial.time import RationalInterval, StreamTimebase

__all__ = [
    "CoordinateSpace",
    "DisplayNormalizationView",
    "Observation",
    "Source",
    "Token",
    "TokenRevision",
]

CoordinateSpace = Literal["source_norm", "output_norm", "source_px", "output_px", "none"]
_COORDINATE_SPACES: Final[frozenset[str]] = frozenset(
    {"source_norm", "output_norm", "source_px", "output_px", "none"}
)

# Sorani Kurdish reversible orthography mappings (single-char and 2-char sequences).
_SORANI_SINGLE_CHAR_MAP: Final[dict[str, str]] = {
    "\u064a": "\u06cc",  # Arabic Yeh ي -> Kurdish/Farsi Yeh ی
    "\u0649": "\u06cc",  # Alef Maksura ى -> ی
    "\u0643": "\u06a9",  # Arabic Kaf ك -> Kurdish Kaf ک
    "\u06c0": "\u06d5",  # Heh with Yeh above ۀ -> Ae ە
}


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


def _req_prob(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(f"{label} must be a float in [0, 1], got {type(value).__name__}")
    out = float(value)
    if not math.isfinite(out) or not (0.0 <= out <= 1.0):
        raise ValueError(f"{label} must be finite in [0.0, 1.0], got {value!r}")
    return out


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


@dataclass(frozen=True, slots=True)
class Source:
    """Immutable provenance and rights record for one source media stream."""

    asset_hash: str
    stream_id: str
    pts_map_hash: str
    rights_id: str
    uri: str | None = None
    timebase: StreamTimebase | None = None

    def __post_init__(self) -> None:
        _req_non_empty_str(self.asset_hash, "Source.asset_hash")
        _req_non_empty_str(self.stream_id, "Source.stream_id")
        _req_non_empty_str(self.pts_map_hash, "Source.pts_map_hash")
        _req_non_empty_str(self.rights_id, "Source.rights_id")
        if self.uri is not None:
            _req_non_empty_str(self.uri, "Source.uri")
        if self.timebase is not None:
            if not isinstance(self.timebase, StreamTimebase):
                raise TypeError("Source.timebase must be StreamTimebase or None")
            if self.timebase.stream_id != self.stream_id:
                raise ValueError(
                    f"Source.timebase.stream_id ({self.timebase.stream_id!r}) "
                    f"must match Source.stream_id ({self.stream_id!r})"
                )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "asset_hash": self.asset_hash,
            "stream_id": self.stream_id,
            "pts_map_hash": self.pts_map_hash,
            "rights_id": self.rights_id,
        }
        if self.uri is not None:
            payload["uri"] = self.uri
        if self.timebase is not None:
            payload["timebase"] = self.timebase.to_dict()
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Source:
        obj = _req_obj(
            data,
            "Source",
            frozenset({"asset_hash", "stream_id", "pts_map_hash", "rights_id"}),
            frozenset({"uri", "timebase"}),
        )
        raw_tb = obj.get("timebase")
        return cls(
            asset_hash=obj["asset_hash"],
            stream_id=obj["stream_id"],
            pts_map_hash=obj["pts_map_hash"],
            rights_id=obj["rights_id"],
            uri=obj.get("uri"),
            timebase=StreamTimebase.from_dict(raw_tb) if raw_tb is not None else None,
        )


@dataclass(frozen=True, slots=True)
class Token:
    """Immutable timed speech token grounded on canonical source time (Invariant #1)."""

    id: str
    transcript_version: str
    text: str
    speaker: str | None
    source_interval: RationalInterval
    confidence: float = 1.0
    source_id: str | None = None

    def __post_init__(self) -> None:
        _req_non_empty_str(self.id, "Token.id")
        _req_non_empty_str(self.transcript_version, "Token.transcript_version")
        _req_non_empty_str(self.text, "Token.text", single_line=True)
        if self.speaker is not None:
            _req_non_empty_str(self.speaker, "Token.speaker")
        if not isinstance(self.source_interval, RationalInterval):
            raise TypeError("Token.source_interval must be RationalInterval")
        if self.source_interval.is_empty:
            raise ValueError(
                f"Token {self.id!r} source_interval must be non-empty "
                f"({self.source_interval.start} == {self.source_interval.end})"
            )
        if self.source_interval.start.is_negative:
            raise ValueError(
                f"Token {self.id!r} source_interval.start "
                f"({self.source_interval.start}) must be >= 0"
            )
        object.__setattr__(self, "confidence", _req_prob(self.confidence, "Token.confidence"))
        if self.source_id is not None:
            _req_non_empty_str(self.source_id, "Token.source_id")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "transcript_version": self.transcript_version,
            "text": self.text,
            "speaker": self.speaker,
            "source_interval": self.source_interval.to_dict(),
            "confidence": self.confidence,
        }
        if self.source_id is not None:
            payload["source_id"] = self.source_id
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Token:
        obj = _req_obj(
            data,
            "Token",
            frozenset({"id", "transcript_version", "text", "speaker", "source_interval"}),
            frozenset({"confidence", "source_id"}),
        )
        return cls(
            id=obj["id"],
            transcript_version=obj["transcript_version"],
            text=obj["text"],
            speaker=obj["speaker"],
            source_interval=RationalInterval.from_dict(obj["source_interval"]),
            confidence=obj.get("confidence", 1.0),
            source_id=obj.get("source_id"),
        )


@dataclass(frozen=True, slots=True)
class TokenRevision:
    """Explicit non-destructive revision creating a new transcript version without mutating base."""

    base_version: str
    new_version: str
    token_map: Mapping[str, str]
    author: str
    reason: str

    def __post_init__(self) -> None:
        _req_non_empty_str(self.base_version, "TokenRevision.base_version")
        _req_non_empty_str(self.new_version, "TokenRevision.new_version")
        if self.new_version == self.base_version:
            raise ValueError(
                f"TokenRevision.new_version ({self.new_version!r}) must differ from "
                f"base_version ({self.base_version!r}) to preserve Invariant #1"
            )
        _req_non_empty_str(self.author, "TokenRevision.author")
        _req_non_empty_str(self.reason, "TokenRevision.reason", single_line=False)
        if not isinstance(self.token_map, Mapping) or not self.token_map:
            raise ValueError(
                "TokenRevision.token_map must be a non-empty mapping of token_id->text"
            )
        frozen_map: dict[str, str] = {}
        for tok_id, new_text in sorted(self.token_map.items()):
            _req_non_empty_str(tok_id, "TokenRevision.token_map key")
            _req_non_empty_str(new_text, f"TokenRevision.token_map[{tok_id!r}]", single_line=True)
            frozen_map[tok_id] = new_text
        object.__setattr__(self, "token_map", MappingProxyType(frozen_map))

    def apply(self, tokens: Sequence[Token]) -> tuple[Token, ...]:
        """Return a new versioned token tuple; base ``Token`` objects are never mutated."""
        if not tokens:
            raise ValueError("Cannot apply TokenRevision to an empty token sequence")
        known_ids: set[str] = set()
        for tok in tokens:
            if not isinstance(tok, Token):
                raise TypeError(f"Expected Token, got {type(tok).__name__}")
            if tok.transcript_version != self.base_version:
                raise ValueError(
                    f"Token {tok.id!r} has version {tok.transcript_version!r}, "
                    f"expected base_version {self.base_version!r}"
                )
            known_ids.add(tok.id)
        if missing := set(self.token_map.keys()) - known_ids:
            raise ValueError(f"TokenRevision references unknown token ID(s): {sorted(missing)}")
        return tuple(
            Token(
                id=tok.id,
                transcript_version=self.new_version,
                text=self.token_map.get(tok.id, tok.text),
                speaker=tok.speaker,
                source_interval=tok.source_interval,
                confidence=tok.confidence,
                source_id=tok.source_id,
            )
            for tok in tokens
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_version": self.base_version,
            "new_version": self.new_version,
            "token_map": dict(self.token_map),
            "author": self.author,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TokenRevision:
        obj = _req_obj(
            data,
            "TokenRevision",
            frozenset({"base_version", "new_version", "token_map", "author", "reason"}),
        )
        return cls(
            base_version=obj["base_version"],
            new_version=obj["new_version"],
            token_map=obj["token_map"],
            author=obj["author"],
            reason=obj["reason"],
        )


@dataclass(frozen=True, slots=True)
class DisplayNormalizationView:
    """Reversible projection between immutable ``canonical_text`` and ``display_text``.

    ``char_map[d_idx] = (canon_start, canon_end)`` maps each character in ``display_text`` back
    to the exact half-open slice ``canonical_text[canon_start:canon_end]`` that produced it.
    """

    canonical_text: str
    display_text: str
    char_map: tuple[tuple[int, int], ...]

    def __post_init__(self) -> None:
        if not isinstance(self.canonical_text, str):
            raise TypeError("DisplayNormalizationView.canonical_text must be a str")
        if not isinstance(self.display_text, str):
            raise TypeError("DisplayNormalizationView.display_text must be a str")
        _reject_lone_surrogates(self.canonical_text, "DisplayNormalizationView.canonical_text")
        _reject_lone_surrogates(self.display_text, "DisplayNormalizationView.display_text")
        if not isinstance(self.char_map, tuple):
            raise TypeError("DisplayNormalizationView.char_map must be a tuple of (start, end)")
        if len(self.char_map) != len(self.display_text):
            raise ValueError(
                f"DisplayNormalizationView.char_map length ({len(self.char_map)}) "
                f"must equal len(display_text) ({len(self.display_text)})"
            )
        canon_len = len(self.canonical_text)
        prev_start = 0
        prev_end = 0
        for idx, pair in enumerate(self.char_map):
            if not isinstance(pair, tuple) or len(pair) != 2:
                raise ValueError(f"char_map[{idx}] must be a (canon_start, canon_end) 2-tuple")
            c0, c1 = pair
            if (
                isinstance(c0, bool)
                or not isinstance(c0, int)
                or isinstance(c1, bool)
                or not isinstance(c1, int)
            ):
                raise TypeError(f"char_map[{idx}] bounds must be ints, got {pair!r}")
            if not (0 <= c0 <= c1 <= canon_len):
                raise ValueError(
                    f"char_map[{idx}] slice ({c0}, {c1}) out of bounds for "
                    f"canonical_text length {canon_len}"
                )
            if idx > 0 and (c0 < prev_start or c1 < prev_end):
                raise ValueError(
                    f"char_map must be monotonically non-decreasing: "
                    f"index {idx} ({c0}, {c1}) precedes ({prev_start}, {prev_end})"
                )
            prev_start, prev_end = c0, c1

    @classmethod
    def identity(cls, canonical_text: str) -> DisplayNormalizationView:
        return cls(
            canonical_text=canonical_text,
            display_text=canonical_text,
            char_map=tuple((i, i + 1) for i in range(len(canonical_text))),
        )

    @classmethod
    def from_sorani_canonical(cls, canonical_text: str) -> DisplayNormalizationView:
        """Build a reversible Sorani Kurdish display view without mutating ``canonical_text``."""
        if not isinstance(canonical_text, str):
            raise TypeError("canonical_text must be a str")
        out_chars: list[str] = []
        mapping: list[tuple[int, int]] = []
        idx = 0
        n = len(canonical_text)
        while idx < n:
            ch = canonical_text[idx]
            # Sorani Ae: Arabic Heh + ZWNJ (ه + \u200c) -> ە (2 canonical chars -> 1 display char)
            if ch == "\u0647" and idx + 1 < n and canonical_text[idx + 1] == "\u200c":
                out_chars.append("\u06d5")
                mapping.append((idx, idx + 2))
                idx += 2
                continue
            mapped = _SORANI_SINGLE_CHAR_MAP.get(ch, ch)
            out_chars.append(mapped)
            mapping.append((idx, idx + 1))
            idx += 1
        return cls(
            canonical_text=canonical_text,
            display_text="".join(out_chars),
            char_map=tuple(mapping),
        )

    def map_display_span_to_canonical(self, d_start: int, d_end: int) -> tuple[int, int]:
        """Map display slice ``[d_start, d_end)`` back to canonical slice ``[c_start, c_end)``."""
        if (
            isinstance(d_start, bool)
            or not isinstance(d_start, int)
            or isinstance(d_end, bool)
            or not isinstance(d_end, int)
        ):
            raise TypeError("Display span indices must be ints")
        if not (0 <= d_start <= d_end <= len(self.display_text)):
            raise ValueError(
                f"Display span [{d_start}, {d_end}) out of bounds "
                f"for length {len(self.display_text)}"
            )
        if d_start == d_end:
            if d_start == 0:
                return (0, 0)
            pos = self.char_map[d_start - 1][1]
            return (pos, pos)
        c_start = self.char_map[d_start][0]
        c_end = self.char_map[d_end - 1][1]
        return (c_start, c_end)

    def canonical_substring_for_display_span(self, d_start: int, d_end: int) -> str:
        c0, c1 = self.map_display_span_to_canonical(d_start, d_end)
        return self.canonical_text[c0:c1]

    def map_canonical_span_to_display(self, c_start: int, c_end: int) -> tuple[int, int]:
        """Map canonical slice ``[c_start, c_end)`` to the minimal covering display slice."""
        if (
            isinstance(c_start, bool)
            or not isinstance(c_start, int)
            or isinstance(c_end, bool)
            or not isinstance(c_end, int)
        ):
            raise TypeError("Canonical span indices must be ints")
        if not (0 <= c_start <= c_end <= len(self.canonical_text)):
            raise ValueError(
                f"Canonical span [{c_start}, {c_end}) out of bounds for length "
                f"{len(self.canonical_text)}"
            )
        if c_start == c_end:
            for d_idx, (m0, _m1) in enumerate(self.char_map):
                if m0 >= c_start:
                    return (d_idx, d_idx)
            end = len(self.display_text)
            return (end, end)
        matched = [
            d_idx for d_idx, (m0, m1) in enumerate(self.char_map) if m1 > c_start and m0 < c_end
        ]
        if not matched:
            raise ValueError(
                f"Canonical span [{c_start}, {c_end}) has no representation in display_text"
            )
        return (matched[0], matched[-1] + 1)

    def to_dict(self) -> dict[str, Any]:
        return {
            "canonical_text": self.canonical_text,
            "display_text": self.display_text,
            "char_map": [[a, b] for a, b in self.char_map],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DisplayNormalizationView:
        obj = _req_obj(
            data,
            "DisplayNormalizationView",
            frozenset({"canonical_text", "display_text", "char_map"}),
        )
        raw_map = obj["char_map"]
        if not isinstance(raw_map, list | tuple):
            raise ValueError("DisplayNormalizationView.char_map must be a list")
        pairs: list[tuple[int, int]] = []
        for idx, item in enumerate(raw_map):
            if not isinstance(item, list | tuple) or len(item) != 2:
                raise ValueError(f"DisplayNormalizationView.char_map[{idx}] must have 2 elements")
            pairs.append((item[0], item[1]))
        return cls(
            canonical_text=obj["canonical_text"],
            display_text=obj["display_text"],
            char_map=tuple(pairs),
        )


@dataclass(frozen=True, slots=True)
class Observation:
    """Immutable multimodal evidence observation anchored in exact rational time and space."""

    id: str
    kind: str
    interval: RationalInterval
    polygon: tuple[tuple[float, float], ...]
    coordinate_space: CoordinateSpace
    confidence: float
    model_digest: str
    source_id: str | None = None
    track_id: str | None = None

    def __post_init__(self) -> None:
        _req_non_empty_str(self.id, "Observation.id")
        _req_non_empty_str(self.kind, "Observation.kind")
        if not isinstance(self.interval, RationalInterval):
            raise TypeError("Observation.interval must be RationalInterval")
        if self.interval.is_empty:
            raise ValueError(f"Observation {self.id!r} interval must be non-empty")
        if self.coordinate_space not in _COORDINATE_SPACES:
            raise ValueError(f"Observation.coordinate_space invalid: {self.coordinate_space!r}")
        if not isinstance(self.polygon, tuple):
            raise TypeError("Observation.polygon must be a tuple of (x, y) pairs")
        if self.coordinate_space == "none":
            if self.polygon:
                raise ValueError("Observation with coordinate_space='none' must have empty polygon")
        elif self.polygon and len(self.polygon) < 3:
            raise ValueError(
                f"Observation {self.id!r} polygon must be empty or have >= 3 vertices, "
                f"got {len(self.polygon)}"
            )
        cleaned_poly: list[tuple[float, float]] = []
        for idx, pt in enumerate(self.polygon):
            if not isinstance(pt, tuple) or len(pt) != 2:
                raise ValueError(f"Observation.polygon[{idx}] must be an (x, y) 2-tuple")
            x_raw, y_raw = pt
            if (
                isinstance(x_raw, bool)
                or not isinstance(x_raw, int | float)
                or isinstance(y_raw, bool)
                or not isinstance(y_raw, int | float)
            ):
                raise TypeError(f"Observation.polygon[{idx}] coordinates must be numeric")
            x, y = float(x_raw), float(y_raw)
            if not (math.isfinite(x) and math.isfinite(y)):
                raise ValueError(f"Observation.polygon[{idx}] coordinates must be finite")
            if self.coordinate_space in ("source_norm", "output_norm"):
                if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
                    raise ValueError(
                        f"Normalized Observation.polygon[{idx}] ({x}, {y}) outside [0.0, 1.0]"
                    )
            elif x < 0.0 or y < 0.0:
                raise ValueError(
                    f"Pixel Observation.polygon[{idx}] ({x}, {y}) must be non-negative"
                )
            cleaned_poly.append((x, y))
        object.__setattr__(self, "polygon", tuple(cleaned_poly))
        object.__setattr__(self, "confidence", _req_prob(self.confidence, "Observation.confidence"))
        _req_non_empty_str(self.model_digest, "Observation.model_digest")
        if self.source_id is not None:
            _req_non_empty_str(self.source_id, "Observation.source_id")
        if self.track_id is not None:
            _req_non_empty_str(self.track_id, "Observation.track_id")

    @classmethod
    def from_box(
        cls,
        *,
        id: str,
        kind: str,
        interval: RationalInterval,
        box: tuple[float, float, float, float],
        coordinate_space: CoordinateSpace,
        confidence: float,
        model_digest: str,
        source_id: str | None = None,
        track_id: str | None = None,
    ) -> Observation:
        x0, y0, x1, y1 = box
        if x1 <= x0 or y1 <= y0:
            raise ValueError(f"Observation box must have positive area, got {box!r}")
        polygon = ((x0, y0), (x1, y0), (x1, y1), (x0, y1))
        return cls(
            id=id,
            kind=kind,
            interval=interval,
            polygon=polygon,
            coordinate_space=coordinate_space,
            confidence=confidence,
            model_digest=model_digest,
            source_id=source_id,
            track_id=track_id,
        )

    def bounding_box(self) -> tuple[float, float, float, float] | None:
        if not self.polygon:
            return None
        xs = [p[0] for p in self.polygon]
        ys = [p[1] for p in self.polygon]
        return (min(xs), min(ys), max(xs), max(ys))

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "kind": self.kind,
            "interval": self.interval.to_dict(),
            "polygon": [[x, y] for x, y in self.polygon],
            "coordinate_space": self.coordinate_space,
            "confidence": self.confidence,
            "model_digest": self.model_digest,
        }
        if self.source_id is not None:
            payload["source_id"] = self.source_id
        if self.track_id is not None:
            payload["track_id"] = self.track_id
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Observation:
        obj = _req_obj(
            data,
            "Observation",
            frozenset(
                {
                    "id",
                    "kind",
                    "interval",
                    "polygon",
                    "coordinate_space",
                    "confidence",
                    "model_digest",
                }
            ),
            frozenset({"source_id", "track_id"}),
        )
        raw_poly = obj["polygon"]
        if not isinstance(raw_poly, list | tuple):
            raise ValueError("Observation.polygon must be a list")
        poly_pts: list[tuple[float, float]] = []
        for idx, pt in enumerate(raw_poly):
            if not isinstance(pt, list | tuple) or len(pt) != 2:
                raise ValueError(f"Observation.polygon[{idx}] must have 2 elements")
            poly_pts.append((pt[0], pt[1]))
        return cls(
            id=obj["id"],
            kind=obj["kind"],
            interval=RationalInterval.from_dict(obj["interval"]),
            polygon=tuple(poly_pts),
            coordinate_space=obj["coordinate_space"],
            confidence=obj["confidence"],
            model_digest=obj["model_digest"],
            source_id=obj.get("source_id"),
            track_id=obj.get("track_id"),
        )
