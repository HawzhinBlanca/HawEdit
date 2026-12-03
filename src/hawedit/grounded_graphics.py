"""Typed source-grounded motion-graphic grammar and paired placebo compiler (HawEdit vNext §3D).

Implements Vega-Lite-inspired strict contracts for Kurdish (Sorani/ckb) and multilingual motion
graphics:
- ``BrandPalette`` + ``wcag_contrast_ratio`` enforcing WCAG 2.1 contrast (>= 4.5:1 body text,
  >= 3.0:1 large hero figures).
- Strictly typed graphic specs: ``NumericChartSpec``, ``ComparisonCardSpec``,
  ``PointerCalloutSpec``, ``QuoteHighlightSpec``.
- Deterministic suppression of optional proposals with unresolved fields, missing units/
  denominators/comparison periods/citations/rights, non-contemporaneous object tracks, source-
  number mismatches, or unsafe RTL BiDi control sequences — paired with strict fail-stop
  Invariant #1 enforcement on canonical spoken quotes.
- Paired experimental arm emission: ``clean_arm``, ``annotated_arm``, and ``placebo_arm``
  (same template and duration shifted to an unrelated non-overlapping beat).
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal, TypeAlias

__all__ = [
    "WCAG_BODY_MIN_CONTRAST",
    "WCAG_LARGE_HERO_MIN_CONTRAST",
    "BrandContrastError",
    "BrandPalette",
    "ComparisonCardSpec",
    "CompiledGraphic",
    "GraphicArmKind",
    "GraphicArmPlan",
    "GraphicProposal",
    "GraphicTemplateKind",
    "GroundedGraphicsError",
    "GroundedGraphicsPlan",
    "NumericChartSpec",
    "NumericVerificationResult",
    "PointerCalloutSpec",
    "QuoteHighlightSpec",
    "QuoteImmutabilityError",
    "SourceToken",
    "SuppressionRecord",
    "TrackedObjectObservation",
    "compile_grounded_graphics",
    "extract_source_numbers",
    "validate_rtl_text_safety",
    "verify_numeric_marks_match_source",
    "wcag_contrast_ratio",
]

WCAG_BODY_MIN_CONTRAST: Final[float] = 4.5
WCAG_LARGE_HERO_MIN_CONTRAST: Final[float] = 3.0

GraphicTemplateKind = Literal[
    "numeric_chart",
    "comparison_card",
    "pointer_callout",
    "quote_highlight",
]
GraphicArmKind = Literal["clean", "annotated", "placebo"]

_HEX_COLOR_RE: Final = re.compile(r"^#([0-9A-Fa-f]{6})$")
_NUMBER_RE: Final = re.compile(
    r"(?<![0-9.,])[-+]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)(?:[eE][-+]?\d+)?(?![0-9])"
)
_ARABIC_SCRIPT_RE: Final = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]")
_LTR_RUN_RE: Final = re.compile(r"[A-Za-z0-9]+(?:[.,:/%+-][A-Za-z0-9]+)*")
# Explicit BiDi override/embedding characters that corrupt HarfBuzz/Skia Sorani RTL layout.
_FORBIDDEN_BIDI_OVERRIDES: Final[frozenset[str]] = frozenset(
    ("\u202a", "\u202b", "\u202c", "\u202d", "\u202e", "\x00")
)
_DIGIT_TRANSLATION: Final[dict[int, str]] = {
    **{ord("٠") + i: str(i) for i in range(10)},
    **{ord("۰") + i: str(i) for i in range(10)},
    ord("٫"): ".",
    ord("٬"): ",",
    ord("٪"): "%",
    ord("\u2212"): "-",
}
_SCALE_FOLLOW_RE: Final = re.compile(r"\s*([A-Za-z\u0600-\u06FF\u200c]+)")
_SCALE_MULTIPLIERS: Final[dict[str, float]] = {
    "thousand": 1e3,
    "k": 1e3,
    "هەزار": 1e3,
    "ەزار": 1e3,
    "هزار": 1e3,
    "ألف": 1e3,
    "آلاف": 1e3,
    "million": 1e6,
    "m": 1e6,
    "mn": 1e6,
    "ملیۆن": 1e6,
    "میلیون": 1e6,
    "مليون": 1e6,
    "ملايين": 1e6,
    "billion": 1e9,
    "b": 1e9,
    "bn": 1e9,
    "ملیار": 1e9,
    "میلیارد": 1e9,
    "مليار": 1e9,
    "مليارات": 1e9,
}


class GroundedGraphicsError(ValueError):
    """Strict fail-stop error for grounded motion-graphic contract violations."""


class BrandContrastError(GroundedGraphicsError):
    """Raised when a brand palette fails WCAG 2.1 contrast thresholds."""


class QuoteImmutabilityError(GroundedGraphicsError):
    """Raised on Kurdish Invariant #1 violation: quote text differs from canonical source tokens."""


def _is_real_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _parse_hex_rgb(hex_color: str) -> tuple[int, int, int]:
    if not isinstance(hex_color, str):
        raise GroundedGraphicsError(
            f"hex color must be a #RRGGBB string, got {type(hex_color).__name__}"
        )
    match = _HEX_COLOR_RE.fullmatch(hex_color.strip())
    if match is None:
        raise GroundedGraphicsError(f"invalid #RRGGBB hex color: {hex_color!r}")
    raw = match.group(1)
    return (int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16))


def _relative_luminance(hex_color: str) -> float:
    r8, g8, b8 = _parse_hex_rgb(hex_color)
    channels: list[float] = []
    for c8 in (r8, g8, b8):
        s = c8 / 255.0
        lin = s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4
        channels.append(lin)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def wcag_contrast_ratio(color_a_hex: str, color_b_hex: str) -> float:
    """Compute exact WCAG 2.1 contrast ratio in ``[1.0, 21.0]`` between two ``#RRGGBB`` colors."""
    lum_a = _relative_luminance(color_a_hex)
    lum_b = _relative_luminance(color_b_hex)
    lighter = max(lum_a, lum_b)
    darker = min(lum_a, lum_b)
    return (lighter + 0.05) / (darker + 0.05)


@dataclass(frozen=True, slots=True)
class BrandPalette:
    """Versioned color palette strictly enforcing WCAG 2.1 body & large-hero contrast."""

    version: str
    bg_hex: str
    fg_hex: str
    accent_hex: str

    def __post_init__(self) -> None:
        if not isinstance(self.version, str) or not self.version.strip():
            raise GroundedGraphicsError("BrandPalette.version must be a non-empty string")
        body_cr = wcag_contrast_ratio(self.fg_hex, self.bg_hex)
        if body_cr < WCAG_BODY_MIN_CONTRAST:
            raise BrandContrastError(
                f"BrandPalette({self.version}) body text contrast {body_cr:.2f}:1 "
                f"({self.fg_hex} on {self.bg_hex}) is below WCAG AA {WCAG_BODY_MIN_CONTRAST:.1f}:1"
            )
        accent_cr = wcag_contrast_ratio(self.accent_hex, self.bg_hex)
        if accent_cr < WCAG_LARGE_HERO_MIN_CONTRAST:
            raise BrandContrastError(
                f"BrandPalette({self.version}) hero accent contrast {accent_cr:.2f}:1 "
                f"({self.accent_hex} on {self.bg_hex}) is below WCAG large-text "
                f"{WCAG_LARGE_HERO_MIN_CONTRAST:.1f}:1"
            )

    @property
    def body_contrast_ratio(self) -> float:
        return wcag_contrast_ratio(self.fg_hex, self.bg_hex)

    @property
    def accent_contrast_ratio(self) -> float:
        return wcag_contrast_ratio(self.accent_hex, self.bg_hex)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "bg_hex": self.bg_hex,
            "fg_hex": self.fg_hex,
            "accent_hex": self.accent_hex,
            "body_contrast_ratio": round(self.body_contrast_ratio, 3),
            "accent_contrast_ratio": round(self.accent_contrast_ratio, 3),
        }


@dataclass(frozen=True, slots=True)
class SourceToken:
    """Immutable canonical spoken source token (Kurdish Invariant #1)."""

    token_id: str
    text: str
    start_ms: int
    end_ms: int
    span_id: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.token_id, str) or not self.token_id.strip():
            raise ValueError("token_id must be a non-empty string")
        if not isinstance(self.text, str) or not self.text:
            raise ValueError("SourceToken.text must be a non-empty string")
        if type(self.start_ms) is not int or type(self.end_ms) is not int:
            raise TypeError("SourceToken timestamps must be exact integers")
        if self.start_ms < 0 or self.end_ms <= self.start_ms:
            raise ValueError(f"invalid SourceToken interval [{self.start_ms}, {self.end_ms}]")
        if not isinstance(self.span_id, str):
            raise TypeError("span_id must be a str")


@dataclass(frozen=True, slots=True)
class TrackedObjectObservation:
    """Contemporaneous tracked visual object observation in normalized ``[0, 1]`` space."""

    object_track_id: str
    start_ms: int
    end_ms: int
    anchor_norm: tuple[float, float] = (0.5, 0.5)
    confidence: float = 1.0

    def __post_init__(self) -> None:
        if not isinstance(self.object_track_id, str) or not self.object_track_id.strip():
            raise ValueError("object_track_id must be a non-empty string")
        if type(self.start_ms) is not int or type(self.end_ms) is not int:
            raise TypeError("TrackedObjectObservation timestamps must be exact integers")
        if self.start_ms < 0 or self.end_ms <= self.start_ms:
            raise ValueError(f"invalid object track interval [{self.start_ms}, {self.end_ms}]")
        if len(self.anchor_norm) != 2:
            raise ValueError("anchor_norm must be an (x, y) pair")
        ax, ay = self.anchor_norm
        if not (_is_real_number(ax) and _is_real_number(ay)):
            raise TypeError("anchor_norm coordinates must be numeric")
        if not (math.isfinite(float(ax)) and math.isfinite(float(ay))):
            raise ValueError("anchor_norm coordinates must be finite")
        if not (0.0 <= float(ax) <= 1.0 and 0.0 <= float(ay) <= 1.0):
            raise ValueError(f"anchor_norm must lie in [0, 1]^2, got {self.anchor_norm!r}")
        if not _is_real_number(self.confidence) or not math.isfinite(float(self.confidence)):
            raise ValueError("confidence must be finite")
        if not (0.0 <= float(self.confidence) <= 1.0):
            raise ValueError(f"confidence must be in [0, 1], got {self.confidence!r}")


@dataclass(frozen=True, slots=True)
class NumericChartSpec:
    """Typed single-metric chart contract requiring explicit unit, denominator, period & rights."""

    graphic_id: str
    title_ckb: str
    value: float
    unit: str
    denominator: str
    comparison_period: str
    source_span_ids: tuple[str, ...]
    source_citation: str
    rights_cleared: bool
    start_ms: int | None = None
    end_ms: int | None = None
    optional: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.graphic_id, str) or not self.graphic_id.strip():
            raise ValueError("graphic_id must be a non-empty string")
        if not _is_real_number(self.value) or not math.isfinite(float(self.value)):
            raise ValueError(f"NumericChartSpec.value must be finite, got {self.value!r}")
        if not isinstance(self.rights_cleared, bool):
            raise TypeError("rights_cleared must be a bool")
        if not isinstance(self.optional, bool):
            raise TypeError("optional must be a bool")
        _validate_optional_interval(self.start_ms, self.end_ms, self.graphic_id)


@dataclass(frozen=True, slots=True)
class ComparisonCardSpec:
    """Typed two-quantity comparison card enforcing comparable quantities and explicit units."""

    graphic_id: str
    left_label: str
    left_value: float
    right_label: str
    right_value: float
    unit: str
    source_span_ids: tuple[str, ...]
    rights_cleared: bool
    right_unit: str | None = None
    left_quantity_kind: str = ""
    right_quantity_kind: str = ""
    start_ms: int | None = None
    end_ms: int | None = None
    optional: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.graphic_id, str) or not self.graphic_id.strip():
            raise ValueError("graphic_id must be a non-empty string")
        if not _is_real_number(self.left_value) or not math.isfinite(float(self.left_value)):
            raise ValueError(f"left_value must be finite, got {self.left_value!r}")
        if not _is_real_number(self.right_value) or not math.isfinite(float(self.right_value)):
            raise ValueError(f"right_value must be finite, got {self.right_value!r}")
        if not isinstance(self.rights_cleared, bool):
            raise TypeError("rights_cleared must be a bool")
        if not isinstance(self.optional, bool):
            raise TypeError("optional must be a bool")
        _validate_optional_interval(self.start_ms, self.end_ms, self.graphic_id)


@dataclass(frozen=True, slots=True)
class PointerCalloutSpec:
    """Typed visual pointer callout anchored to an active contemporaneous tracked object."""

    graphic_id: str
    label_ckb: str
    object_track_id: str
    anchor_time_ms: int
    source_span_ids: tuple[str, ...]
    rights_cleared: bool
    duration_ms: int = 2_000
    min_track_confidence: float = 0.5
    optional: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.graphic_id, str) or not self.graphic_id.strip():
            raise ValueError("graphic_id must be a non-empty string")
        if type(self.anchor_time_ms) is not int or self.anchor_time_ms < 0:
            raise ValueError(
                f"anchor_time_ms must be a non-negative integer, got {self.anchor_time_ms!r}"
            )
        if type(self.duration_ms) is not int or self.duration_ms <= 0:
            raise ValueError(f"duration_ms must be > 0, got {self.duration_ms!r}")
        if not _is_real_number(self.min_track_confidence) or not (
            0.0 <= float(self.min_track_confidence) <= 1.0
        ):
            raise ValueError("min_track_confidence must be in [0, 1]")
        if not isinstance(self.rights_cleared, bool):
            raise TypeError("rights_cleared must be a bool")
        if not isinstance(self.optional, bool):
            raise TypeError("optional must be a bool")


@dataclass(frozen=True, slots=True)
class QuoteHighlightSpec:
    """Typed verbatim quote card enforcing Invariant #1 exact match to canonical source tokens."""

    graphic_id: str
    token_ids: tuple[str, ...]
    canonical_quote: str
    source_span_ids: tuple[str, ...]
    rights_cleared: bool
    optional: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.graphic_id, str) or not self.graphic_id.strip():
            raise ValueError("graphic_id must be a non-empty string")
        if not isinstance(self.canonical_quote, str):
            raise TypeError("canonical_quote must be a str")
        if not isinstance(self.rights_cleared, bool):
            raise TypeError("rights_cleared must be a bool")
        if not isinstance(self.optional, bool):
            raise TypeError("optional must be a bool")


GraphicProposal: TypeAlias = (
    NumericChartSpec | ComparisonCardSpec | PointerCalloutSpec | QuoteHighlightSpec
)


@dataclass(frozen=True, slots=True)
class SuppressionRecord:
    """Explicit audit record explaining why a graphic proposal was suppressed."""

    graphic_id: str
    reason: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "graphic_id": self.graphic_id,
            "reason": self.reason,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class NumericVerificationResult:
    """Verification proof that every rendered numeric mark exists in referenced source tokens."""

    matched: bool
    rendered_values: tuple[float, ...]
    extracted_source_values: tuple[float, ...]
    unmatched_values: tuple[float, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "matched": self.matched,
            "rendered_values": list(self.rendered_values),
            "extracted_source_values": list(self.extracted_source_values),
            "unmatched_values": list(self.unmatched_values),
        }


@dataclass(frozen=True, slots=True)
class CompiledGraphic:
    """Verified, contrast-checked, RTL-validated motion graphic ready for rendering."""

    graphic_id: str
    template_kind: GraphicTemplateKind
    start_ms: int
    end_ms: int
    source_span_ids: tuple[str, ...]
    palette_version: str
    text_direction: Literal["rtl", "ltr"]
    text_align: Literal["right", "left"]
    shaping_mode: Literal["complex", "simple"]
    rtl_safe: bool
    bidi_isolated_display: bool
    payload: dict[str, Any]
    anchor_norm: tuple[float, float] | None = None
    is_placebo: bool = False
    original_start_ms: int | None = None
    original_end_ms: int | None = None
    placebo_offset_ms: int = 0

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms

    def to_dict(self) -> dict[str, Any]:
        return {
            "graphic_id": self.graphic_id,
            "template_kind": self.template_kind,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "duration_ms": self.duration_ms,
            "source_span_ids": list(self.source_span_ids),
            "palette_version": self.palette_version,
            "text_direction": self.text_direction,
            "text_align": self.text_align,
            "shaping_mode": self.shaping_mode,
            "rtl_safe": self.rtl_safe,
            "bidi_isolated_display": self.bidi_isolated_display,
            "anchor_norm": list(self.anchor_norm) if self.anchor_norm is not None else None,
            "is_placebo": self.is_placebo,
            "original_start_ms": self.original_start_ms,
            "original_end_ms": self.original_end_ms,
            "placebo_offset_ms": self.placebo_offset_ms,
            "payload": dict(self.payload),
        }


@dataclass(frozen=True, slots=True)
class GraphicArmPlan:
    """One arm of the Section 3D paired causal graphic evaluation (clean / annotated / placebo)."""

    arm_kind: GraphicArmKind
    graphics: tuple[CompiledGraphic, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_kind": self.arm_kind,
            "graphic_count": len(self.graphics),
            "graphics": [g.to_dict() for g in self.graphics],
        }


@dataclass(frozen=True, slots=True)
class GroundedGraphicsPlan:
    """Complete compiled motion-graphic plan with suppressions and paired experimental arms."""

    palette: BrandPalette
    rtl_script: bool
    clean_arm: GraphicArmPlan
    annotated_arm: GraphicArmPlan
    placebo_arm: GraphicArmPlan
    suppressions: tuple[SuppressionRecord, ...]
    verified_count: int
    suppressed_count: int

    def suppression_for(self, graphic_id: str) -> SuppressionRecord:
        for rec in self.suppressions:
            if rec.graphic_id == graphic_id:
                return rec
        raise KeyError(f"no suppression record for graphic_id={graphic_id!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "palette": self.palette.to_dict(),
            "rtl_script": self.rtl_script,
            "verified_count": self.verified_count,
            "suppressed_count": self.suppressed_count,
            "clean_arm": self.clean_arm.to_dict(),
            "annotated_arm": self.annotated_arm.to_dict(),
            "placebo_arm": self.placebo_arm.to_dict(),
            "suppressions": [s.to_dict() for s in self.suppressions],
        }


def _validate_optional_interval(start_ms: int | None, end_ms: int | None, graphic_id: str) -> None:
    if (start_ms is None) != (end_ms is None):
        raise ValueError(f"{graphic_id}: start_ms and end_ms must both be set or both None")
    if start_ms is not None and end_ms is not None:
        if type(start_ms) is not int or type(end_ms) is not int:
            raise TypeError(f"{graphic_id}: start_ms and end_ms must be exact integers")
        if start_ms < 0 or end_ms <= start_ms:
            raise ValueError(f"{graphic_id}: invalid interval [{start_ms}, {end_ms}]")


def _normalize_scale_word(word: str) -> str:
    """Normalize Sorani ``ه\\u200c -> ە`` and strip stray ZWNJ before scale lookup."""
    return word.replace("\u0647\u200c", "\u06d5").replace("\u200c", "").lower()


def extract_source_numbers(source_tokens: Sequence[SourceToken]) -> tuple[float, ...]:
    """Extract numeric literals from source tokens across Western, Persian, and Arabic digits."""
    extracted: list[float] = []
    normalized_texts = [tok.text.translate(_DIGIT_TRANSLATION) for tok in source_tokens]

    for idx, norm in enumerate(normalized_texts):
        local_vals: list[float] = []
        last_had_inline_scale = False
        for match in _NUMBER_RE.finditer(norm):
            raw_num = match.group(0).replace(",", "")
            try:
                val = float(raw_num)
            except ValueError:
                continue
            if not math.isfinite(val):
                continue
            local_vals.append(val)
            extracted.append(val)
            last_had_inline_scale = False
            follow = _SCALE_FOLLOW_RE.match(norm[match.end() :])
            if follow is not None:
                mult = _SCALE_MULTIPLIERS.get(_normalize_scale_word(follow.group(1)))
                if mult is not None:
                    scaled = val * mult
                    if math.isfinite(scaled):
                        extracted.append(scaled)
                    last_had_inline_scale = True
        if local_vals and not last_had_inline_scale and idx + 1 < len(normalized_texts):
            next_word = _normalize_scale_word(normalized_texts[idx + 1].strip(".,،؛:!؟()[]\"' "))
            mult = _SCALE_MULTIPLIERS.get(next_word)
            if mult is not None:
                scaled = local_vals[-1] * mult
                if math.isfinite(scaled):
                    extracted.append(scaled)

    return tuple(extracted)


def verify_numeric_marks_match_source(
    rendered_values: Sequence[float],
    source_tokens: Sequence[SourceToken],
    *,
    rel_tol: float = 1e-6,
    abs_tol: float = 1e-9,
) -> NumericVerificationResult:
    """Verify that every rendered numeric figure matches a number present in ``source_tokens``."""
    rendered_tuple = tuple(float(v) for v in rendered_values)
    for v in rendered_tuple:
        if not math.isfinite(v):
            raise GroundedGraphicsError(f"rendered numeric value must be finite, got {v!r}")
    source_vals = extract_source_numbers(source_tokens)
    unmatched: list[float] = []
    for v in rendered_tuple:
        if not any(math.isclose(v, sv, rel_tol=rel_tol, abs_tol=abs_tol) for sv in source_vals):
            unmatched.append(v)
    return NumericVerificationResult(
        matched=(len(unmatched) == 0),
        rendered_values=rendered_tuple,
        extracted_source_values=source_vals,
        unmatched_values=tuple(unmatched),
    )


def validate_rtl_text_safety(texts: Sequence[str], *, rtl_script: bool) -> tuple[bool, bool, str]:
    """Check strings for forbidden BiDi overrides and report whether mixed LTR runs need isolation.

    Returns ``(is_safe, needs_bidi_isolation, reason)``.
    """
    needs_isolation = False
    for text in texts:
        for ch in text:
            if ch in _FORBIDDEN_BIDI_OVERRIDES:
                return (False, False, f"unsafe_rtl_bidi_override: U+{ord(ch):04X}")
        if rtl_script and _ARABIC_SCRIPT_RE.search(text) and _LTR_RUN_RE.search(text):
            needs_isolation = True
    return (True, needs_isolation, "")


def _isolate_embedded_ltr(text: str) -> str:
    """Wrap embedded Latin/numeric runs in Unicode FSI..PDI isolates for RTL layout metadata."""
    return _LTR_RUN_RE.sub(lambda m: f"\u2068{m.group(0)}\u2069", text)


def _resolve_span_tokens_strict(
    span_ids: Sequence[str],
    source_tokens: Sequence[SourceToken],
) -> tuple[tuple[SourceToken, ...], tuple[str, ...]]:
    """Resolve every requested span/token ID against ``source_tokens`` without silent omissions."""
    ordered_ids = tuple(
        dict.fromkeys(s.strip() for s in span_ids if isinstance(s, str) and s.strip())
    )
    if not ordered_ids:
        return (), ()
    missing: list[str] = []
    matched_ids: set[str] = set()
    matched_tokens: list[SourceToken] = []
    for sid in ordered_ids:
        hits = [tok for tok in source_tokens if tok.span_id == sid or tok.token_id == sid]
        if not hits:
            missing.append(sid)
            continue
        for tok in hits:
            if tok.token_id not in matched_ids:
                matched_ids.add(tok.token_id)
                matched_tokens.append(tok)
    return tuple(matched_tokens), tuple(missing)


def _validate_span_ids(span_ids: Sequence[str]) -> bool:
    if isinstance(span_ids, str | bytes):
        raise GroundedGraphicsError(
            f"source_span_ids must be a sequence of span IDs, not bare {type(span_ids).__name__}"
        )
    return bool(span_ids) and all(isinstance(s, str) and bool(s.strip()) for s in span_ids)


def _free_time_gaps_ms(
    blocked: Sequence[tuple[int, int]],
    *,
    lo: int,
    hi: int,
    min_dur: int,
) -> list[tuple[int, int]]:
    if hi <= lo or hi - lo < min_dur:
        return []
    clipped = sorted((max(lo, s), min(hi, e)) for s, e in blocked if e > lo and s < hi)
    merged: list[tuple[int, int]] = []
    for s, e in clipped:
        if not merged or s > merged[-1][1]:
            merged.append((s, e))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
    gaps: list[tuple[int, int]] = []
    cursor = lo
    for b_lo, b_hi in merged:
        if b_lo - cursor >= min_dur:
            gaps.append((cursor, b_lo))
        cursor = max(cursor, b_hi)
    if hi - cursor >= min_dur:
        gaps.append((cursor, hi))
    return gaps


def _select_placebo_interval(
    orig_start_ms: int,
    orig_end_ms: int,
    *,
    timeline_start_ms: int,
    timeline_end_ms: int,
    occupied_placebo_intervals: Sequence[tuple[int, int]],
    annotated_intervals: Sequence[tuple[int, int]] = (),
) -> tuple[int, int]:
    """Choose a non-overlapping unrelated beat of identical duration for Section 3D placebo arm.

    Computes exact free gaps inside ``[timeline_start_ms, timeline_end_ms]`` avoiding the graphic's
    own beat, every other annotated graphic beat, and previously assigned placebo beats so valid
    in-clip windows are never missed and placebos never overlap authentic graphic beats.
    """
    dur = orig_end_ms - orig_start_ms
    blocked: list[tuple[int, int]] = [
        (orig_start_ms, orig_end_ms),
        *annotated_intervals,
        *occupied_placebo_intervals,
    ]
    free_gaps = _free_time_gaps_ms(
        blocked,
        lo=timeline_start_ms,
        hi=timeline_end_ms,
        min_dur=dur,
    )
    if free_gaps:
        orig_mid = (orig_start_ms + orig_end_ms) * 0.5
        candidates: list[int] = []
        for g_lo, g_hi in free_gaps:
            candidates.append(g_lo)
            candidates.append(g_hi - dur)
            candidates.append((g_lo + g_hi - dur) // 2)
        best_s = max(
            sorted(set(candidates)),
            key=lambda s: (abs((s + dur * 0.5) - orig_mid), -s),
        )
        return (best_s, best_s + dur)

    # Short timeline where no non-overlapping slot fits inside [timeline_start, timeline_end]:
    # place immediately after the furthest boundary so placebo never overlaps any beat.
    after_bound = max(
        orig_end_ms,
        timeline_end_ms,
        max((oe for _, oe in annotated_intervals), default=0),
        max((oe for _, oe in occupied_placebo_intervals), default=0),
    )
    return (after_bound, after_bound + dur)


def compile_grounded_graphics(
    proposals: Sequence[GraphicProposal],
    *,
    source_tokens: Sequence[SourceToken],
    tracked_objects: Sequence[TrackedObjectObservation],
    palette: BrandPalette,
    rtl_script: bool = True,
    strict_reject: bool = False,
) -> GroundedGraphicsPlan:
    """Compile typed motion-graphic proposals with strict grounding, contrast, RTL & placebo arms.

    - Re-verifies WCAG 2.1 contrast on ``palette`` (>= 4.5:1 body, >= 3.0:1 large hero).
    - Enforces Invariant #1: a ``QuoteHighlightSpec`` whose ``canonical_quote`` differs from its
      referenced canonical ``source_tokens`` ALWAYS raises ``QuoteImmutabilityError``.
    - Suppresses optional proposals with unresolved fields, missing units/denominators/periods/
      rights/citations, non-contemporaneous object tracks, source-number mismatches, or unsafe
      RTL BiDi overrides (recording explicit ``SuppressionRecord``s); raises
      ``GroundedGraphicsError`` if ``optional=False`` or ``strict_reject=True``.
    - Emits paired ``clean_arm``, ``annotated_arm``, and ``placebo_arm`` schedules.
    """
    if not isinstance(palette, BrandPalette):
        raise TypeError(f"palette must be a BrandPalette, got {type(palette).__name__}")
    # Re-verify WCAG contrast even if caller passed a subclass or deserialized object.
    if wcag_contrast_ratio(palette.fg_hex, palette.bg_hex) < WCAG_BODY_MIN_CONTRAST:
        raise BrandContrastError("palette fails WCAG 2.1 >= 4.5:1 body text contrast")
    if wcag_contrast_ratio(palette.accent_hex, palette.bg_hex) < WCAG_LARGE_HERO_MIN_CONTRAST:
        raise BrandContrastError("palette fails WCAG 2.1 >= 3.0:1 large hero contrast")

    seen_ids: set[str] = set()
    for prop in proposals:
        if prop.graphic_id in seen_ids:
            raise GroundedGraphicsError(f"duplicate graphic_id: {prop.graphic_id!r}")
        seen_ids.add(prop.graphic_id)

    token_by_id: dict[str, SourceToken] = {}
    for tok in source_tokens:
        if tok.token_id in token_by_id:
            raise GroundedGraphicsError(f"duplicate SourceToken.token_id: {tok.token_id!r}")
        token_by_id[tok.token_id] = tok
    tracks_by_id: dict[str, list[TrackedObjectObservation]] = {}
    for obs in tracked_objects:
        tracks_by_id.setdefault(obs.object_track_id, []).append(obs)

    text_dir: Literal["rtl", "ltr"] = "rtl" if rtl_script else "ltr"
    text_align: Literal["right", "left"] = "right" if rtl_script else "left"
    shaping_mode: Literal["complex", "simple"] = "complex" if rtl_script else "simple"

    compiled: list[CompiledGraphic] = []
    suppressions: list[SuppressionRecord] = []

    def _reject_or_suppress(prop: GraphicProposal, reason: str, detail: str = "") -> None:
        if strict_reject or not prop.optional:
            msg = f"{prop.graphic_id} rejected ({reason})"
            if detail:
                msg = f"{msg}: {detail}"
            raise GroundedGraphicsError(msg)
        suppressions.append(
            SuppressionRecord(graphic_id=prop.graphic_id, reason=reason, detail=detail)
        )

    for prop in proposals:
        if isinstance(prop, NumericChartSpec):
            if isinstance(prop.source_span_ids, str | bytes):
                _validate_span_ids(prop.source_span_ids)
            if not prop.rights_cleared:
                _reject_or_suppress(prop, "rights_not_cleared", "rights_cleared is False")
                continue
            if not _validate_span_ids(prop.source_span_ids):
                _reject_or_suppress(prop, "missing_source_span_ids")
                continue
            if not prop.title_ckb.strip():
                _reject_or_suppress(prop, "missing_title")
                continue
            if not prop.unit.strip():
                _reject_or_suppress(prop, "missing_unit")
                continue
            if not prop.denominator.strip():
                _reject_or_suppress(prop, "missing_denominator")
                continue
            if not prop.comparison_period.strip():
                _reject_or_suppress(prop, "missing_comparison_period")
                continue
            if not prop.source_citation.strip():
                _reject_or_suppress(prop, "missing_source_citation")
                continue

            span_toks, missing_sids = _resolve_span_tokens_strict(
                prop.source_span_ids, source_tokens
            )
            if missing_sids or not span_toks:
                _reject_or_suppress(
                    prop,
                    "unresolved_source_span_ids",
                    f"unresolved source_span_ids: "
                    f"{list(missing_sids) or list(prop.source_span_ids)!r}",
                )
                continue

            num_check = verify_numeric_marks_match_source((prop.value,), span_toks)
            if not num_check.matched:
                _reject_or_suppress(
                    prop,
                    "source_number_mismatch",
                    f"value {prop.value} not present in source numbers "
                    f"{list(num_check.extracted_source_values)}",
                )
                continue

            rtl_ok, needs_iso, rtl_reason = validate_rtl_text_safety(
                (
                    prop.title_ckb,
                    prop.unit,
                    prop.denominator,
                    prop.comparison_period,
                    prop.source_citation,
                ),
                rtl_script=rtl_script,
            )
            if not rtl_ok:
                _reject_or_suppress(prop, "unsafe_rtl_bidi_override", rtl_reason)
                continue

            s_ms = (
                prop.start_ms if prop.start_ms is not None else min(t.start_ms for t in span_toks)
            )
            e_ms = prop.end_ms if prop.end_ms is not None else max(t.end_ms for t in span_toks)
            payload: dict[str, Any] = {
                "title_ckb": prop.title_ckb,
                "display_title": _isolate_embedded_ltr(prop.title_ckb)
                if needs_iso
                else prop.title_ckb,
                "value": float(prop.value),
                "unit": prop.unit,
                "denominator": prop.denominator,
                "comparison_period": prop.comparison_period,
                "source_citation": prop.source_citation,
                "axis_flow": text_dir,
            }
            compiled.append(
                CompiledGraphic(
                    graphic_id=prop.graphic_id,
                    template_kind="numeric_chart",
                    start_ms=s_ms,
                    end_ms=e_ms,
                    source_span_ids=prop.source_span_ids,
                    palette_version=palette.version,
                    text_direction=text_dir,
                    text_align=text_align,
                    shaping_mode=shaping_mode,
                    rtl_safe=True,
                    bidi_isolated_display=needs_iso,
                    payload=payload,
                )
            )

        elif isinstance(prop, ComparisonCardSpec):
            if isinstance(prop.source_span_ids, str | bytes):
                _validate_span_ids(prop.source_span_ids)
            if not prop.rights_cleared:
                _reject_or_suppress(prop, "rights_not_cleared", "rights_cleared is False")
                continue
            if not _validate_span_ids(prop.source_span_ids):
                _reject_or_suppress(prop, "missing_source_span_ids")
                continue
            if not prop.left_label.strip() or not prop.right_label.strip():
                _reject_or_suppress(prop, "missing_comparison_labels")
                continue
            if prop.left_label.strip() == prop.right_label.strip():
                _reject_or_suppress(
                    prop,
                    "incomparable_labels",
                    "left_label and right_label must name distinct compared entities",
                )
                continue
            if not prop.unit.strip():
                _reject_or_suppress(prop, "missing_unit")
                continue
            if (
                prop.right_unit is not None
                and prop.right_unit.strip().lower() != prop.unit.strip().lower()
            ):
                _reject_or_suppress(
                    prop,
                    "incomparable_units",
                    f"left unit {prop.unit!r} != right unit {prop.right_unit!r}",
                )
                continue
            if (prop.left_quantity_kind.strip() or prop.right_quantity_kind.strip()) and (
                prop.left_quantity_kind.strip().lower() != prop.right_quantity_kind.strip().lower()
            ):
                _reject_or_suppress(
                    prop,
                    "incomparable_quantities",
                    f"{prop.left_quantity_kind!r} vs {prop.right_quantity_kind!r}",
                )
                continue

            span_toks, missing_sids = _resolve_span_tokens_strict(
                prop.source_span_ids, source_tokens
            )
            if missing_sids or not span_toks:
                _reject_or_suppress(
                    prop,
                    "unresolved_source_span_ids",
                    f"unresolved source_span_ids: "
                    f"{list(missing_sids) or list(prop.source_span_ids)!r}",
                )
                continue

            num_check = verify_numeric_marks_match_source(
                (prop.left_value, prop.right_value), span_toks
            )
            if not num_check.matched:
                _reject_or_suppress(
                    prop,
                    "source_number_mismatch",
                    f"unmatched values {list(num_check.unmatched_values)}",
                )
                continue

            rtl_ok, needs_iso, rtl_reason = validate_rtl_text_safety(
                (prop.left_label, prop.right_label, prop.unit),
                rtl_script=rtl_script,
            )
            if not rtl_ok:
                _reject_or_suppress(prop, "unsafe_rtl_bidi_override", rtl_reason)
                continue

            s_ms = (
                prop.start_ms if prop.start_ms is not None else min(t.start_ms for t in span_toks)
            )
            e_ms = prop.end_ms if prop.end_ms is not None else max(t.end_ms for t in span_toks)
            payload = {
                "left_label": prop.left_label,
                "left_value": float(prop.left_value),
                "right_label": prop.right_label,
                "right_value": float(prop.right_value),
                "unit": prop.unit,
                "axis_flow": text_dir,
            }
            compiled.append(
                CompiledGraphic(
                    graphic_id=prop.graphic_id,
                    template_kind="comparison_card",
                    start_ms=s_ms,
                    end_ms=e_ms,
                    source_span_ids=prop.source_span_ids,
                    palette_version=palette.version,
                    text_direction=text_dir,
                    text_align=text_align,
                    shaping_mode=shaping_mode,
                    rtl_safe=True,
                    bidi_isolated_display=needs_iso,
                    payload=payload,
                )
            )

        elif isinstance(prop, PointerCalloutSpec):
            if isinstance(prop.source_span_ids, str | bytes):
                _validate_span_ids(prop.source_span_ids)
            if not prop.rights_cleared:
                _reject_or_suppress(prop, "rights_not_cleared", "rights_cleared is False")
                continue
            if not _validate_span_ids(prop.source_span_ids):
                _reject_or_suppress(prop, "missing_source_span_ids")
                continue
            if not prop.label_ckb.strip():
                _reject_or_suppress(prop, "missing_label")
                continue
            if not prop.object_track_id.strip():
                _reject_or_suppress(prop, "missing_object_track_id")
                continue

            span_toks, missing_sids = _resolve_span_tokens_strict(
                prop.source_span_ids, source_tokens
            )
            if missing_sids or not span_toks:
                _reject_or_suppress(
                    prop,
                    "unresolved_source_span_ids",
                    f"unresolved source_span_ids: "
                    f"{list(missing_sids) or list(prop.source_span_ids)!r}",
                )
                continue

            track_obs = tracks_by_id.get(prop.object_track_id, [])
            if not track_obs:
                _reject_or_suppress(
                    prop,
                    "absent_object_track",
                    f"object_track_id={prop.object_track_id!r} not present in tracked_objects",
                )
                continue

            contemporaneous = [
                obs for obs in track_obs if obs.start_ms <= prop.anchor_time_ms < obs.end_ms
            ]
            if not contemporaneous:
                _reject_or_suppress(
                    prop,
                    "non_contemporaneous_object_track",
                    f"track {prop.object_track_id!r} is not active at {prop.anchor_time_ms}ms",
                )
                continue

            best_obs = max(contemporaneous, key=lambda o: o.confidence)
            if best_obs.confidence < prop.min_track_confidence:
                _reject_or_suppress(
                    prop,
                    "low_track_confidence",
                    f"confidence {best_obs.confidence:.3f} < {prop.min_track_confidence:.3f}",
                )
                continue

            rtl_ok, needs_iso, rtl_reason = validate_rtl_text_safety(
                (prop.label_ckb,), rtl_script=rtl_script
            )
            if not rtl_ok:
                _reject_or_suppress(prop, "unsafe_rtl_bidi_override", rtl_reason)
                continue

            end_ms = min(best_obs.end_ms, prop.anchor_time_ms + prop.duration_ms)
            if end_ms <= prop.anchor_time_ms:
                _reject_or_suppress(prop, "non_contemporaneous_object_track")
                continue

            payload = {
                "label_ckb": prop.label_ckb,
                "display_label": _isolate_embedded_ltr(prop.label_ckb)
                if needs_iso
                else prop.label_ckb,
                "object_track_id": prop.object_track_id,
                "anchor_time_ms": prop.anchor_time_ms,
                "track_confidence": round(float(best_obs.confidence), 4),
            }
            compiled.append(
                CompiledGraphic(
                    graphic_id=prop.graphic_id,
                    template_kind="pointer_callout",
                    start_ms=prop.anchor_time_ms,
                    end_ms=end_ms,
                    source_span_ids=prop.source_span_ids,
                    palette_version=palette.version,
                    text_direction=text_dir,
                    text_align=text_align,
                    shaping_mode=shaping_mode,
                    rtl_safe=True,
                    bidi_isolated_display=needs_iso,
                    payload=payload,
                    anchor_norm=best_obs.anchor_norm,
                )
            )

        elif isinstance(prop, QuoteHighlightSpec):
            if isinstance(prop.source_span_ids, str | bytes):
                _validate_span_ids(prop.source_span_ids)
            if isinstance(prop.token_ids, str | bytes):
                raise GroundedGraphicsError(
                    f"token_ids must be a sequence of token IDs, not bare "
                    f"{type(prop.token_ids).__name__}"
                )
            # Invariant #1: canonical spoken speech text is strictly immutable and must ALWAYS
            # fail-stop BEFORE rights_cleared=False or span-metadata suppression whenever the
            # referenced tokens resolve.
            missing_tids: list[str] = []
            resolved_tokens: list[SourceToken] = []
            if prop.token_ids:
                missing_tids = [tid for tid in prop.token_ids if tid not in token_by_id]
                if not missing_tids:
                    resolved_tokens = [token_by_id[tid] for tid in prop.token_ids]
                    expected_canonical = " ".join(tok.text for tok in resolved_tokens)
                    if prop.canonical_quote != expected_canonical:
                        raise QuoteImmutabilityError(
                            f"Invariant #1 violation on {prop.graphic_id}: canonical_quote "
                            f"{prop.canonical_quote!r} != canonical source tokens "
                            f"{expected_canonical!r}"
                        )

            if not prop.rights_cleared:
                _reject_or_suppress(prop, "rights_not_cleared", "rights_cleared is False")
                continue
            if not _validate_span_ids(prop.source_span_ids):
                _reject_or_suppress(prop, "missing_source_span_ids")
                continue
            if not prop.token_ids:
                _reject_or_suppress(prop, "missing_token_ids")
                continue
            if missing_tids:
                _reject_or_suppress(
                    prop,
                    "unresolved_token_ids",
                    f"unknown token_ids: {missing_tids!r}",
                )
                continue

            span_toks, missing_sids = _resolve_span_tokens_strict(
                prop.source_span_ids, source_tokens
            )
            if missing_sids or not span_toks:
                _reject_or_suppress(
                    prop,
                    "unresolved_source_span_ids",
                    f"unresolved source_span_ids: "
                    f"{list(missing_sids) or list(prop.source_span_ids)!r}",
                )
                continue

            rtl_ok, needs_iso, rtl_reason = validate_rtl_text_safety(
                (prop.canonical_quote,), rtl_script=rtl_script
            )
            if not rtl_ok:
                _reject_or_suppress(prop, "unsafe_rtl_bidi_override", rtl_reason)
                continue

            s_ms = min(tok.start_ms for tok in resolved_tokens)
            e_ms = max(tok.end_ms for tok in resolved_tokens)
            payload = {
                "token_ids": list(prop.token_ids),
                # Never mutate canonical_quote; display isolation metadata stays separate.
                "canonical_quote": prop.canonical_quote,
            }
            compiled.append(
                CompiledGraphic(
                    graphic_id=prop.graphic_id,
                    template_kind="quote_highlight",
                    start_ms=s_ms,
                    end_ms=e_ms,
                    source_span_ids=prop.source_span_ids,
                    palette_version=palette.version,
                    text_direction=text_dir,
                    text_align=text_align,
                    shaping_mode=shaping_mode,
                    rtl_safe=True,
                    bidi_isolated_display=needs_iso,
                    payload=payload,
                )
            )
        else:
            raise TypeError(f"unsupported graphic proposal type: {type(prop).__name__}")

    # Build paired placebo arm (same template, duration & palette at an unrelated beat).
    all_starts = [*(t.start_ms for t in source_tokens), *(g.start_ms for g in compiled)]
    all_ends = [*(t.end_ms for t in source_tokens), *(g.end_ms for g in compiled)]
    timeline_start = min(all_starts, default=0)
    timeline_end = max(all_ends, default=0)
    annotated_intervals = tuple((g.start_ms, g.end_ms) for g in compiled)
    occupied_placebo: list[tuple[int, int]] = []
    placebo_graphics: list[CompiledGraphic] = []

    for g in compiled:
        p_start, p_end = _select_placebo_interval(
            g.start_ms,
            g.end_ms,
            timeline_start_ms=timeline_start,
            timeline_end_ms=timeline_end,
            occupied_placebo_intervals=occupied_placebo,
            annotated_intervals=annotated_intervals,
        )
        occupied_placebo.append((p_start, p_end))
        placebo_graphics.append(
            CompiledGraphic(
                graphic_id=f"{g.graphic_id}__placebo",
                template_kind=g.template_kind,
                start_ms=p_start,
                end_ms=p_end,
                source_span_ids=g.source_span_ids,
                palette_version=g.palette_version,
                text_direction=g.text_direction,
                text_align=g.text_align,
                shaping_mode=g.shaping_mode,
                rtl_safe=g.rtl_safe,
                bidi_isolated_display=g.bidi_isolated_display,
                payload=dict(g.payload),
                anchor_norm=g.anchor_norm,
                is_placebo=True,
                original_start_ms=g.start_ms,
                original_end_ms=g.end_ms,
                placebo_offset_ms=p_start - g.start_ms,
            )
        )

    return GroundedGraphicsPlan(
        palette=palette,
        rtl_script=rtl_script,
        clean_arm=GraphicArmPlan(arm_kind="clean", graphics=()),
        annotated_arm=GraphicArmPlan(arm_kind="annotated", graphics=tuple(compiled)),
        placebo_arm=GraphicArmPlan(arm_kind="placebo", graphics=tuple(placebo_graphics)),
        suppressions=tuple(suppressions),
        verified_count=len(compiled),
        suppressed_count=len(suppressions),
    )
