"""Exact rational media time, intervals, and drift-free discrete boundary mapping."""

from __future__ import annotations

import hashlib
import json
import math
from bisect import bisect_left
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Final, Literal

__all__ = [
    "DiscreteBoundaryMap",
    "RationalInterval",
    "RationalSeconds",
    "RoundingMode",
    "StreamTimebase",
    "map_intervals_to_frames",
    "map_intervals_to_samples",
    "map_rational_endpoints_to_frames",
    "map_rational_endpoints_to_samples",
]

RoundingMode = Literal["nearest_even", "floor", "ceil", "half_up"]
_ROUNDING_MODES: Final[frozenset[str]] = frozenset({"nearest_even", "floor", "ceil", "half_up"})


def _require_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{label} must be an int, got {type(value).__name__}")
    return value


def _require_non_empty_str(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    if "\x00" in value:
        raise ValueError(f"{label} must not contain NUL bytes")
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
        raise ValueError(f"{label} must not contain lone UTF-16 surrogates")
    if value.splitlines() != [value]:
        raise ValueError(f"{label} must be a single line")
    return value


def _require_positive_rate(rate: RationalSeconds | int) -> RationalSeconds | int:
    if isinstance(rate, RationalSeconds):
        if not rate.is_positive:
            raise ValueError(f"rate must be positive, got {rate}")
        return rate
    if isinstance(rate, bool) or not isinstance(rate, int):
        raise TypeError(f"rate must be RationalSeconds or int, got {type(rate).__name__}")
    if rate <= 0:
        raise ValueError(f"rate must be positive, got {rate}")
    return rate


def _round_fraction(num: int, den: int, rounding: RoundingMode) -> int:
    """Round signed rational ``num / den`` (``den > 0``) to an exact integer without floats."""
    if rounding not in _ROUNDING_MODES:
        raise ValueError(f"Unsupported rounding mode: {rounding!r}")
    if rounding == "nearest_even":
        return round(Fraction(num, den))
    if rounding == "floor":
        return num // den
    if rounding == "ceil":
        return -(-num // den)
    # half_up: exact floor(num / den + 1/2)
    return (2 * num + den) // (2 * den)


@dataclass(frozen=True, slots=True)
class RationalSeconds:
    """Exact signed rational time in seconds, canonically reduced with positive denominator.

    Floating-point conversion is intentionally excluded from implicit coercions (no ``__float__``)
    and exposed solely through explicit display/boundary helpers so internal editorial arithmetic
    never suffers binary-float rounding drift.
    """

    num: int
    den: int = 1

    def __post_init__(self) -> None:
        num = _require_int(self.num, "RationalSeconds.num")
        den = _require_int(self.den, "RationalSeconds.den")
        if den == 0:
            raise ValueError("RationalSeconds.den must be non-zero")
        if den < 0:
            num = -num
            den = -den
        if num == 0:
            den = 1
        else:
            divisor = math.gcd(abs(num), den)
            num //= divisor
            den //= divisor
        object.__setattr__(self, "num", num)
        object.__setattr__(self, "den", den)

    @classmethod
    def zero(cls) -> RationalSeconds:
        return cls(0, 1)

    @classmethod
    def from_fraction(cls, value: Fraction) -> RationalSeconds:
        if not isinstance(value, Fraction):
            raise TypeError(f"Expected Fraction, got {type(value).__name__}")
        return cls(value.numerator, value.denominator)

    @classmethod
    def from_ms(cls, ms: int) -> RationalSeconds:
        return cls(_require_int(ms, "ms"), 1_000)

    @classmethod
    def from_samples(cls, samples: int, sample_rate: int) -> RationalSeconds:
        s = _require_int(samples, "samples")
        sr = _require_int(sample_rate, "sample_rate")
        if sr <= 0:
            raise ValueError(f"sample_rate must be positive, got {sr}")
        return cls(s, sr)

    @classmethod
    def from_frames(cls, frames: int, fps: RationalSeconds) -> RationalSeconds:
        f = _require_int(frames, "frames")
        if not isinstance(fps, RationalSeconds):
            raise TypeError(f"fps must be RationalSeconds, got {type(fps).__name__}")
        if fps.num <= 0:
            raise ValueError(f"fps must be positive, got {fps}")
        return cls(f * fps.den, fps.num)

    @classmethod
    def from_string(cls, raw: str) -> RationalSeconds:
        text = _require_non_empty_str(raw, "RationalSeconds string").strip()
        if "/" in text:
            parts = text.split("/")
            if len(parts) != 2:
                raise ValueError(f"Invalid rational string: {raw!r}")
            try:
                num = int(parts[0].strip())
                den = int(parts[1].strip())
            except ValueError as exc:
                raise ValueError(f"Invalid rational string: {raw!r}") from exc
            return cls(num, den)
        try:
            num = int(text)
        except ValueError as exc:
            raise ValueError(f"Invalid rational string: {raw!r}") from exc
        return cls(num, 1)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RationalSeconds:
        if not isinstance(data, Mapping):
            raise ValueError(f"RationalSeconds JSON must be an object, got {type(data).__name__}")
        keys = set(data.keys())
        if keys != {"num", "den"}:
            raise ValueError(
                f"RationalSeconds JSON keys must be ['den', 'num'], got {sorted(keys)}"
            )
        return cls(data["num"], data["den"])

    @property
    def is_zero(self) -> bool:
        return self.num == 0

    @property
    def is_negative(self) -> bool:
        return self.num < 0

    @property
    def is_positive(self) -> bool:
        return self.num > 0

    def to_fraction(self) -> Fraction:
        return Fraction(self.num, self.den)

    def to_float(self) -> float:
        """Explicit display/boundary float conversion (never used for core arithmetic)."""
        return self.num / self.den

    def to_ms_rounded(self, *, rounding: RoundingMode = "nearest_even") -> int:
        """Explicit millisecond boundary rounding using exact rational arithmetic."""
        return _round_fraction(self.num * 1_000, self.den, rounding)

    def to_ticks_exact(self, rate: RationalSeconds | int) -> int:
        """Return exact integer ticks at ``rate`` ticks/sec, or fail if non-integral."""
        pos_rate = _require_positive_rate(rate)
        scaled = self * pos_rate
        if scaled.den != 1:
            raise ValueError(f"{self} s is not an exact integer number of ticks at rate {rate}")
        return scaled.num

    def to_ticks_rounded(
        self,
        rate: RationalSeconds | int,
        *,
        rounding: RoundingMode = "nearest_even",
    ) -> int:
        """Round ``self * rate`` to an integer tick count using exact integer arithmetic."""
        pos_rate = _require_positive_rate(rate)
        scaled = self * pos_rate
        return _round_fraction(scaled.num, scaled.den, rounding)

    def format_display(self, *, decimals: int = 6) -> str:
        d = _require_int(decimals, "decimals")
        if d < 0:
            raise ValueError(f"decimals must be >= 0, got {d}")
        return f"{self.to_float():.{d}f}s"

    def to_compact_str(self) -> str:
        return f"{self.num}/{self.den}"

    def to_dict(self) -> dict[str, int]:
        return {"num": self.num, "den": self.den}

    def __str__(self) -> str:
        return f"{self.num}/{self.den}"

    def __neg__(self) -> RationalSeconds:
        return RationalSeconds(-self.num, self.den)

    def __pos__(self) -> RationalSeconds:
        return self

    def __abs__(self) -> RationalSeconds:
        return RationalSeconds(abs(self.num), self.den)

    def __add__(self, other: RationalSeconds) -> RationalSeconds:
        if isinstance(other, RationalSeconds):
            return RationalSeconds(
                self.num * other.den + other.num * self.den,
                self.den * other.den,
            )
        return NotImplemented

    def __sub__(self, other: RationalSeconds) -> RationalSeconds:
        if isinstance(other, RationalSeconds):
            return RationalSeconds(
                self.num * other.den - other.num * self.den,
                self.den * other.den,
            )
        return NotImplemented

    def __mul__(self, other: RationalSeconds | int) -> RationalSeconds:
        if isinstance(other, RationalSeconds):
            return RationalSeconds(self.num * other.num, self.den * other.den)
        if not isinstance(other, bool) and isinstance(other, int):
            return RationalSeconds(self.num * other, self.den)
        return NotImplemented

    def __rmul__(self, other: int) -> RationalSeconds:
        if not isinstance(other, bool) and isinstance(other, int):
            return RationalSeconds(other * self.num, self.den)
        return NotImplemented

    def __truediv__(self, other: RationalSeconds | int) -> RationalSeconds:
        if isinstance(other, RationalSeconds):
            if other.num == 0:
                raise ZeroDivisionError("Division by zero RationalSeconds")
            return RationalSeconds(self.num * other.den, self.den * other.num)
        if not isinstance(other, bool) and isinstance(other, int):
            if other == 0:
                raise ZeroDivisionError("Division by zero")
            return RationalSeconds(self.num, self.den * other)
        return NotImplemented

    def __lt__(self, other: RationalSeconds) -> bool:
        if isinstance(other, RationalSeconds):
            return self.num * other.den < other.num * self.den
        return NotImplemented

    def __le__(self, other: RationalSeconds) -> bool:
        if isinstance(other, RationalSeconds):
            return self.num * other.den <= other.num * self.den
        return NotImplemented

    def __gt__(self, other: RationalSeconds) -> bool:
        if isinstance(other, RationalSeconds):
            return self.num * other.den > other.num * self.den
        return NotImplemented

    def __ge__(self, other: RationalSeconds) -> bool:
        if isinstance(other, RationalSeconds):
            return self.num * other.den >= other.num * self.den
        return NotImplemented


@dataclass(frozen=True, slots=True)
class RationalInterval:
    """Half-open exact rational time interval ``[start, end)`` with ``end >= start``."""

    start: RationalSeconds
    end: RationalSeconds

    def __post_init__(self) -> None:
        if not isinstance(self.start, RationalSeconds):
            raise TypeError(
                f"RationalInterval.start must be RationalSeconds, got {type(self.start).__name__}"
            )
        if not isinstance(self.end, RationalSeconds):
            raise TypeError(
                f"RationalInterval.end must be RationalSeconds, got {type(self.end).__name__}"
            )
        if self.end < self.start:
            raise ValueError(f"RationalInterval end ({self.end}) must be >= start ({self.start})")

    @classmethod
    def from_ms(cls, start_ms: int, end_ms: int) -> RationalInterval:
        return cls(RationalSeconds.from_ms(start_ms), RationalSeconds.from_ms(end_ms))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RationalInterval:
        if not isinstance(data, Mapping):
            raise ValueError(f"RationalInterval JSON must be an object, got {type(data).__name__}")
        keys = set(data.keys())
        if keys != {"start", "end"}:
            raise ValueError(
                f"RationalInterval JSON keys must be ['end', 'start'], got {sorted(keys)}"
            )
        return cls(
            start=RationalSeconds.from_dict(data["start"]),
            end=RationalSeconds.from_dict(data["end"]),
        )

    @property
    def duration(self) -> RationalSeconds:
        return self.end - self.start

    @property
    def is_empty(self) -> bool:
        return self.start == self.end

    def contains(self, point: RationalSeconds) -> bool:
        if not isinstance(point, RationalSeconds):
            raise TypeError(f"Expected RationalSeconds, got {type(point).__name__}")
        return self.start <= point < self.end

    def contains_interval(self, other: RationalInterval) -> bool:
        if not isinstance(other, RationalInterval):
            raise TypeError(f"Expected RationalInterval, got {type(other).__name__}")
        return self.start <= other.start and other.end <= self.end

    def overlaps(self, other: RationalInterval) -> bool:
        if not isinstance(other, RationalInterval):
            raise TypeError(f"Expected RationalInterval, got {type(other).__name__}")
        return (
            not self.is_empty
            and not other.is_empty
            and self.start < other.end
            and other.start < self.end
        )

    def intersection(self, other: RationalInterval) -> RationalInterval | None:
        if not isinstance(other, RationalInterval):
            raise TypeError(f"Expected RationalInterval, got {type(other).__name__}")
        lo = self.start if self.start >= other.start else other.start
        hi = self.end if self.end <= other.end else other.end
        if hi <= lo:
            return None
        return RationalInterval(lo, hi)

    def overlap_duration(self, other: RationalInterval) -> RationalSeconds:
        inter = self.intersection(other)
        return inter.duration if inter is not None else RationalSeconds.zero()

    def shift(self, delta: RationalSeconds) -> RationalInterval:
        if not isinstance(delta, RationalSeconds):
            raise TypeError(f"Expected RationalSeconds, got {type(delta).__name__}")
        return RationalInterval(self.start + delta, self.end + delta)

    def to_dict(self) -> dict[str, dict[str, int]]:
        return {"start": self.start.to_dict(), "end": self.end.to_dict()}


@dataclass(frozen=True, slots=True)
class StreamTimebase:
    """Explicit container and media clock declaration for one source or output stream."""

    stream_id: str
    pts_timebase: RationalSeconds
    start_pts: RationalSeconds
    cfr_fps: RationalSeconds | None = None
    vfr_pts_ms: tuple[int, ...] | None = None
    sample_rate: int | None = None
    encoder_delay_samples: int = 0

    def __post_init__(self) -> None:
        _require_non_empty_str(self.stream_id, "StreamTimebase.stream_id")
        if not isinstance(self.pts_timebase, RationalSeconds) or not self.pts_timebase.is_positive:
            raise ValueError("StreamTimebase.pts_timebase must be a positive RationalSeconds")
        if not isinstance(self.start_pts, RationalSeconds):
            raise TypeError("StreamTimebase.start_pts must be RationalSeconds")
        if self.cfr_fps is not None and (
            not isinstance(self.cfr_fps, RationalSeconds) or not self.cfr_fps.is_positive
        ):
            raise ValueError("StreamTimebase.cfr_fps must be a positive RationalSeconds or None")
        if self.vfr_pts_ms is not None:
            if not isinstance(self.vfr_pts_ms, tuple) or not self.vfr_pts_ms:
                raise ValueError("StreamTimebase.vfr_pts_ms must be a non-empty tuple of ints")
            prev: int | None = None
            for idx, pts_ms in enumerate(self.vfr_pts_ms):
                val = _require_int(pts_ms, f"StreamTimebase.vfr_pts_ms[{idx}]")
                if prev is not None and val <= prev:
                    raise ValueError(
                        f"StreamTimebase.vfr_pts_ms must be strictly increasing "
                        f"(index {idx}: {val} <= {prev})"
                    )
                prev = val
        if self.cfr_fps is not None and self.vfr_pts_ms is not None:
            raise ValueError(
                "StreamTimebase cannot set both cfr_fps and vfr_pts_ms; declare CFR or VFR cleanly"
            )
        if self.sample_rate is not None:
            sr = _require_int(self.sample_rate, "StreamTimebase.sample_rate")
            if sr <= 0:
                raise ValueError(f"StreamTimebase.sample_rate must be positive, got {sr}")
        delay = _require_int(self.encoder_delay_samples, "StreamTimebase.encoder_delay_samples")
        if delay < 0:
            raise ValueError(f"StreamTimebase.encoder_delay_samples must be >= 0, got {delay}")

    @property
    def is_vfr(self) -> bool:
        return self.vfr_pts_ms is not None

    def pts_map_hash(self) -> str:
        """Return deterministic SHA-256 digest of this stream's clock and PTS table."""
        raw = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "stream_id": self.stream_id,
            "pts_timebase": self.pts_timebase.to_dict(),
            "start_pts": self.start_pts.to_dict(),
            "cfr_fps": self.cfr_fps.to_dict() if self.cfr_fps is not None else None,
            "vfr_pts_ms": list(self.vfr_pts_ms) if self.vfr_pts_ms is not None else None,
            "sample_rate": self.sample_rate,
            "encoder_delay_samples": self.encoder_delay_samples,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> StreamTimebase:
        if not isinstance(data, Mapping):
            raise ValueError(f"StreamTimebase JSON must be an object, got {type(data).__name__}")
        req = frozenset({"stream_id", "pts_timebase", "start_pts"})
        opt = frozenset({"cfr_fps", "vfr_pts_ms", "sample_rate", "encoder_delay_samples"})
        keys = set(data.keys())
        if missing := req - keys:
            raise ValueError(f"StreamTimebase missing required field(s): {sorted(missing)}")
        if unknown := keys - (req | opt):
            raise ValueError(f"StreamTimebase contains unknown field(s): {sorted(unknown)}")
        raw_cfr = data.get("cfr_fps")
        raw_vfr = data.get("vfr_pts_ms")
        vfr_tuple: tuple[int, ...] | None = None
        if raw_vfr is not None:
            if not isinstance(raw_vfr, list | tuple):
                raise ValueError("StreamTimebase.vfr_pts_ms must be a list of ints or null")
            vfr_tuple = tuple(
                _require_int(x, f"StreamTimebase.vfr_pts_ms[{i}]") for i, x in enumerate(raw_vfr)
            )
        return cls(
            stream_id=data["stream_id"],
            pts_timebase=RationalSeconds.from_dict(data["pts_timebase"]),
            start_pts=RationalSeconds.from_dict(data["start_pts"]),
            cfr_fps=RationalSeconds.from_dict(raw_cfr) if raw_cfr is not None else None,
            vfr_pts_ms=vfr_tuple,
            sample_rate=data.get("sample_rate"),
            encoder_delay_samples=data.get("encoder_delay_samples", 0),
        )


@dataclass(frozen=True, slots=True)
class DiscreteBoundaryMap:
    """Mapped absolute discrete endpoints and consecutive zero-drift segment durations."""

    endpoints: tuple[int, ...]
    durations: tuple[int, ...]
    unit: Literal["samples", "frames"]
    stream_id: str | None = None

    def __post_init__(self) -> None:
        if self.unit not in ("samples", "frames"):
            raise ValueError(f"Invalid DiscreteBoundaryMap unit: {self.unit!r}")
        if not isinstance(self.endpoints, tuple):
            raise TypeError(
                f"DiscreteBoundaryMap.endpoints must be a tuple[int, ...], "
                f"got {type(self.endpoints).__name__}"
            )
        if not isinstance(self.durations, tuple):
            raise TypeError(
                f"DiscreteBoundaryMap.durations must be a tuple[int, ...], "
                f"got {type(self.durations).__name__}"
            )
        if self.stream_id is not None:
            _require_non_empty_str(self.stream_id, "DiscreteBoundaryMap.stream_id")
        prev_ep: int | None = None
        for idx, ep in enumerate(self.endpoints):
            ep_val = _require_int(ep, f"DiscreteBoundaryMap.endpoints[{idx}]")
            if prev_ep is not None and ep_val < prev_ep:
                raise ValueError(
                    f"DiscreteBoundaryMap.endpoints must be monotonically non-decreasing "
                    f"(index {idx}: {ep_val} < {prev_ep})"
                )
            prev_ep = ep_val
        expected_len = max(0, len(self.endpoints) - 1)
        if len(self.durations) != expected_len:
            raise ValueError(
                f"DiscreteBoundaryMap durations length ({len(self.durations)}) "
                f"must equal {expected_len}"
            )
        for idx, dur in enumerate(self.durations):
            dur_val = _require_int(dur, f"DiscreteBoundaryMap.durations[{idx}]")
            expected_dur = self.endpoints[idx + 1] - self.endpoints[idx]
            if dur_val != expected_dur:
                raise ValueError(
                    f"DiscreteBoundaryMap.durations[{idx}] ({dur_val}) does not match "
                    f"endpoints[{idx + 1}] - endpoints[{idx}] ({expected_dur})"
                )

    @property
    def total_ticks(self) -> int:
        if len(self.endpoints) < 2:
            return 0
        return self.endpoints[-1] - self.endpoints[0]


def _validate_monotone_endpoints(
    endpoints: Sequence[RationalSeconds],
) -> tuple[RationalSeconds, ...]:
    if not endpoints:
        raise ValueError("endpoints must be non-empty")
    out: list[RationalSeconds] = []
    prev: RationalSeconds | None = None
    for idx, pt in enumerate(endpoints):
        if not isinstance(pt, RationalSeconds):
            raise TypeError(f"endpoints[{idx}] must be RationalSeconds, got {type(pt).__name__}")
        if prev is not None and pt < prev:
            raise ValueError(
                f"endpoints must be monotonically non-decreasing (index {idx}: {pt} < {prev})"
            )
        out.append(pt)
        prev = pt
    return tuple(out)


def _map_single_vfr_endpoint(
    point: RationalSeconds,
    pts_table: Sequence[RationalSeconds],
    tail_end: RationalSeconds | None,
    rounding: RoundingMode,
) -> int:
    """Map one absolute rational timestamp onto an exact VFR PTS table index."""
    if point < pts_table[0]:
        raise ValueError(f"Timestamp {point} precedes VFR PTS table start {pts_table[0]}")
    if tail_end is not None and point > tail_end:
        raise ValueError(f"Timestamp {point} exceeds VFR PTS table end {tail_end}")
    if tail_end is None and point > pts_table[-1]:
        raise ValueError(
            f"Timestamp {point} exceeds single-frame VFR PTS table timestamp {pts_table[-1]}"
        )

    pos = bisect_left(pts_table, point)
    if pos < len(pts_table) and pts_table[pos] == point:
        return pos

    if pos == len(pts_table):
        # Between pts_table[-1] (index N-1) and tail_end (exclusive end index N)
        assert tail_end is not None
        lo_idx, hi_idx = len(pts_table) - 1, len(pts_table)
        lo_t, hi_t = pts_table[-1], tail_end
    else:
        lo_idx, hi_idx = pos - 1, pos
        lo_t, hi_t = pts_table[lo_idx], pts_table[hi_idx]

    if rounding == "floor":
        return lo_idx
    if rounding == "ceil":
        return hi_idx
    dist_lo = point - lo_t
    dist_hi = hi_t - point
    if dist_lo < dist_hi:
        return lo_idx
    if dist_hi < dist_lo:
        return hi_idx
    if rounding == "half_up":
        return hi_idx
    # nearest_even on exact midpoint tie
    return lo_idx if (lo_idx % 2 == 0) else hi_idx


def map_rational_endpoints_to_samples(
    endpoints: Sequence[RationalSeconds],
    *,
    sample_rate: int | None = None,
    timebase: StreamTimebase | None = None,
    include_encoder_delay: bool = True,
    rounding: RoundingMode = "nearest_even",
) -> DiscreteBoundaryMap:
    """Map absolute rational endpoints to integer audio samples with zero cumulative drift.

    Each endpoint is converted independently in exact rational arithmetic relative to
    ``timebase.start_pts`` (default ``0``), and segment durations are taken as consecutive
    differences of the mapped absolute endpoints so non-integer samples-per-frame rates
    (e.g. ``30000/1001`` fps at ``48000`` Hz = ``1601.6`` samples/frame) never accumulate drift.
    """
    pts = _validate_monotone_endpoints(endpoints)
    if rounding not in _ROUNDING_MODES:
        raise ValueError(f"Unsupported rounding mode: {rounding!r}")

    eff_sr: int | None = sample_rate
    origin = RationalSeconds.zero()
    delay = 0
    stream_id: str | None = None

    if timebase is not None:
        if not isinstance(timebase, StreamTimebase):
            raise TypeError(f"timebase must be StreamTimebase, got {type(timebase).__name__}")
        stream_id = timebase.stream_id
        origin = timebase.start_pts
        delay = timebase.encoder_delay_samples if include_encoder_delay else 0
        if timebase.sample_rate is not None:
            if eff_sr is not None and eff_sr != timebase.sample_rate:
                raise ValueError(
                    f"Conflicting sample_rate ({eff_sr}) vs timebase.sample_rate "
                    f"({timebase.sample_rate})"
                )
            eff_sr = timebase.sample_rate

    if eff_sr is None:
        raise ValueError("sample_rate is required (directly or via StreamTimebase.sample_rate)")
    sr = _require_int(eff_sr, "sample_rate")
    if sr <= 0:
        raise ValueError(f"sample_rate must be positive, got {sr}")

    mapped = tuple((pt - origin).to_ticks_rounded(sr, rounding=rounding) + delay for pt in pts)
    durations = tuple(mapped[i + 1] - mapped[i] for i in range(len(mapped) - 1))
    return DiscreteBoundaryMap(
        endpoints=mapped,
        durations=durations,
        unit="samples",
        stream_id=stream_id,
    )


def map_rational_endpoints_to_frames(
    endpoints: Sequence[RationalSeconds],
    *,
    fps: RationalSeconds | None = None,
    timebase: StreamTimebase | None = None,
    rounding: RoundingMode = "nearest_even",
) -> DiscreteBoundaryMap:
    """Map absolute rational endpoints to integer video frame indices with zero cumulative drift.

    Supports both exact CFR rational frame rates (e.g. ``30000/1001``) and explicit VFR PTS
    tables (``StreamTimebase.vfr_pts_ms``) without silent CFR fallback.
    """
    pts = _validate_monotone_endpoints(endpoints)
    if rounding not in _ROUNDING_MODES:
        raise ValueError(f"Unsupported rounding mode: {rounding!r}")

    stream_id: str | None = None
    origin = RationalSeconds.zero()
    eff_fps: RationalSeconds | None = fps

    if timebase is not None:
        if not isinstance(timebase, StreamTimebase):
            raise TypeError(f"timebase must be StreamTimebase, got {type(timebase).__name__}")
        stream_id = timebase.stream_id
        origin = timebase.start_pts
        if timebase.vfr_pts_ms is not None:
            if fps is not None:
                raise ValueError(
                    "Cannot pass explicit CFR fps when StreamTimebase defines vfr_pts_ms"
                )
            pts_table = tuple(origin + RationalSeconds.from_ms(ms) for ms in timebase.vfr_pts_ms)
            tail_end: RationalSeconds | None = None
            if len(pts_table) >= 2:
                tail_end = pts_table[-1] + (pts_table[-1] - pts_table[-2])
            mapped_vfr = tuple(
                _map_single_vfr_endpoint(pt, pts_table, tail_end, rounding) for pt in pts
            )
            durations_vfr = tuple(
                mapped_vfr[i + 1] - mapped_vfr[i] for i in range(len(mapped_vfr) - 1)
            )
            return DiscreteBoundaryMap(
                endpoints=mapped_vfr,
                durations=durations_vfr,
                unit="frames",
                stream_id=stream_id,
            )
        if timebase.cfr_fps is not None:
            if eff_fps is not None and eff_fps != timebase.cfr_fps:
                raise ValueError(
                    f"Conflicting fps ({eff_fps}) vs timebase.cfr_fps ({timebase.cfr_fps})"
                )
            eff_fps = timebase.cfr_fps

    if eff_fps is None:
        raise ValueError("fps or StreamTimebase (cfr_fps / vfr_pts_ms) is required")
    if not isinstance(eff_fps, RationalSeconds) or not eff_fps.is_positive:
        raise ValueError(f"fps must be a positive RationalSeconds, got {eff_fps!r}")

    mapped = tuple((pt - origin).to_ticks_rounded(eff_fps, rounding=rounding) for pt in pts)
    durations = tuple(mapped[i + 1] - mapped[i] for i in range(len(mapped) - 1))
    return DiscreteBoundaryMap(
        endpoints=mapped,
        durations=durations,
        unit="frames",
        stream_id=stream_id,
    )


def map_intervals_to_samples(
    intervals: Sequence[RationalInterval],
    *,
    sample_rate: int | None = None,
    timebase: StreamTimebase | None = None,
    include_encoder_delay: bool = True,
    rounding: RoundingMode = "nearest_even",
) -> tuple[tuple[int, int], ...]:
    """Map rational intervals to ``(start_sample, end_sample)`` pairs via absolute endpoints."""
    if not intervals:
        return ()
    unique_pts = sorted({pt for iv in intervals for pt in (iv.start, iv.end)})
    bmap = map_rational_endpoints_to_samples(
        unique_pts,
        sample_rate=sample_rate,
        timebase=timebase,
        include_encoder_delay=include_encoder_delay,
        rounding=rounding,
    )
    lookup = dict(zip(unique_pts, bmap.endpoints, strict=True))
    return tuple((lookup[iv.start], lookup[iv.end]) for iv in intervals)


def map_intervals_to_frames(
    intervals: Sequence[RationalInterval],
    *,
    fps: RationalSeconds | None = None,
    timebase: StreamTimebase | None = None,
    rounding: RoundingMode = "nearest_even",
) -> tuple[tuple[int, int], ...]:
    """Map rational intervals to ``(start_frame, end_frame)`` pairs via absolute endpoints."""
    if not intervals:
        return ()
    unique_pts = sorted({pt for iv in intervals for pt in (iv.start, iv.end)})
    bmap = map_rational_endpoints_to_frames(
        unique_pts,
        fps=fps,
        timebase=timebase,
        rounding=rounding,
    )
    lookup = dict(zip(unique_pts, bmap.endpoints, strict=True))
    return tuple((lookup[iv.start], lookup[iv.end]) for iv in intervals)
