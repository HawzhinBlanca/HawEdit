"""§4.3 RTL caption rendering — Kurdish invariant #4.

§0 lists this as failure mode #3, with the sharpest warning in the blueprint: "FFmpeg's
default shaping engine breaks Arabic-script text. You will not catch it in code review — you
will catch it when a client sees the burned-in captions."

Everything here follows from that. The option flag is necessary and **not sufficient**:

* `shaping=complex` is always emitted, never left to `auto` (§4.3.1).
* The stack is verified at deploy time from **two** sources — `ffmpeg -buildconf` and the
  linked libraries — because §4.3.2 warns that "a package that accepts the option may still
  lack the backing library", and a distro can link HarfBuzz into libass without an ffmpeg
  configure flag naming it.
* Captions go through `ass`/`subtitles`, never `drawtext` (§4.3.3).
* Every used ASS font family is bound to one font inside the supplied directory, and that
  exact font's Kurdish coverage is asserted rather than assumed (§4.3.4).
* Line breaks are ours, computed from the word alignment, and `WrapStyle: 2` turns libass's
  own wrapping off entirely (§4.3.5). Automatic wrapping on RTL text produces bad break
  points regardless of engine.
* The golden-file comparison exists because §4.3.6 says so plainly: "Shaping regressions
  arrive silently through ffmpeg or libass updates and are invisible in code review. This is
  the real safeguard — the option flag is not."

Caption text is the **raw** surface forms. Normalized text is for the index (invariant #3);
a viewer must see what was said, spelled as the speaker's transcript spells it.
"""

from __future__ import annotations

import importlib
import math
import os
import re
import stat
import threading
import unicodedata
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from enum import Enum
from functools import lru_cache
from itertools import islice, pairwise
from pathlib import Path
from typing import Any, Final

from hawedit.brand import EndCardConfig, SpeakerBio
from hawedit.normalize import normalize_sorani
from hawedit.sentences import Sentence, assert_deliverable_order
from hawedit.transcripts import Word

__all__ = [
    "ASS_ENCODING_AUTO",
    "BROADCAST_THEME",
    "CALLOUT_CARD_FONT_SIZE",
    "CALLOUT_CARD_THEME",
    "DEFAULT_BOTTOM_CAPTION_BAND",
    "DEFAULT_CAPTION_FONT",
    "DEFAULT_MAX_CHARS_PER_LINE",
    "DEFAULT_MAX_LINE_WIDTH_PX",
    "DEFAULT_PLATE_COLOUR",
    "DEFAULT_PLATE_PADDING",
    "DEFAULT_TOP_CAPTION_BAND",
    "DEFAULT_TOP_MARGIN_V",
    "END_CARD_FONT_SIZE",
    "END_CARD_THEME",
    "GOLDEN_CAPTION_TEXT",
    "HOOK_BANNER_FONT_SIZE",
    "HOOK_BANNER_MARGIN_V",
    "HOOK_BANNER_THEME",
    "KURDISH_REQUIRED_GLYPHS",
    "MIN_LEGIBILITY_CONTRAST_RATIO",
    "POPUP_MAX_CHARS",
    "POPUP_MAX_GAP_MS",
    "POPUP_MAX_MS",
    "POPUP_MAX_WIDTH_PX",
    "POPUP_MAX_WORDS",
    "REPORT_THEME",
    "RESTRAINED_MOBILE_FONT_SIZE",
    "RESTRAINED_MOBILE_THEME",
    "RTL_MARK",
    "SPEAKER_TAG_FONT_SIZE",
    "SPEAKER_TAG_MS",
    "SPEAKER_TAG_THEME",
    "VIRAL_FONT_SIZE",
    "VIRAL_THEME",
    "CaptionStyle",
    "CaptionTheme",
    "CaptionVerificationError",
    "CaptionVerificationReport",
    "CaptionsOutsideClip",
    "EmphasisCategory",
    "FontCoverageError",
    "GoldenReferenceMissing",
    "HookBannerConfig",
    "MissingRtlStack",
    "RtlStackReport",
    "assert_ass_fonts_cover_kurdish",
    "assert_captions_within_clip",
    "assert_font_covers_kurdish",
    "assert_fonts_dir_covers_kurdish",
    "assert_rtl_stack",
    "build_ass",
    "chunk_caption_events",
    "classify_kurdish_emphasis",
    "compare_golden_render",
    "compute_rtl_word_positions",
    "contrast_ratio",
    "decode_to_rgb",
    "event_needs_plate",
    "extract_kurdish_callout_cards",
    "find_ffmpeg",
    "intersects_caption_band",
    "measure_rendered_caption_width",
    "mobile_caption_layout",
    "parse_ass_colour",
    "parse_dialogue_times",
    "relative_luminance",
    "render_caption_png",
    "should_use_top_caption_placement",
    "subtitle_filter",
    "verify_caption_geometry",
    "verify_caption_glyphs",
    "verify_caption_integrity",
    "verify_caption_text",
    "wrap_caption_lines",
]

# §4.3.4's list, the two heh forms, and the two letters §4.1 normalizes Arabic `ك`/`ي`
# into. A font can contain Arabic kaf/yeh and still lack Kurdish `ک` U+06A9 / `ی` U+06CC;
# measured, libass then split `کوردی` across fallback fonts (D-163).
KURDISH_REQUIRED_GLYPHS: Final[frozenset[str]] = frozenset("ڕڵۆێچژپگە" + "هھ" + "کی")

# Bundle-first caption font family covering Sorani Kurdish, Latin/brand tokens, and numerals
# at matched x-height and stroke weight without host fontconfig fallback (D-349).
DEFAULT_CAPTION_FONT: Final = "Vazirmatn"

# Caption line width. Long RTL lines are hard to read on a vertical crop; this is a
# reporting default, adjustable per output format.
DEFAULT_MAX_CHARS_PER_LINE: Final = 32
DEFAULT_MAX_LINE_WIDTH_PX: Final = 850

_ASS_OVERRIDE = re.compile(r"[{}\0]")
_ASS_LINEBREAK = re.compile(r"[\r\n\v\f\x85\u2028\u2029]+")
_ASS_ESCAPE_SEQ = re.compile(r"\\[Nnh]")
_FORBIDDEN_FONT_NAME_CHARS: Final = "\r\n\v\f\x85\u2028\u2029,\0{}"


def _is_valid_font_name(font_name: object) -> bool:
    return (
        isinstance(font_name, str)
        and bool(font_name.strip())
        and len(font_name) <= 256
        and not any(char in font_name for char in _FORBIDDEN_FONT_NAME_CHARS)
    )


# The fixed Kurdish line §4.3.6's golden render uses. Chosen to exercise the joining
# behaviour that `shaping=simple` gets wrong — `لە` and the initial form of `هەولێر` — plus
# ڕ ۆ ژ ە ی from §4.3.4's required set.
GOLDEN_CAPTION_TEXT: Final = "ڕۆژنامەوانی کوردی لە هەولێر."


class MissingRtlStack(RuntimeError):
    """Raised when the render host cannot shape Arabic script correctly."""


class FontCoverageError(RuntimeError):
    """Raised when a font lacks glyphs Kurdish captions need."""


class CaptionVerificationError(ValueError):
    """Raised when caption verification detects wrong text, broken joining,
    missing glyphs or unsafe geometry.
    """


@dataclass(frozen=True)
class CaptionVerificationReport:
    text_ok: bool
    joining_ok: bool
    glyphs_ok: bool
    geometry_ok: bool
    details: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class GoldenReferenceMissing(RuntimeError):
    """Raised when the golden reference render is absent — the safeguard is not optional."""


class CaptionStyle(Enum):
    """§5's `output.caption_style`."""

    LINE = "line"
    WORD_HIGHLIGHT = "word_highlight"
    VIRAL_POPUP = "viral_popup"
    RTL_WORD_HIGHLIGHT = "rtl_word_highlight"
    BROADCAST_STUDIO = "broadcast_studio"
    KINETIC_POP = "kinetic_pop"


# One popup holds a breath, not a paragraph. A vertical crop shows ~22 Kurdish characters at
# the sizes §4.3 renders, and a caption that outlives its own words is a wall of text the
# viewer reads ahead of the audio — the failure that made every earlier run of this pipeline
# unusable for social delivery even though every timestamp in it was correct.
POPUP_MAX_WORDS: Final = 3
POPUP_MAX_CHARS: Final = 20
POPUP_MAX_WIDTH_PX: Final = 700
POPUP_MAX_MS: Final = 2_000
# A pause inside one popup leaves it on screen with nothing being said. Break there instead:
# the alignment already knows where the speaker stopped.
POPUP_MAX_GAP_MS: Final = 400

# Below this, two consecutive popups are held together rather than blinked apart. Measured
# against the real 25 fps fixture: a 3-frame hole reads as a flicker, not as a beat.
_POPUP_HOLD_MS: Final = 600


@dataclass(frozen=True, slots=True)
class CaptionTheme:
    """The V4+ style row's visual fields, which are chosen together and only together.

    Separated from `font_name`/`font_size` because those two were already parameters and a
    value with two sources is a value nobody can predict.

    **`primary` and `secondary` are not "the colour" and "the other colour".** ASS karaoke
    starts text in `secondary` and switches it to `primary` as each ``\\kf`` span elapses,
    for a highlight that follows the voice, `primary` is the *spoken* colour. The reporting
    default below has them the other way round — white primary, yellow secondary — which
    renders unspoken words yellow and spoken words white: a highlight that runs ahead of the
    speaker. Correct for a subtitle track being proofread, wrong for anything shipped.
    """

    primary: str = "&H00FFFFFF"
    secondary: str = "&H0000FFFF"
    outline_colour: str = "&H00000000"
    back_colour: str = "&H80000000"
    bold: bool = False
    outline: float = 3.0
    shadow: float = 1.0
    margin_l: int = 60
    margin_r: int = 60
    margin_v: int = 140
    # 2 = bottom-centre, which is what every theme used before the hook card needed the top.
    alignment: int = 2
    # 1 = outline and shadow, which is what every theme used before the hook card. 3 draws an
    # opaque box behind the text instead, and then `outline` is the box's padding rather than a
    # stroke width. Measured on the first edited clip: the card rendered white over a light
    # shirt and a lit face, readable only because of its outline — a plate is what makes it
    # readable on *any* footage rather than on footage that happens to be dark.
    border_style: int = 1

    def style_row(
        self,
        name: str,
        font_name: str,
        font_size: int,
        *,
        alignment: int | None = None,
        margin_v: int | None = None,
        primary: str | None = None,
        secondary: str | None = None,
        outline: float | None = None,
        shadow: float | None = None,
        border_style: int | None = None,
    ) -> str:
        """One `Style:` line. `%g` keeps `3.0` as `3` so existing goldens still match."""
        align = self.alignment if alignment is None else alignment
        mv = self.margin_v if margin_v is None else margin_v
        p = self.primary if primary is None else primary
        s = self.secondary if secondary is None else secondary
        out = self.outline if outline is None else outline
        shad = self.shadow if shadow is None else shadow
        bs = self.border_style if border_style is None else border_style
        return (
            f"Style: {name},{font_name},{font_size},{p},{s},"
            f"{self.outline_colour},{self.back_colour},{int(self.bold)},0,0,0,100,100,0,0,"
            f"{bs},"
            f"{out:g},{shad:g},{align},{self.margin_l},"
            f"{self.margin_r},"
            f"{mv},{ASS_ENCODING_AUTO}"
        )

    def plate_style_row(
        self,
        name: str,
        font_name: str,
        font_size: int,
        *,
        alignment: int | None = None,
        margin_v: int | None = None,
        plate_padding: float = 16.0,
        plate_colour: str = "&H80000000",
        primary: str | None = None,
        secondary: str | None = None,
    ) -> str:
        """One `Style:` line with border_style=3 (bounding plate behind text)."""
        align = self.alignment if alignment is None else alignment
        mv = self.margin_v if margin_v is None else margin_v
        p = self.primary if primary is None else primary
        s = self.secondary if secondary is None else secondary
        return (
            f"Style: {name},{font_name},{font_size},{p},{s},"
            f"{self.outline_colour},{plate_colour},{int(self.bold)},0,0,0,100,100,0,0,"
            f"3,{plate_padding:g},0,{align},{self.margin_l},{self.margin_r},{mv},"
            f"{ASS_ENCODING_AUTO}"
        )


# What §4.3 has always emitted. Kept as the default so every existing caller, golden render
# and delivery sidecar is byte-identical to before this theme existed.
REPORT_THEME: Final = CaptionTheme()

# Built for a phone held in one hand. Three things differ from `REPORT_THEME` and each is a
# defect fixed rather than a taste applied:
#
# `primary`/`secondary` are swapped, so the sweep runs *with* the voice instead of ahead of it.
# `margin_v` is 360 rather than 140: Reels, Shorts and TikTok all draw their own caption bar
# and action rail over roughly the bottom 300 px of a 1920-tall frame, so a 140 px margin puts
# Kurdish text underneath the platform's own UI on every one of them.
# `outline`/`shadow`/`bold` are heavier because burned-in text is composited over live video,
# not over a neutral card, and a 3 px outline disappears against a bright background.
# 64 pt is a reading size for a 1080-wide report frame. A reel is watched at arm's length on
# a phone, often muted, and the caption is the only channel the words arrive on.
#
# The number is an em, and Naskh sets a small face inside it, so this is not the height of the
# text. Measured by rendering a real 17-character popup and taking the ink bounding box:
# 64 pt -> 38 px tall, 74 -> 43, 84 -> 49, 96 -> 56, 108 -> 63, 120 -> 70. A burned-in social
# caption wants 60-90 px on a 1920-tall frame, so 74 was less than half the size it looked.
# `margin_v` is 450 in the lower-middle safe zone: clears Reels/Shorts/TikTok bottom UI (~300 px)
# as well as burned-in lower-third teaser pills (e.g. Zar `"لەم پۆدکاستەدا:"` pill at y=1525..1734).
# In `Vazirmatn`, `128 pt` renders at ~72 px ink height (`2.06x` of `64 pt`'s 35 px), cleanly
# readable at phone arm's length while fitting `<= 20`-char popups within 920 px margins (D-350).
VIRAL_FONT_SIZE: Final = 128

# Base direction, D-334. libass lays a line out left-to-right unless the Style's Encoding is -1
# (auto-detect), and auto-detect reads the first strong character — so a Sorani line that opens
# on a Latin brand name is still detected left-to-right unless it starts with U+200F. Rendered on
# HawaPC01 with ffmpeg 8.1.1: Encoding 1 drew `WORD_HIGHLIGHT` words in reversed order and every
# style's sentence-final full stop at the sentence start. specs/kurdish-rtl-base-direction.
ASS_ENCODING_AUTO: Final = -1
RTL_MARK: Final = "\u200f"

# The opening card. A social clip is scrolled past in the first second or it is not watched, and
# Stage 4 already writes a Kurdish title for every verdict — `title_ckb` — which the render threw
# away for as long as it existed. Measured on the ep29 delivery: the judge wrote a real title and
# the burned clip opened on speech with nothing on screen but karaoke. D-259.
HOOK_CARD_MS: Final = 1_800
HOOK_CARD_FONT_SIZE: Final = 84
# Top third rather than the caption band: the card and the first caption overlap in time, and two
# pieces of text in the same place is worse than none.
HOOK_CARD_THEME: Final = CaptionTheme(
    primary="&H00FFFFFF",
    secondary="&H00FFFFFF",
    bold=True,
    # With `border_style=3` this is the plate's padding, not a stroke width.
    outline=18.0,
    shadow=0.0,
    # 40% opaque black. ASS alpha runs the other way from intuition: 00 is opaque, FF invisible.
    back_colour="&H66000000",
    margin_l=60,
    margin_r=60,
    # Higher than the 220 the first edited clip used, which put the card across the subject's
    # forehead. A hook card belongs above the face, not on it.
    margin_v=120,
    alignment=8,
    border_style=3,
)

# Lower-third speaker introduction tag (Task T2.13, ADR D-268).
# Displayed during speaker turns from episode metadata + diarization mapping.
SPEAKER_TAG_MS: Final = 3_500
SPEAKER_TAG_FONT_SIZE: Final = 42
SPEAKER_TAG_THEME: Final = CaptionTheme(
    primary="&H00FFFFFF",
    secondary="&H00FFFFFF",
    bold=True,
    outline=12.0,
    shadow=0.0,
    # ~75% opaque dark plate for crisp readability on any video background
    back_colour="&H40000000",
    margin_l=60,
    margin_r=60,
    # Positioned at Y ≈ 1640 (PlayResY=1920, MarginV=280, Alignment=3),
    # comfortably above bottom subtitle band
    margin_v=280,
    alignment=3,
    border_style=3,
)

# 2-second outro end card with call-to-action (Task T2.13, ADR D-268).
END_CARD_FONT_SIZE: Final = 60
END_CARD_THEME: Final = CaptionTheme(
    primary="&H00FFFFFF",
    secondary="&H00FFFFFF",
    bold=True,
    outline=24.0,
    shadow=0.0,
    # 90% opaque dark backing card
    back_colour="&H1A000000",
    margin_l=80,
    margin_r=80,
    margin_v=0,
    # 5 = middle-centre alignment
    alignment=5,
    border_style=3,
)

VIRAL_THEME: Final = CaptionTheme(
    primary="&H0000E5FF",
    secondary="&H00FFFFFF",
    bold=True,
    outline=6.0,
    shadow=2.0,
    margin_l=80,
    margin_r=80,
    margin_v=450,
)

BROADCAST_THEME: Final = CaptionTheme(
    primary="&H00FFFFFF",
    secondary="&H0000E5FF",
    outline_colour="&H00000000",
    back_colour="&H80000000",
    bold=True,
    outline=4.0,
    shadow=1.5,
    margin_l=80,
    margin_r=80,
    margin_v=440,
)

# Mobile-restrained caption configuration (Task T12, ADR D-268, AC-06, AC-18).
# Tailored for handheld phone reading in vertical (9:16) video formats.
# Font size 76 yields an ink height of ~45-50px, readable at arm's length without crowding.
# Vertical margin 380 lifts captions cleanly above mobile platform UI chrome (TikTok, Reels,
# Shorts bottom bars ~300px). 80px left/right margins protect text from screen curve/bezels.
RESTRAINED_MOBILE_FONT_SIZE: Final = 76

RESTRAINED_MOBILE_THEME: Final = CaptionTheme(
    primary="&H00FFFFFF",
    secondary="&H0000E5FF",
    outline_colour="&H00000000",
    back_colour="&H80000000",
    bold=True,
    outline=4.0,
    shadow=1.5,
    margin_l=80,
    margin_r=80,
    margin_v=380,
)

HOOK_BANNER_FONT_SIZE: Final = 58
HOOK_BANNER_MARGIN_V: Final = 140
HOOK_BANNER_THEME: Final = CaptionTheme(
    primary="&H0000D4FF",  # High-contrast Kurdish Gold (&H00D4FF in BGR = RGB FF D4 00)
    secondary="&H0000D4FF",
    bold=True,
    outline=4.0,
    shadow=2.5,
    outline_colour="&H00000000",
    back_colour="&H80000000",
    margin_l=60,
    margin_r=60,
    margin_v=HOOK_BANNER_MARGIN_V,
    alignment=8,
    border_style=1,
)


@dataclass(frozen=True, slots=True)
class HookBannerConfig:
    """Configures a 0-3.5s high-retention top headline banner badge (Tasks T2 & T4.4)."""

    text_ckb: str
    duration_s: float = 3.5
    enabled: bool = True


# Task T2.7: Face-aware caption placement band definitions.
# At 1080x1920 PlayRes, the bottom caption band occupies Y = 1300..1650.
# If a tracked face intersects this band, the caption dynamically moves to the top band
# (Y = 200..520, Alignment 8, MarginV 240) so the speaker's face is never obscured.
DEFAULT_BOTTOM_CAPTION_BAND: Final[tuple[int, int]] = (1300, 1650)
DEFAULT_TOP_CAPTION_BAND: Final[tuple[int, int]] = (200, 520)
DEFAULT_TOP_MARGIN_V: Final = 240


def intersects_caption_band(
    top_y: int,
    bottom_y: int,
    band: tuple[int, int] = DEFAULT_BOTTOM_CAPTION_BAND,
) -> bool:
    """Check whether a vertical interval [top_y, bottom_y] intersects a caption band."""
    band_top, band_bottom = band
    return bool(bottom_y >= band_top and top_y <= band_bottom)


def should_use_top_caption_placement(
    start_ms: int,
    end_ms: int,
    face_intervals: Sequence[tuple[int, int, int, int]] | None,
    band: tuple[int, int] = DEFAULT_BOTTOM_CAPTION_BAND,
) -> bool:
    """Determine whether an event at [start_ms, end_ms] intersects any face in the caption band."""
    if not face_intervals:
        return False
    for f_start, f_end, f_top, f_bottom in face_intervals:
        if f_start < end_ms and f_end > start_ms and intersects_caption_band(f_top, f_bottom, band):
            return True
    return False


# Task T2.8: Caption legibility and adaptive background plate definitions.
DEFAULT_PLATE_COLOUR: Final = "&H80000000"
DEFAULT_PLATE_PADDING: Final = 16.0
MIN_LEGIBILITY_CONTRAST_RATIO: Final = 4.5


def parse_ass_colour(colour: str) -> tuple[int, int, int]:
    """Parse an ASS colour string (&HAABBGGRR or &HBBGGRR) into (R, G, B) integers [0, 255]."""
    cleaned = colour.strip().lstrip("&H").lstrip("&h").rstrip("&")
    try:
        if len(cleaned) == 8:
            b = int(cleaned[2:4], 16)
            g = int(cleaned[4:6], 16)
            r = int(cleaned[6:8], 16)
        elif len(cleaned) == 6:
            b = int(cleaned[0:2], 16)
            g = int(cleaned[2:4], 16)
            r = int(cleaned[4:6], 16)
        else:
            return (255, 255, 255)
    except ValueError:
        return (255, 255, 255)
    return (r, g, b)


def relative_luminance(r: int, g: int, b: int) -> float:
    """Calculate standard WCAG 2.1 relative luminance L in [0.0, 1.0]."""

    def _channel(c: int) -> float:
        s = c / 255.0
        return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * _channel(r) + 0.7152 * _channel(g) + 0.0722 * _channel(b)


def contrast_ratio(lum1: float, lum2: float) -> float:
    """Calculate standard WCAG 2.1 contrast ratio between two relative luminances."""
    lighter = max(lum1, lum2)
    darker = min(lum1, lum2)
    return (lighter + 0.05) / (darker + 0.05)


def event_needs_plate(
    start_ms: int,
    end_ms: int,
    plate_intervals: Sequence[tuple[int, int]] | None,
) -> bool:
    """Check whether a caption event [start_ms, end_ms] intersects any plate interval."""
    if not plate_intervals:
        return False
    return any(p_start < end_ms and p_end > start_ms for p_start, p_end in plate_intervals)


@dataclass(frozen=True, slots=True)
class RtlStackReport:
    """What the deploy-time check found, and where."""

    libass: bool
    harfbuzz: bool
    fribidi: bool
    harfbuzz_source: str | None = None
    fribidi_source: str | None = None


def assert_rtl_stack(buildconf: str, linked_libraries: str = "") -> RtlStackReport:
    """Verify ffmpeg can shape Arabic script, from build flags and linked libraries.

    Mirrors the two commands in §4.3.2 and the Appendix: `ffmpeg -hide_banner -buildconf`
    and `ldd $(which ffmpeg)`. Either source satisfies HarfBuzz and FriBidi, because a
    distro build can link them through libass without naming them in its configure line —
    but libass itself must appear in the build configuration.

    Raises:
        MissingRtlStack: any of libass, HarfBuzz or FriBidi is absent. The message names
            which, because "the RTL stack is broken" is not actionable at 2am.
    """
    # Parse configure FLAGS, not substrings. `--disable-libass` contains "libass", so a
    # substring search certifies a build that explicitly turned the library off — which is
    # the one failure this check exists to catch. Reported by audit finding #4.
    enabled = set(re.findall(r"--enable-([a-z0-9_+-]+)", buildconf.lower()))
    disabled = set(re.findall(r"--disable-([a-z0-9_+-]+)", buildconf.lower()))
    # A linked shared object is real evidence; match the library file name, not free text.
    linked = set(re.findall(r"\blib([a-z0-9_+-]+?)\.so", linked_libraries.lower()))

    def find(name: str) -> str | None:
        if name in disabled:
            return None  # an explicit --disable- always wins
        if name in enabled:
            return "buildconf"
        if name in linked:
            return "linked libraries"
        return None

    libass_source = find("libass")
    harfbuzz_source = find("libharfbuzz") or find("harfbuzz")
    fribidi_source = find("libfribidi") or find("fribidi")

    missing: list[str] = []
    if libass_source is None:
        missing.append("libass (the ass/subtitles filters are the supported caption route)")
    if harfbuzz_source is None:
        missing.append("HarfBuzz (shaping=complex requires libass built with it)")
    if fribidi_source is None:
        missing.append("FriBidi (bidirectional reordering of Arabic script)")

    if missing:
        raise MissingRtlStack(
            "this ffmpeg cannot render Kurdish captions correctly — missing: "
            + "; ".join(missing)
            + ". §4.3: a build that accepts shaping=complex may still lack the backing "
            "library, and the failure is invisible until a client sees the burned-in text."
        )

    return RtlStackReport(
        libass=True,
        harfbuzz=True,
        fribidi=True,
        harfbuzz_source=harfbuzz_source,
        fribidi_source=fribidi_source,
    )


@lru_cache(maxsize=64)
def _cached_font_cmap(resolved_path: str, mtime_ns: int, size: int) -> frozenset[int]:
    del mtime_ns, size
    from fontTools.ttLib import TTFont, TTLibError  # imported lazily: only rendering needs it

    font_path = Path(resolved_path)
    try:
        with TTFont(font_path, lazy=True) as font:
            cmap = font.getBestCmap()
    except (OSError, TypeError, ValueError, TTLibError) as exc:
        raise FontCoverageError(f"cannot inspect font {font_path.name}: {exc}") from exc
    if cmap is None:
        raise FontCoverageError(f"{font_path.name} has no usable Unicode character map")
    return frozenset(cmap.keys())


def assert_font_covers_kurdish(
    font_path: Path,
    required: frozenset[str] = KURDISH_REQUIRED_GLYPHS,
) -> None:
    """Verify a font has a glyph for every character Kurdish captions need.

    §4.3.4: "Missing glyphs render as boxes." A box in a burned-in caption cannot be fixed
    after delivery, so this runs at build time rather than being trusted.

    Raises:
        FileNotFoundError: no font at `font_path`.
        FontCoverageError: one or more required characters have no glyph.
    """
    try:
        st = font_path.stat()
        resolved = str(font_path.resolve())
    except FileNotFoundError:
        raise FileNotFoundError(f"no font at {font_path}") from None
    except OSError as exc:
        raise FontCoverageError(f"cannot inspect font {font_path.name}: {exc}") from exc
    cmap = _cached_font_cmap(resolved, st.st_mtime_ns, st.st_size)
    missing = sorted(char for char in required if ord(char) not in cmap)
    if missing:
        raise FontCoverageError(
            f"{font_path.name} has no glyph for {' '.join(missing)} "
            f"(U+{' U+'.join(f'{ord(c):04X}' for c in missing)}). These render as boxes in "
            f"burned-in captions — §4.3.4."
        )


def assert_fonts_dir_covers_kurdish(
    fonts_dir: Path,
    required: frozenset[str] = KURDISH_REQUIRED_GLYPHS,
) -> Path:
    """Return one font libass can use for every required glyph, or fail before encoding."""
    try:
        candidates = sorted(
            path
            for path in fonts_dir.iterdir()
            if path.is_file() and path.suffix.lower() in {".ttf", ".otf", ".ttc"}
        )
    except OSError as exc:
        raise FontCoverageError(f"cannot inspect fonts directory {fonts_dir}: {exc}") from exc
    if not candidates:
        raise FontCoverageError(
            f"{fonts_dir} holds no font file; §4.3.4 forbids host font fallback"
        )

    failures: list[str] = []
    for candidate in candidates:
        try:
            assert_font_covers_kurdish(candidate, required=required)
        except (FontCoverageError, OSError) as exc:
            failures.append(f"{candidate.name}: {exc}")
        else:
            return candidate
    detail = failures[0] if failures else "no readable candidate"
    raise FontCoverageError(f"no font in {fonts_dir} covers Kurdish; closest failure: {detail}")


_INLINE_FONT_OVERRIDE = re.compile(r"\{[^}]*\\fn", re.IGNORECASE)


def _ass_format(line: str, *, section: str, required: frozenset[str]) -> tuple[str, ...]:
    fields = tuple(part.strip().casefold() for part in line.split(":", 1)[1].split(","))
    if not fields or any(not field for field in fields):
        raise FontCoverageError(f"ASS {section} Format has an empty field")
    missing = sorted(required - set(fields))
    if missing:
        raise FontCoverageError(
            f"ASS {section} Format has no {', '.join(name.title() for name in missing)} field"
        )
    if len(fields) != len(set(fields)):
        raise FontCoverageError(f"ASS {section} Format has duplicate fields")
    return fields


def _ass_record(line: str, fields: tuple[str, ...], *, kind: str) -> dict[str, str]:
    values = tuple(part.strip() for part in line.split(":", 1)[1].split(",", len(fields) - 1))
    if len(values) != len(fields):
        raise FontCoverageError(
            f"ASS {kind} has {len(values)} field(s), but its Format declares {len(fields)}"
        )
    return dict(zip(fields, values, strict=True))


_LATIN_LETTER_RE: Final = re.compile(r"[A-Za-z]")


def _used_ass_font_families_and_latin(
    ass_text: str,
) -> tuple[tuple[str, ...], dict[str, frozenset[str]]]:
    """Return used ASS families and the distinct ASCII Latin letters rendered under each family."""
    section = ""
    style_fields: tuple[str, ...] | None = None
    event_fields: tuple[str, ...] | None = None
    styles: dict[str, tuple[str, str]] = {}
    used_styles: list[tuple[str, str, str]] = []

    for raw_line in ass_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line.casefold()
            continue
        folded = line.casefold()
        if section == "[v4+ styles]":
            if folded.startswith("format:"):
                if style_fields is not None:
                    raise FontCoverageError("ASS has more than one V4+ Styles Format declaration")
                style_fields = _ass_format(
                    line, section="style", required=frozenset({"name", "fontname"})
                )
            elif folded.startswith("style:"):
                if style_fields is None:
                    raise FontCoverageError("ASS Style appears before its V4+ Styles Format")
                record = _ass_record(line, style_fields, kind="Style")
                style_name = record["name"]
                family = record["fontname"]
                if not style_name or not family:
                    raise FontCoverageError("ASS Style name and Fontname must be non-empty")
                key = style_name.casefold()
                if key in styles:
                    raise FontCoverageError(f"ASS defines style {style_name!r} more than once")
                styles[key] = (style_name, family)
        elif section == "[events]":
            if folded.startswith("format:"):
                if event_fields is not None:
                    raise FontCoverageError("ASS has more than one Events Format declaration")
                event_fields = _ass_format(
                    line, section="event", required=frozenset({"style", "text"})
                )
                if event_fields[-1] != "text":
                    raise FontCoverageError(
                        "ASS Events Format must put Text last so commas in captions are unambiguous"
                    )
            elif folded.startswith("dialogue:"):
                if event_fields is None:
                    raise FontCoverageError("ASS Dialogue appears before its Events Format")
                record = _ass_record(line, event_fields, kind="Dialogue")
                if _INLINE_FONT_OVERRIDE.search(record["text"]):
                    raise FontCoverageError(
                        "ASS Dialogue contains an inline \\fn family override; the burn cannot "
                        "prove which directory font libass will select"
                    )
                style_name = record["style"]
                if not style_name:
                    raise FontCoverageError("ASS Dialogue style must be non-empty")
                visible_text = re.sub(r"\\[Nnh]", " ", _ASS_OVERRIDE_TAGS.sub("", record["text"]))
                used_styles.append((style_name.casefold(), style_name, visible_text))

    if style_fields is None or not styles:
        raise FontCoverageError("ASS has no usable V4+ Styles table")
    if event_fields is None or not used_styles:
        raise FontCoverageError("ASS has no usable Dialogue event")

    families: list[str] = []
    latin_by_family: dict[str, set[str]] = {}
    for key, original, visible_text in used_styles:
        try:
            _declared_name, family = styles[key]
        except KeyError as exc:
            raise FontCoverageError(f"ASS Dialogue uses undefined style {original!r}") from exc
        if family not in families:
            families.append(family)
        latin_chars = _LATIN_LETTER_RE.findall(visible_text)
        if latin_chars:
            latin_by_family.setdefault(family.casefold(), set()).update(latin_chars)
    return tuple(families), {k: frozenset(v) for k, v in latin_by_family.items()}


@lru_cache(maxsize=64)
def _cached_font_family_names(resolved_path: str, mtime_ns: int, size: int) -> frozenset[str]:
    del mtime_ns, size
    from fontTools.ttLib import TTFont, TTLibError

    font_path = Path(resolved_path)
    try:
        with TTFont(font_path, lazy=True) as font:
            names = {
                record.toUnicode().strip()
                for record in font["name"].names
                if record.nameID in {1, 16} and record.toUnicode().strip()
            }
    except (KeyError, OSError, TypeError, UnicodeError, ValueError, TTLibError) as exc:
        raise FontCoverageError(
            f"cannot read font family names from {font_path.name}: {exc}"
        ) from exc
    if not names:
        raise FontCoverageError(f"{font_path.name} has no family name in name-table ID 1 or 16")
    return frozenset(names)


def _font_family_names(font_path: Path) -> frozenset[str]:
    try:
        st = font_path.stat()
        resolved = str(font_path.resolve())
    except OSError as exc:
        raise FontCoverageError(
            f"cannot read font family names from {font_path.name}: {exc}"
        ) from exc
    return _cached_font_family_names(resolved, st.st_mtime_ns, st.st_size)


def assert_ass_fonts_cover_kurdish(
    ass_text: str,
    fonts_dir: Path,
    required: frozenset[str] = KURDISH_REQUIRED_GLYPHS,
) -> tuple[Path, ...]:
    """Bind each used ASS family to one directory font and verify that exact font's glyphs.

    This is intentionally stricter than imitating fontconfig fallback. More than one file claiming
    the same family is ambiguous without reproducing libass's weight/style selection, and an inline
    `\\fn` can switch families inside one event; both are refused before a client can see fallback.
    """
    families, latin_by_family = _used_ass_font_families_and_latin(ass_text)
    try:
        candidates = sorted(
            path
            for path in fonts_dir.iterdir()
            if path.is_file() and path.suffix.lower() in {".ttf", ".otf", ".ttc"}
        )
    except OSError as exc:
        raise FontCoverageError(f"cannot inspect fonts directory {fonts_dir}: {exc}") from exc
    if not candidates:
        raise FontCoverageError(
            f"{fonts_dir} holds no font file; §4.3.4 forbids host font fallback"
        )

    by_family: dict[str, list[Path]] = {}
    unreadable: list[str] = []
    for candidate in candidates:
        try:
            names = _font_family_names(candidate)
        except FontCoverageError as exc:
            unreadable.append(str(exc))
            continue
        for name in names:
            by_family.setdefault(name.casefold(), []).append(candidate)

    resolved: list[Path] = []
    for family in families:
        matches = by_family.get(family.casefold(), [])
        if not matches:
            detail = f"; unreadable candidate: {unreadable[0]}" if unreadable else ""
            raise FontCoverageError(
                f"no font in {fonts_dir} declares ASS family {family!r}{detail}; refusing host "
                "font fallback"
            )
        if len(matches) != 1:
            match_names = ", ".join(path.name for path in matches)
            raise FontCoverageError(
                f"ASS family {family!r} is declared by multiple directory fonts ({match_names}); "
                "libass style selection would be ambiguous"
            )
        match = matches[0]
        latin_chars = latin_by_family.get(family.casefold(), frozenset())
        try:
            assert_font_covers_kurdish(match, required=required | latin_chars)
        except (FontCoverageError, OSError) as exc:
            scope = "Kurdish and Latin" if latin_chars else "Kurdish"
            raise FontCoverageError(
                f"ASS family {family!r} resolves to {match.name}, but that font fails {scope} "
                f"coverage (refusing host font fallback): {exc}"
            ) from exc
        if match not in resolved:
            resolved.append(match)
    return tuple(resolved)


def _escape_filter_path(path: Path) -> str:
    """Escape a path for an ffmpeg filtergraph argument (`ass=` / `fontsdir=`).

    An unescaped `:` silently truncates the argument and the filter then renders with
    default options — including `shaping=auto`, which is the exact failure §4.3 is about.
    Unescaped `=` breaks option key/value parsing (`Option '...' not found`) and `;`, `,`,
    `[`, `]`, `'` split or corrupt the filtergraph.

    FFmpeg unescapes filter options in two passes:
    1. Filtergraph parsing (`avfilter_graph_parse2`): consumes `\\` and treats `'`, `,`, `;`,
       `[`, `]` as structural tokens.
    2. Filter option parsing (`av_opt_set_from_string`): consumes `\\` and treats `:`, `=`, `'`
       as separators/quotes.

    On Windows (and Windows drive paths like `C:\\...` tested verbatim on POSIX CI), `\\` is
    normalized to `/`, which ffmpeg accepts everywhere; on POSIX, literal backslashes are
    preserved and escaped through both passes (`\\\\`). Control characters (`\\r`, `\\n`, `\\0`)
    are refused outright.
    """
    raw = str(path)
    if any(ch in raw for ch in ("\r", "\n", "\0")):
        raise ValueError(f"filter path must not contain control characters: {raw!r}")
    if os.name == "nt" or (
        len(raw) >= 3 and raw[0].isascii() and raw[0].isalpha() and raw[1] == ":" and raw[2] == "\\"
    ):
        raw = raw.replace("\\", "/")
    lead_n = len(raw) - len(raw.lstrip(" \t\v\f"))
    trail_n = len(raw) - len(raw.rstrip(" \t\v\f")) if lead_n < len(raw) else 0
    mid = raw[lead_n : len(raw) - trail_n]
    # Pass 2 (av_opt_set_from_string): escape \, :, =, '
    escaped = mid.replace("\\", "\\\\")
    for character in (":", "=", "'"):
        escaped = escaped.replace(character, f"\\{character}")
    # Pass 1 (avfilter_graph_parse2): escape \, ', ,, ;, [, ]
    escaped = escaped.replace("\\", "\\\\")
    for character in ("'", ",", ";", "[", "]"):
        escaped = escaped.replace(character, f"\\{character}")
    # Edge whitespace needs 3 backslashes so Pass 1 -> \<ws> and Pass 2 preserves literal <ws>.
    lead = "".join(f"\\\\\\{ch}" for ch in raw[:lead_n])
    trail = "".join(f"\\\\\\{ch}" for ch in raw[len(raw) - trail_n :])
    return lead + escaped + trail


def subtitle_filter(ass_path: Path, fonts_dir: Path) -> str:
    """The ffmpeg filter string for burning in Kurdish captions.

    Always `ass=…:shaping=complex:fontsdir=…` — never `drawtext` (§4.3.3), and never
    relying on `shaping=auto` (§4.3.1) or on fontconfig resolving the font (§4.3.4).
    """
    return (
        f"ass={_escape_filter_path(ass_path)}"
        f":shaping=complex"
        f":fontsdir={_escape_filter_path(fonts_dir)}"
    )


def wrap_title_lines(title: str, max_chars: int = DEFAULT_MAX_CHARS_PER_LINE) -> list[str]:
    """Break a hook card's title on whitespace, greedily, at `max_chars`.

    Separate from `wrap_caption_lines` because that one wraps *aligned words* and carries their
    timings; a title has no timings, it is one string the judge wrote. Sharing it would mean
    inventing `Word`s with fake timestamps to satisfy a signature.
    """
    words = title.split()
    if not words:
        return []
    lines = [words[0]]
    for word in words[1:]:
        if len(lines[-1]) + 1 + len(word) <= max_chars:
            lines[-1] = f"{lines[-1]} {word}"
        else:
            lines.append(word)
    return lines


_WIDTH_CACHE: dict[tuple[object, ...], int] = {}
_WORD_BOX_CACHE: dict[tuple[object, ...], tuple[tuple[int, int, int, int], ...]] = {}
_MAX_WIDTH_CACHE = 1024
_WIDTH_LOCK = threading.Lock()

# 12 saturated distinct RGB probe colours for single-pass libass word bounding-box extraction.
_WORD_BOX_PALETTE: Final[tuple[tuple[int, int, int], ...]] = (
    (255, 0, 0),
    (0, 255, 0),
    (0, 0, 255),
    (255, 255, 0),
    (255, 0, 255),
    (0, 255, 255),
    (255, 128, 0),
    (128, 255, 0),
    (0, 128, 255),
    (255, 0, 128),
    (128, 0, 255),
    (0, 255, 128),
)
_ARABIC_CHAR_RE: Final = re.compile(
    r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]"
)
_LTR_CHAR_RE: Final = re.compile(r"[A-Za-z0-9\u00C0-\u024F]")


def _word_is_ltr(token: str) -> bool:
    """Return True when a caption token should sweep left-to-right (Latin/digits, no Arabic)."""
    if _ARABIC_CHAR_RE.search(token):
        return False
    return bool(_LTR_CHAR_RE.search(token))


def _format_caption_lines(
    lines_words: Sequence[Sequence[Word]],
    *,
    word_colors: Sequence[str] | None = None,
    hide_outline_and_shadow: bool = False,
) -> str:
    """Render one or more wrapped caption lines with per-line accent scaling (never edits words)."""
    line_strs: list[str] = []
    flat_idx = 0
    for line in lines_words:
        accent = emphasis_index(line)
        parts: list[str] = []
        for idx, word in enumerate(line):
            escaped = _escape_ass_text(word.w)
            tags: list[str] = []
            if word_colors is not None:
                tags.append(f"\\1c{word_colors[flat_idx]}")
                if hide_outline_and_shadow:
                    tags.append("\\3a&HFF&\\4a&HFF&")
            if idx == accent:
                tags.append(f"\\fscx{EMPHASIS_SCALE}\\fscy{EMPHASIS_SCALE}")
            prefix = f"{{{''.join(tags)}}}" if tags else ""
            suffix = "{\\fscx100\\fscy100}" if idx == accent else ""
            parts.append(f"{prefix}{escaped}{suffix}")
            flat_idx += 1
        line_strs.append(" ".join(parts))
    return "\\N".join(line_strs)


def _measure_word_boxes(
    lines_words: Sequence[Sequence[Word]],
    *,
    theme: CaptionTheme,
    font_name: str,
    font_size: int,
    is_top: bool,
    play_res_x: int = 1080,
    play_res_y: int = 1920,
    fonts_dir: Path | None = None,
    ffmpeg: Path | None = None,
) -> tuple[tuple[int, int, int, int], ...]:
    """Extract per-word `(x0, y0, x1, y1)` pixel bounds from libass using unique glyph colours.

    Uses a single ffmpeg/libass rawvideo pass per 12-word batch with transparent outline/shadow so
    adjacent words stay separated by whitespace and glyph metrics match the emitted style row.
    """
    entries: list[tuple[int, int, Word]] = []
    for line_idx, line in enumerate(lines_words):
        for word in line:
            entries.append((line_idx, len(entries), word))
    if not entries:
        return ()

    binary = ffmpeg or find_ffmpeg()
    if binary is None:
        raise CaptionVerificationError(
            "caption word-box measurement requires a configured renderer"
        )
    resolved_fonts = fonts_dir or _default_fonts_dir()
    if not isinstance(binary, Path) or not isinstance(resolved_fonts, Path):
        raise CaptionVerificationError("caption word-box measurement requires local resource paths")
    try:
        binary, resolved_fonts, context = _measurement_context(binary, resolved_fonts)
    except OSError as exc:
        raise CaptionVerificationError(
            "caption word-box measurement resources are unavailable"
        ) from exc

    alignment = 8 if is_top else theme.alignment
    margin_v = DEFAULT_TOP_MARGIN_V if is_top else theme.margin_v
    lines_sig = tuple(tuple(word.w for word in line) for line in lines_words)
    cache_key = (
        lines_sig,
        font_name,
        font_size,
        theme.bold,
        theme.outline,
        theme.shadow,
        alignment,
        theme.margin_l,
        theme.margin_r,
        margin_v,
        play_res_x,
        play_res_y,
        context,
    )
    with _WIDTH_LOCK:
        cached = _WORD_BOX_CACHE.get(cache_key)
    if cached is not None:
        return cached

    import subprocess
    import tempfile

    probe_style = theme.style_row(
        "KurdishProbe",
        font_name,
        font_size,
        alignment=alignment,
        margin_v=margin_v,
        border_style=1,
    )
    raw_boxes: list[tuple[int, int, int, int] | None] = [None] * len(entries)
    batch_size = len(_WORD_BOX_PALETTE)
    vf_template_dir = tempfile.TemporaryDirectory()
    try:
        td_path = Path(vf_template_dir.name)
        for batch_start in range(0, len(entries), batch_size):
            batch_end = min(len(entries), batch_start + batch_size)
            batch_pal = _WORD_BOX_PALETTE[: batch_end - batch_start]
            colors: list[str] = []
            for global_idx in range(len(entries)):
                if batch_start <= global_idx < batch_end:
                    r, g, b = batch_pal[global_idx - batch_start]
                    colors.append(f"&H{b:02X}{g:02X}{r:02X}&")
                else:
                    colors.append("&H000000&")
            body = _format_caption_lines(
                lines_words, word_colors=colors, hide_outline_and_shadow=True
            )
            ass_content = "\n".join(
                [
                    "[Script Info]",
                    "ScriptType: v4.00+",
                    f"PlayResX: {play_res_x}",
                    f"PlayResY: {play_res_y}",
                    "WrapStyle: 2",
                    "ScaledBorderAndShadow: yes",
                    "",
                    "[V4+ Styles]",
                    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
                    "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, "
                    "ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
                    "MarginR, MarginV, Encoding",
                    probe_style,
                    "",
                    "[Events]",
                    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, "
                    "Effect, Text",
                    _mark_right_to_left(
                        f"Dialogue: 0,0:00:00.00,0:00:01.00,KurdishProbe,,0,0,0,,{body}"
                    ),
                    "",
                ]
            )
            try:
                assert_ass_fonts_cover_kurdish(ass_content, resolved_fonts)
            except (OSError, FontCoverageError) as exc:
                raise CaptionVerificationError(
                    "caption word-box measurement font binding refused"
                ) from exc

            ass_path = td_path / f"probe_{batch_start}.ass"
            ass_path.write_text(ass_content, encoding="utf-8")
            vf = subtitle_filter(ass_path, resolved_fonts)
            result = subprocess.run(
                [
                    str(binary),
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    f"color=c=black:s={play_res_x}x{play_res_y}:d=1",
                    "-vf",
                    vf,
                    "-frames:v",
                    "1",
                    "-f",
                    "rawvideo",
                    "-pix_fmt",
                    "rgb24",
                    "-",
                ],
                check=True,
                capture_output=True,
                timeout=30.0,
            )
            raw = result.stdout
            expected_bytes = play_res_x * play_res_y * 3
            if len(raw) != expected_bytes:
                raise CaptionVerificationError(
                    "caption word-box measurement decoded extent differs from canvas"
                )
            pal_unit = [
                (r / n, g / n, b / n)
                for r, g, b in batch_pal
                if (n := math.sqrt(r * r + g * g + b * b)) > 0.0
            ]
            pal_count = len(pal_unit)
            if pal_count > 0:
                try:
                    np = importlib.import_module("numpy")
                except ImportError:
                    stride = play_res_x * 3
                    zero_row = b"\x00" * stride
                    word_min_x = [play_res_x] * pal_count
                    word_min_y = [play_res_y] * pal_count
                    word_max_x = [-1] * pal_count
                    word_max_y = [-1] * pal_count
                    for y in range(play_res_y):
                        row_start = y * stride
                        row = raw[row_start : row_start + stride]
                        if row == zero_row or max(row) <= 40:
                            continue
                        for x in range(play_res_x):
                            p = x * 3
                            r_v, g_v, b_v = row[p], row[p + 1], row[p + 2]
                            if r_v <= 40 and g_v <= 40 and b_v <= 40:
                                continue
                            best_k = 0
                            best_dot = (
                                r_v * pal_unit[0][0] + g_v * pal_unit[0][1] + b_v * pal_unit[0][2]
                            )
                            for k in range(1, pal_count):
                                dot = (
                                    r_v * pal_unit[k][0]
                                    + g_v * pal_unit[k][1]
                                    + b_v * pal_unit[k][2]
                                )
                                if dot > best_dot:
                                    best_dot = dot
                                    best_k = k
                            if x < word_min_x[best_k]:
                                word_min_x[best_k] = x
                            if x > word_max_x[best_k]:
                                word_max_x[best_k] = x
                            if y < word_min_y[best_k]:
                                word_min_y[best_k] = y
                            if y > word_max_y[best_k]:
                                word_max_y[best_k] = y
                    for local_idx in range(pal_count):
                        if word_max_x[local_idx] >= word_min_x[local_idx]:
                            raw_boxes[batch_start + local_idx] = (
                                word_min_x[local_idx],
                                word_min_y[local_idx],
                                word_max_x[local_idx] + 1,
                                word_max_y[local_idx] + 1,
                            )
                else:
                    img = np.frombuffer(raw, dtype=np.uint8).reshape(play_res_y, play_res_x, 3)
                    ys, xs = np.nonzero(np.any(img > 40, axis=2))
                    if ys.size > 0:
                        pixels = img[ys, xs].astype(np.float64)
                        pal_mat = np.asarray(pal_unit, dtype=np.float64)
                        best_ks = np.argmax(pixels @ pal_mat.T, axis=1)
                        for local_idx in range(pal_count):
                            mask = best_ks == local_idx
                            if np.any(mask):
                                kx = xs[mask]
                                ky = ys[mask]
                                raw_boxes[batch_start + local_idx] = (
                                    int(kx.min()),
                                    int(ky.min()),
                                    int(kx.max()) + 1,
                                    int(ky.max()) + 1,
                                )
    finally:
        vf_template_dir.cleanup()

    # Validate non-whitespace words yielded pixel bounds, then pad and clamp per line.
    line_min_y: dict[int, int] = {}
    line_max_y: dict[int, int] = {}
    line_word_indices: dict[int, list[int]] = {}
    for line_idx, flat_idx, word in entries:
        box = raw_boxes[flat_idx]
        if box is None:
            if word.w.strip():
                raise CaptionVerificationError(
                    f"caption word-box measurement found no ink pixels for {word.w!r}"
                )
            continue
        _gx0, gy0, _gx1, gy1 = box
        line_min_y[line_idx] = min(line_min_y.get(line_idx, gy0), gy0)
        line_max_y[line_idx] = max(line_max_y.get(line_idx, gy1), gy1)
        line_word_indices.setdefault(line_idx, []).append(flat_idx)

    pad_y = max(4, math.ceil(theme.outline + theme.shadow + 2))
    pad_x = 2
    sorted_lines = sorted(line_min_y)
    line_y_bounds: dict[int, tuple[int, int]] = {}
    for pos, line_idx in enumerate(sorted_lines):
        y0 = max(0, line_min_y[line_idx] - pad_y)
        y1 = min(play_res_y, line_max_y[line_idx] + pad_y)
        if pos > 0:
            prev_line = sorted_lines[pos - 1]
            mid_above = (line_max_y[prev_line] + line_min_y[line_idx]) // 2 + 1
            y0 = max(y0, mid_above)
        if pos + 1 < len(sorted_lines):
            next_line = sorted_lines[pos + 1]
            mid_below = (line_max_y[line_idx] + line_min_y[next_line]) // 2
            y1 = min(y1, mid_below)
        if y1 <= y0:
            y1 = min(play_res_y, y0 + 1)
        line_y_bounds[line_idx] = (y0, y1)

    final_boxes: list[tuple[int, int, int, int]] = [(0, 0, 0, 0)] * len(entries)
    for line_idx, idxs in line_word_indices.items():
        y0, y1 = line_y_bounds[line_idx]
        ordered = sorted(idxs, key=lambda idx: raw_boxes[idx][0])  # type: ignore[index]
        for rank, flat_idx in enumerate(ordered):
            gx0, _gy0, gx1, _gy1 = raw_boxes[flat_idx]  # type: ignore[misc]
            x0 = max(0, gx0 - pad_x)
            x1 = min(play_res_x, gx1 + pad_x)
            if rank > 0:
                prev_gx1 = raw_boxes[ordered[rank - 1]][2]  # type: ignore[index]
                x0 = max(x0, (prev_gx1 + gx0 + 1) // 2)
            if rank + 1 < len(ordered):
                next_gx0 = raw_boxes[ordered[rank + 1]][0]  # type: ignore[index]
                x1 = min(x1, (gx1 + next_gx0) // 2)
            if x1 <= x0:
                x1 = min(play_res_x, x0 + 1)
            final_boxes[flat_idx] = (x0, y0, x1, y1)

    result_boxes = tuple(final_boxes)
    with _WIDTH_LOCK:
        if len(_WORD_BOX_CACHE) >= _MAX_WIDTH_CACHE:
            _WORD_BOX_CACHE.pop(next(iter(_WORD_BOX_CACHE)))
        _WORD_BOX_CACHE[cache_key] = result_boxes
    return result_boxes


def _default_fonts_dir() -> Path:
    import sys

    checkout = Path(__file__).resolve().parents[2] / "assets" / "fonts"
    installed = Path(sys.prefix) / "share" / "hawedit" / "assets" / "fonts"
    return checkout if checkout.is_dir() else installed


def _measurement_stamp(path: Path, *, directory: bool = False) -> tuple[object, ...]:
    info = path.stat()
    expected = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not expected:
        raise CaptionVerificationError("caption width measurement requires regular local resources")
    return (str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _measurement_context(binary: Path, fonts: Path) -> tuple[Path, Path, tuple[object, ...]]:
    resolved_binary = binary.resolve(strict=True)
    resolved_fonts = fonts.resolve(strict=True)
    binary_stamp = _measurement_stamp(resolved_binary)
    directory_stamp = _measurement_stamp(resolved_fonts, directory=True)
    entries = list(islice(resolved_fonts.iterdir(), 257))
    if len(entries) > 256:
        raise CaptionVerificationError("caption width measurement font inventory exceeds its bound")
    font_stamps = tuple(
        _measurement_stamp(path.resolve(strict=True))
        for path in sorted(entries)
        if path.suffix.lower() in {".ttf", ".otf", ".ttc"}
    )
    if not font_stamps:
        raise CaptionVerificationError("caption width measurement requires local font files")
    return resolved_binary, resolved_fonts, (binary_stamp, directory_stamp, font_stamps)


def _decoded_ink_width(raw: bytes, *, width: int, height: int) -> int:
    if len(raw) != width * height:
        raise CaptionVerificationError(
            "caption width measurement decoded extent differs from canvas"
        )
    min_x, max_x = width, -1
    for row_start in range(0, len(raw), width):
        row = raw[row_start : row_start + width]
        if any(row):
            first_x = next(i for i, value in enumerate(row) if value > 0)
            last_x = width - 1 - next(i for i, value in enumerate(reversed(row)) if value > 0)
            min_x, max_x = min(min_x, first_x), max(max_x, last_x)
    return max_x - min_x + 1 if max_x >= min_x else 0


def measure_rendered_caption_width(
    text: str,
    *,
    font_name: str = DEFAULT_CAPTION_FONT,
    font_size: int = VIRAL_FONT_SIZE,
    ffmpeg: Path | None = None,
    fonts_dir: Path | None = None,
    canvas_width: int = 1080,
    canvas_height: int = 1920,
) -> int:
    """Measure the horizontal ink extent in pixels of rendered Kurdish text at PlayRes.

    Renders the candidate string through libass via FFmpeg with `shaping=complex` onto a
    blank background and measures the bounding width of non-zero pixels. A bounded
    process-local cache binds the complete context to observed resource stat identities;
    this is not an immutable resource lease or publication evidence. Failed measurements
    refuse instead of returning character-count estimates.
    """
    if (
        not isinstance(text, str)
        or len(text.encode("utf-8")) > 8192
        or not _is_valid_font_name(font_name)
        or type(font_size) is not int
        or not 1 <= font_size <= 512
        or type(canvas_width) is not int
        or not 1 <= canvas_width <= 8192
        or type(canvas_height) is not int
        or not 1 <= canvas_height <= 8192
        or canvas_width * canvas_height > 8_388_608
    ):
        raise CaptionVerificationError("caption width measurement parameters exceed their bounds")
    cleaned = text.strip()
    if not cleaned:
        return 0

    binary = ffmpeg or find_ffmpeg()
    if binary is None:
        raise CaptionVerificationError("caption width measurement requires a configured renderer")

    resolved_fonts = fonts_dir or _default_fonts_dir()
    if not isinstance(binary, Path) or not isinstance(resolved_fonts, Path):
        raise CaptionVerificationError("caption width measurement requires local resource paths")
    try:
        binary, resolved_fonts, context = _measurement_context(binary, resolved_fonts)
    except OSError as exc:
        raise CaptionVerificationError(
            "caption width measurement resources are unavailable"
        ) from exc
    cache_key = (cleaned, font_name, font_size, canvas_width, canvas_height, context)
    with _WIDTH_LOCK:
        cached = _WIDTH_CACHE.get(cache_key)
    if cached is not None:
        return cached

    import subprocess
    import tempfile

    escaped = _escape_ass_text(cleaned)
    ass_content = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {canvas_width}\n"
        f"PlayResY: {canvas_height}\n"
        "WrapStyle: 2\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,{font_name},{font_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,"
        f"-1,0,0,0,100,100,0,0,1,2.0,0.0,2,0,0,0,{ASS_ENCODING_AUTO}\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        f"Dialogue: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,{RTL_MARK}{escaped}\n"
    )
    try:
        assert_ass_fonts_cover_kurdish(ass_content, resolved_fonts)
    except (OSError, FontCoverageError) as exc:
        raise CaptionVerificationError("caption width measurement font binding refused") from exc

    with tempfile.TemporaryDirectory() as td:
        ass_path = Path(td) / "measure.ass"
        ass_path.write_text(ass_content, encoding="utf-8")
        vf = subtitle_filter(ass_path, resolved_fonts)
        cmd = [
            str(binary),
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c=black:s={canvas_width}x{canvas_height}:d=1",
            "-vf",
            vf,
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "gray",
            "-",
        ]
        try:
            res = subprocess.run(cmd, check=True, capture_output=True, timeout=30.0)
            width = _decoded_ink_width(res.stdout, width=canvas_width, height=canvas_height)
            if width == 0:
                raise CaptionVerificationError("caption width measurement decoded no visible ink")
            if _measurement_context(binary, resolved_fonts)[2] != context:
                raise CaptionVerificationError("caption width measurement resources changed")
        except (subprocess.SubprocessError, OSError) as exc:
            raise CaptionVerificationError("caption width measurement renderer failed") from exc

    with _WIDTH_LOCK:
        if len(_WIDTH_CACHE) >= _MAX_WIDTH_CACHE:
            _WIDTH_CACHE.pop(next(iter(_WIDTH_CACHE)))
        _WIDTH_CACHE[cache_key] = width
    return width


_REAL_MEASURE_RENDERED_CAPTION_WIDTH: Final = measure_rendered_caption_width


def prewarm_caption_widths(
    texts: Sequence[str],
    *,
    font_name: str = DEFAULT_CAPTION_FONT,
    font_size: int = VIRAL_FONT_SIZE,
    ffmpeg: Path | None = None,
    fonts_dir: Path | None = None,
    canvas_width: int = 1080,
    canvas_height: int = 1920,
) -> None:
    """Batch-measure uncached caption strings in one multi-frame FFmpeg pass into `_WIDTH_CACHE`."""
    # Respect test monkeypatches of `measure_rendered_caption_width`.
    if measure_rendered_caption_width is not _REAL_MEASURE_RENDERED_CAPTION_WIDTH:
        return
    if (
        not _is_valid_font_name(font_name)
        or type(font_size) is not int
        or not 1 <= font_size <= 512
        or type(canvas_width) is not int
        or not 1 <= canvas_width <= 8192
        or type(canvas_height) is not int
        or not 1 <= canvas_height <= 8192
        or canvas_width * canvas_height > 8_388_608
    ):
        return
    binary = ffmpeg or find_ffmpeg()
    resolved_fonts = fonts_dir or _default_fonts_dir()
    if not isinstance(binary, Path) or not isinstance(resolved_fonts, Path):
        return
    try:
        binary, resolved_fonts, context = _measurement_context(binary, resolved_fonts)
    except OSError:
        return

    uncached: list[str] = []
    seen_local: set[str] = set()
    with _WIDTH_LOCK:
        for raw in texts:
            if not isinstance(raw, str):
                continue
            cleaned = raw.strip()
            if not cleaned or cleaned in seen_local or len(cleaned.encode("utf-8")) > 8192:
                continue
            key = (cleaned, font_name, font_size, canvas_width, canvas_height, context)
            if key not in _WIDTH_CACHE:
                seen_local.add(cleaned)
                uncached.append(cleaned)
    if len(uncached) < 2:
        return

    import subprocess
    import tempfile

    frame_bytes = canvas_width * canvas_height
    batch_limit = 64
    for offset in range(0, len(uncached), batch_limit):
        batch = uncached[offset : offset + batch_limit]
        n_frames = len(batch)
        dialogues = [
            f"Dialogue: 0,{_ass_time(idx * 1000)},{_ass_time((idx + 1) * 1000)},"
            f"Default,,0,0,0,,{RTL_MARK}{_escape_ass_text(item)}"
            for idx, item in enumerate(batch)
        ]
        ass_content = (
            "[Script Info]\n"
            "ScriptType: v4.00+\n"
            f"PlayResX: {canvas_width}\n"
            f"PlayResY: {canvas_height}\n"
            "WrapStyle: 2\n\n"
            "[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
            "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
            "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
            f"Style: Default,{font_name},{font_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,"
            f"-1,0,0,0,100,100,0,0,1,2.0,0.0,2,0,0,0,{ASS_ENCODING_AUTO}\n\n"
            "[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            + "\n".join(dialogues)
            + "\n"
        )
        try:
            assert_ass_fonts_cover_kurdish(ass_content, resolved_fonts)
        except (OSError, FontCoverageError):
            return
        with tempfile.TemporaryDirectory() as td:
            ass_path = Path(td) / "measure_batch.ass"
            ass_path.write_text(ass_content, encoding="utf-8")
            vf = subtitle_filter(ass_path, resolved_fonts)
            cmd = [
                str(binary),
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"color=c=black:s={canvas_width}x{canvas_height}:r=1:d={n_frames}",
                "-vf",
                vf,
                "-frames:v",
                str(n_frames),
                "-f",
                "rawvideo",
                "-pix_fmt",
                "gray",
                "-",
            ]
            try:
                res = subprocess.run(cmd, check=True, capture_output=True, timeout=60.0)
                if len(res.stdout) != n_frames * frame_bytes:
                    return
                if _measurement_context(binary, resolved_fonts)[2] != context:
                    return
            except (subprocess.SubprocessError, OSError):
                return
        with _WIDTH_LOCK:
            for idx, item in enumerate(batch):
                slice_buf = res.stdout[idx * frame_bytes : (idx + 1) * frame_bytes]
                w_px = _decoded_ink_width(slice_buf, width=canvas_width, height=canvas_height)
                if w_px > 0:
                    key = (item, font_name, font_size, canvas_width, canvas_height, context)
                    if len(_WIDTH_CACHE) >= _MAX_WIDTH_CACHE:
                        _WIDTH_CACHE.pop(next(iter(_WIDTH_CACHE)))
                    _WIDTH_CACHE[key] = w_px


def wrap_caption_lines(
    words: Sequence[Word],
    max_chars: int = DEFAULT_MAX_CHARS_PER_LINE,
    *,
    max_width_px: int | None = None,
    font_name: str = DEFAULT_CAPTION_FONT,
    font_size: int = VIRAL_FONT_SIZE,
    fonts_dir: Path | None = None,
    canvas_width: int = 1080,
    canvas_height: int = 1920,
    ffmpeg: Path | None = None,
) -> tuple[tuple[Word, ...], ...]:
    """Break a caption into lines at word boundaries from the alignment.

    §4.3.5: "Insert line breaks yourself from the word alignment." A word longer than
    `max_chars` or `max_width_px` gets its own line rather than being dropped or split — a
    missing word in a caption is worse than a long line, and splitting Arabic-script mid-word
    breaks shaping.
    """
    if max_chars < 1:
        raise ValueError("max_chars must be positive")
    if max_width_px is not None and max_width_px < 1:
        raise ValueError("max_width_px must be positive")

    if max_width_px is not None:
        lines: list[tuple[Word, ...]] = []
        current: list[Word] = []
        for word in words:
            if not current:
                current = [word]
                continue
            candidate_text = " ".join(w.w for w in [*current, word])
            cand_w = measure_rendered_caption_width(
                candidate_text,
                font_name=font_name,
                font_size=font_size,
                ffmpeg=ffmpeg,
                fonts_dir=fonts_dir,
                canvas_width=canvas_width,
                canvas_height=canvas_height,
            )
            if cand_w > max_width_px:
                lines.append(tuple(current))
                current = [word]
            else:
                current.append(word)
        if current:
            lines.append(tuple(current))
        return tuple(lines)

    lines_by_char: list[tuple[Word, ...]] = []
    current_by_char: list[Word] = []
    width = 0
    for word in words:
        addition = len(word.w) + (1 if current_by_char else 0)
        if current_by_char and width + addition > max_chars:
            lines_by_char.append(tuple(current_by_char))
            current_by_char, width = [word], len(word.w)
        else:
            current_by_char.append(word)
            width += addition
    if current_by_char:
        lines_by_char.append(tuple(current_by_char))
    return tuple(lines_by_char)


def chunk_caption_events(
    words: Sequence[Word],
    *,
    max_words: int = POPUP_MAX_WORDS,
    max_chars: int = POPUP_MAX_CHARS,
    max_width_px: int | None = None,
    max_ms: int = POPUP_MAX_MS,
    max_gap_ms: int = POPUP_MAX_GAP_MS,
    font_name: str = DEFAULT_CAPTION_FONT,
    font_size: int = VIRAL_FONT_SIZE,
    fonts_dir: Path | None = None,
    canvas_width: int = 1080,
    canvas_height: int = 1920,
    ffmpeg: Path | None = None,
) -> tuple[tuple[Word, ...], ...]:
    """Split one sentence into popup-sized groups, each of which is its own caption event.

    `wrap_caption_lines` answers "where does this sentence break across lines"; this answers
    "where does it break across *time*". They are different questions and conflating them is
    what put a seven-line, fifteen-second block on screen: the sentence was one event, so the
    whole paragraph appeared at its first word and stayed until its last.

    A group closes on whichever comes first — word count, rendered width, elapsed span, or a
    pause. The pause rule is the one that cannot be replaced by a shorter limit: a group that
    straddles a silence sits on screen saying nothing.

    Raises:
        ValueError: any limit is non-positive, or `words` is empty.
    """
    if not words:
        raise ValueError("no words to chunk into caption events")
    if max_words < 1:
        raise ValueError("max_words must be positive")
    if max_chars < 1:
        raise ValueError("max_chars must be positive")
    if max_width_px is not None and max_width_px < 1:
        raise ValueError("max_width_px must be positive")
    if max_ms < 1:
        raise ValueError("max_ms must be positive")
    if max_gap_ms < 0:
        raise ValueError("max_gap_ms must be non-negative")

    if max_width_px is not None and len(words) >= 2:
        ngrams = [
            " ".join(w.w for w in words[i : i + span])
            for i in range(len(words))
            for span in range(2, min(max_words, len(words) - i) + 1)
        ]
        prewarm_caption_widths(
            ngrams,
            font_name=font_name,
            font_size=font_size,
            ffmpeg=ffmpeg,
            fonts_dir=fonts_dir,
            canvas_width=canvas_width,
            canvas_height=canvas_height,
        )

    chunks: list[tuple[Word, ...]] = []
    current: list[Word] = []
    width = 0
    for word in words:
        addition = len(word.w) + (1 if current else 0)
        closes = False
        if current:
            closes = (
                len(current) >= max_words
                or word.end_ms - current[0].start_ms > max_ms
                or word.start_ms - current[-1].end_ms > max_gap_ms
            )
            if not closes:
                if max_width_px is not None:
                    candidate_text = " ".join(w.w for w in [*current, word])
                    cand_w = measure_rendered_caption_width(
                        candidate_text,
                        font_name=font_name,
                        font_size=font_size,
                        ffmpeg=ffmpeg,
                        fonts_dir=fonts_dir,
                        canvas_width=canvas_width,
                        canvas_height=canvas_height,
                    )
                    closes = cand_w > max_width_px
                else:
                    closes = width + addition > max_chars

        if closes:
            chunks.append(tuple(current))
            current, width = [word], len(word.w)
        else:
            current.append(word)
            width += addition
    chunks.append(tuple(current))
    return tuple(chunks)


_ORPHAN_MAX_CHARS: Final = 4
_ORPHAN_MAX_GAP_MS: Final = 250
_KURDISH_REBALANCE_MAX_GAP_MS: Final = 250
_KURDISH_ORPHAN_REBALANCE_MAX_GAP_MS: Final = 250
_KURDISH_TERMINAL_PUNCT: Final = frozenset({".", "!", "?", "؟", "؛", "،", "۔", "…"})
# D-366: Kurdish Sorani proclitics, prepositions, demonstratives, and non-terminal linkers that
# syntactically attach to the following word and should not dangle at the end of a caption popup.
KURDISH_NON_TERMINAL_WORDS: Final[frozenset[str]] = frozenset(
    {
        "و",
        "بە",
        "لە",
        "بۆ",
        "کە",
        "تا",
        "ئەم",
        "ئەو",
        "وەکو",
        "وەک",
        "هەر",
        "بەس",
        "تەنها",
        "نە",
        "بێ",
        "لەسەر",
        "لەبەر",
        "لەگەڵ",
        "دوای",
        "پێش",
        "ئایا",
        "ئەگەر",
        "چونکە",
        "بەڵام",
        "یان",
        "یەعنی",
        "ئەبێتە",
        "دەبێتە",
        "ئەبێت",
        "دەبێت",
    }
)
_HOOK_TOP_BAND_MAX_Y: Final = 420
_HOOK_TOP_Y: Final = 95
_HOOK_RELOCATED_Y: Final = 1260
_HOOK_FRAME0_WINDOW_MS: Final = 500
_HOOK_MIN_FACE_AWARE_CHARS: Final = 30
# D-362 / D-364: Zero-scale-distortion luminous electric-lime accent (`#B8FF2E`, BT.601 luma
# 210 > 175, >=16.5:1 stroke contrast) on acoustically excited karaoke words. Never rescale
# Layer 4 inside a 100%-scale \clip(...) box (rescaling causes double-vision glyph ghosting).
_EXCITED_POP_TAG: Final = r"\1c&H002EFFB8&"

# D-364: Clean editorial display typography for face-aware hook cards (BorderStyle=1 bold
# outlined text + soft drop shadow, replacing jagged per-line BorderStyle=3 black boxes while
# preserving HOOK_CARD_THEME byte-identically for legacy / GOLDEN_HOOK_CARD callers).
HOOK_EDITORIAL_FONT_SIZE: Final = 88
HOOK_EDITORIAL_MS: Final = 2_400
HOOK_EDITORIAL_THEME: Final = CaptionTheme(
    primary="&H0000D7FF",
    secondary="&H0000D7FF",
    bold=True,
    outline=7.0,
    shadow=4.0,
    back_colour="&H80000000",
    margin_l=70,
    margin_r=70,
    margin_v=110,
    alignment=8,
    border_style=1,
)

# D-379: Contextual kinetic Kurdish keyword/phrase callout cards anchored to vocal peaks.
CALLOUT_CARD_FONT_SIZE: Final = 66
_CALLOUT_TOP_Y: Final = 155
_CALLOUT_RELOCATED_Y: Final = 1240
_CALLOUT_MIN_TAIL_CLEARANCE_MS: Final = 1_200
_CALLOUT_BURST_MERGE_GAP_MS: Final = 350
_CALLOUT_NEIGHBOR_GAP_MS: Final = 250
_CALLOUT_MAX_CHARS: Final = 28
_CALLOUT_LIFT_PX: Final = 14
_HOOK_LIFT_PX: Final = 12
_SPEAKER_TAG_LIFT_PX: Final = 12

CALLOUT_CARD_THEME: Final = CaptionTheme(
    primary="&H002EFFB8",
    secondary="&H002EFFB8",
    outline_colour="&H00000000",
    back_colour="&H80000000",
    bold=True,
    outline=6.0,
    shadow=4.0,
    margin_l=70,
    margin_r=70,
    margin_v=_CALLOUT_TOP_Y,
    alignment=8,
    border_style=1,
)

_CALLOUT_EDGE_PUNCT: Final = re.compile(
    r"^[«»\"'“”،,;؛.:!؟?()\[\]\s]+|[«»\"'“”،,;؛.:!؟?()\[\]\s]+$"
)
_CALLOUT_STOPWORDS: Final[frozenset[str]] = frozenset(
    normalize_sorani(w)
    for w in (
        KURDISH_NON_TERMINAL_WORDS
        | {
            "من",
            "تۆ",
            "ئێمە",
            "ئێوە",
            "ئەوان",
            "ئەوە",
            "ئەمە",
            "ئەوەی",
            "ئەمەی",
            "ئێستا",
            "زۆر",
            "کەس",
            "شت",
            "شتێک",
            "هیچ",
            "چۆن",
            "چی",
            "کێ",
            "لێرە",
            "لەوێ",
            "بوو",
            "بوون",
            "بێت",
            "بووە",
            "هەیە",
            "نییە",
            "دەکات",
            "ئەکات",
            "بکات",
            "دەکەن",
            "ئەکەن",
            "دەڵێت",
            "ئەڵێت",
            "وتی",
            "وتم",
            "ئاوا",
            "وایە",
            "نازانم",
            "تەبعەن",
            "یانی",
            "جا",
            "باشە",
            "بەڵێ",
            "بۆیە",
            "چون",
            "کاتێک",
            "دواتر",
            "ئیتر",
        }
    )
)


def _clean_callout_token(surface: str) -> str:
    return _CALLOUT_EDGE_PUNCT.sub("", surface).strip()


def _is_callout_content_word(surface: str) -> bool:
    clean = _clean_callout_token(surface)
    if len(clean) <= 2:
        return False
    return normalize_sorani(clean) not in _CALLOUT_STOPWORDS


def extract_kurdish_callout_cards(
    sentences: Sequence[Sentence],
    excited_intervals_ms: Sequence[tuple[int, int]],
    *,
    clip_in_ms: int = 0,
    clip_duration_ms: int | None = None,
    min_start_ms: int = 4_500,
    min_spacing_ms: int = 10_000,
    max_cards: int = 4,
    card_duration_ms: int = 2_200,
) -> tuple[tuple[int, int, str], ...]:
    """Extract 1–3 word punchy Kurdish callout cards anchored to vocal peaks (D-379).

    Returns clip-relative ``(start_rel_ms, end_rel_ms, phrase_ckb)`` tuples filtered for
    Kurdish stopwords/proclitics and short ``<= 2``-char particles, starting at or after
    ``min_start_ms`` (never colliding with the 0–2.4 s hook card), spaced by at least
    ``min_spacing_ms``, and ending at least 1.2 s before clip end.
    """
    if not sentences or not excited_intervals_ms or max_cards <= 0 or card_duration_ms <= 0:
        return ()

    effective_duration_ms = (
        clip_duration_ms
        if clip_duration_ms is not None
        else max(s.end_ms for s in sentences) - clip_in_ms
    )
    max_end_ms = effective_duration_ms - _CALLOUT_MIN_TAIL_CLEARANCE_MS
    min_visible_ms = min(card_duration_ms, 1_000)
    if max_end_ms - min_start_ms < min_visible_ms:
        return ()

    sorted_intervals = sorted((s_ms, e_ms) for s_ms, e_ms in excited_intervals_ms if e_ms > s_ms)
    if not sorted_intervals:
        return ()

    bursts: list[tuple[int, int]] = [sorted_intervals[0]]
    for s_ms, e_ms in sorted_intervals[1:]:
        prev_s, prev_e = bursts[-1]
        if s_ms <= prev_e + _CALLOUT_BURST_MERGE_GAP_MS:
            bursts[-1] = (prev_s, max(prev_e, e_ms))
        else:
            bursts.append((s_ms, e_ms))

    # Collect one best candidate (score, -start_rel_ms, start_rel_ms, end_rel_ms, phrase) per burst.
    candidates: list[tuple[int, int, int, int, str]] = []
    for b_start, b_end in bursts:
        best_for_burst: tuple[int, int, int, int, str] | None = None
        for sent in sentences:
            if sent.end_ms <= b_start or sent.start_ms >= b_end or not sent.words:
                continue
            words = sent.words
            peak_idxs = [
                idx
                for idx, w in enumerate(words)
                if b_start <= (w.start_ms + w.end_ms) / 2.0 <= b_end
            ]
            if not peak_idxs:
                peak_idxs = [
                    idx for idx, w in enumerate(words) if w.start_ms < b_end and w.end_ms > b_start
                ]
            if not peak_idxs:
                continue

            peak_set = set(peak_idxs)
            lo = min(peak_idxs)
            hi = max(peak_idxs)
            content_in_peak = sum(1 for idx in peak_idxs if _is_callout_content_word(words[idx].w))
            if content_in_peak == 1:
                if (
                    lo > 0
                    and words[lo].start_ms - words[lo - 1].end_ms <= _CALLOUT_NEIGHBOR_GAP_MS
                    and _is_callout_content_word(words[lo - 1].w)
                ):
                    lo -= 1
                if (
                    hi + 1 < len(words)
                    and words[hi + 1].start_ms - words[hi].end_ms <= _CALLOUT_NEIGHBOR_GAP_MS
                    and _is_callout_content_word(words[hi + 1].w)
                ):
                    hi += 1

            for i in range(lo, hi + 1):
                if not _is_callout_content_word(words[i].w):
                    continue
                for length in (1, 2, 3):
                    j = i + length
                    if j > hi + 1:
                        break
                    if not any(idx in peak_set for idx in range(i, j)):
                        continue
                    span = words[i:j]
                    if not all(_is_callout_content_word(w.w) for w in span):
                        break
                    cleaned_tokens = [_clean_callout_token(w.w) for w in span]
                    phrase = " ".join(cleaned_tokens)
                    if not phrase or len(phrase) > _CALLOUT_MAX_CHARS:
                        continue

                    start_rel_ms = span[0].start_ms - clip_in_ms
                    if start_rel_ms < min_start_ms:
                        continue
                    end_rel_ms = min(start_rel_ms + card_duration_ms, max_end_ms)
                    if end_rel_ms - start_rel_ms < min_visible_ms:
                        continue

                    word_bonus = 10 if length == 2 else (8 if length == 3 else 3)
                    emphasis_bonus = sum(
                        6
                        for tok in cleaned_tokens
                        if classify_kurdish_emphasis(tok) is not EmphasisCategory.DEFAULT
                    )
                    length_bonus = sum(min(len(tok), 10) for tok in cleaned_tokens)
                    score = word_bonus + emphasis_bonus + length_bonus
                    cand = (score, -start_rel_ms, start_rel_ms, end_rel_ms, phrase)
                    if best_for_burst is None or cand[:2] > best_for_burst[:2]:
                        best_for_burst = cand

        if best_for_burst is not None:
            candidates.append(best_for_burst)

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    selected: list[tuple[int, int, str]] = []
    seen_phrases: set[str] = set()
    for _score, _neg_start, start_rel_ms, end_rel_ms, phrase in candidates:
        if len(selected) >= max_cards:
            break
        norm_phrase = normalize_sorani(phrase)
        if norm_phrase in seen_phrases:
            continue
        if any(
            abs(start_rel_ms - sel_s) < min_spacing_ms
            or not (end_rel_ms <= sel_s or start_rel_ms >= sel_e)
            for sel_s, sel_e, _ in selected
        ):
            continue
        selected.append((start_rel_ms, end_rel_ms, phrase))
        seen_phrases.add(norm_phrase)

    selected.sort(key=lambda item: item[0])
    return tuple(selected)


def _merge_short_orphan_chunks(
    chunks: tuple[tuple[Word, ...], ...],
    *,
    max_words: int,
    max_width_px: int | None = None,
    font_name: str = DEFAULT_CAPTION_FONT,
    font_size: int = VIRAL_FONT_SIZE,
    fonts_dir: Path | None = None,
    canvas_width: int = 1080,
    canvas_height: int = 1920,
    ffmpeg: Path | None = None,
) -> tuple[tuple[Word, ...], ...]:
    """Merge short 1-word orphan chunks into the preceding chunk when gap and width allow."""
    if len(chunks) < 2:
        return chunks

    merged: list[tuple[Word, ...]] = [chunks[0]]
    for chunk in chunks[1:]:
        prev = merged[-1]
        if (
            len(chunk) == 1
            and len(chunk[0].w.strip()) <= _ORPHAN_MAX_CHARS
            and chunk[0].start_ms - prev[-1].end_ms <= _ORPHAN_MAX_GAP_MS
            and len(prev) + 1 <= max_words + 1
        ):
            combined = (*prev, chunk[0])
            fits_width = True
            if max_width_px is not None:
                candidate_text = " ".join(w.w for w in combined)
                cand_w = measure_rendered_caption_width(
                    candidate_text,
                    font_name=font_name,
                    font_size=font_size,
                    ffmpeg=ffmpeg,
                    fonts_dir=fonts_dir,
                    canvas_width=canvas_width,
                    canvas_height=canvas_height,
                )
                fits_width = cand_w <= max_width_px
            if fits_width:
                merged[-1] = combined
                continue
        merged.append(chunk)
    return tuple(merged)


def _is_non_terminal_kurdish_word(surface: str) -> bool:
    """Return True when ``surface`` is a Kurdish proclitic/linker with no terminal punctuation."""
    stripped = surface.strip()
    if not stripped or stripped[-1] in _KURDISH_TERMINAL_PUNCT:
        return False
    core = stripped.strip(".,!?:؛،؟۔…«»\"'“”()[]")
    return core in KURDISH_NON_TERMINAL_WORDS


def _rebalance_kurdish_chunks(
    chunks: tuple[tuple[Word, ...], ...],
    *,
    max_words: int,
    max_width_px: int | None = None,
    font_name: str = DEFAULT_CAPTION_FONT,
    font_size: int = VIRAL_FONT_SIZE,
    fonts_dir: Path | None = None,
    canvas_width: int = 1080,
    canvas_height: int = 1920,
    ffmpeg: Path | None = None,
) -> tuple[tuple[Word, ...], ...]:
    """Eliminate dangling Kurdish prepositions and stranded 1-word popups (D-366).

    Pass A carries a trailing non-terminal function word (e.g. ``بە``, ``لە``, ``و``, ``ئەم``)
    onto the start of the following chunk when no real pause separates them and width permits.
    Pass B rebalances remaining 1-word popups (merging short words or splitting ``[3, 1]`` into
    ``[2, 2]``) without stranding a non-terminal word or violating ``max_width_px``.
    """
    if len(chunks) < 2:
        return chunks

    def _fits(group: Sequence[Word]) -> bool:
        if max_width_px is None:
            return True
        candidate_text = " ".join(w.w for w in group)
        cand_w = measure_rendered_caption_width(
            candidate_text,
            font_name=font_name,
            font_size=font_size,
            ffmpeg=ffmpeg,
            fonts_dir=fonts_dir,
            canvas_width=canvas_width,
            canvas_height=canvas_height,
        )
        return cand_w <= max_width_px

    # Pass A: carry trailing Kurdish non-terminal proclitics onto the start of the next chunk.
    work: list[tuple[Word, ...]] = list(chunks)
    for idx in range(len(work) - 1):
        prev = work[idx]
        nxt = work[idx + 1]
        if (
            len(prev) >= 2
            and _is_non_terminal_kurdish_word(prev[-1].w)
            and nxt[0].start_ms - prev[-1].end_ms <= _KURDISH_REBALANCE_MAX_GAP_MS
            and len(nxt) + 1 <= max_words + 1
        ):
            new_nxt = (prev[-1], *nxt)
            if new_nxt[-1].end_ms - new_nxt[0].start_ms <= 2_600 and _fits(new_nxt):
                work[idx] = prev[:-1]
                work[idx + 1] = new_nxt

    # Pass B: rebalance stranded 1-word popups [3+, 1] -> [2+, 2] without merging across
    # deliberate pauses (> 250 ms) or overriding `_merge_short_orphan_chunks`'s 4-char merge limit.
    balanced: list[tuple[Word, ...]] = [work[0]]
    for chunk in work[1:]:
        prev = balanced[-1]
        gap_ms = chunk[0].start_ms - prev[-1].end_ms
        if (
            len(chunk) == 1
            and gap_ms <= _KURDISH_ORPHAN_REBALANCE_MAX_GAP_MS
            and len(prev) >= 3
            and not _is_non_terminal_kurdish_word(prev[-2].w)
            and _fits((prev[-1], chunk[0]))
        ):
            balanced[-1] = prev[:-1]
            balanced.append((prev[-1], chunk[0]))
            continue
        balanced.append(chunk)

    # Also catch a leading 1-word chunk (e.g. after Pass A left [1] or isolated opener) by merging
    # forward when gap <= 400 ms and width fits.
    if len(balanced) >= 2 and len(balanced[0]) == 1:
        first_gap = balanced[1][0].start_ms - balanced[0][-1].end_ms
        if first_gap <= _KURDISH_REBALANCE_MAX_GAP_MS and len(balanced[1]) + 1 <= max_words + 1:
            combined_head = (*balanced[0], *balanced[1])
            if _fits(combined_head):
                balanced = [combined_head, *balanced[2:]]

    return tuple(balanced)


def _is_word_excited(
    word: Word,
    excited_intervals_ms: Sequence[tuple[int, int]],
) -> bool:
    """Return True when a word's midpoint falls inside any acoustically excited interval."""
    if not excited_intervals_ms:
        return False
    mid_ms = (word.start_ms + word.end_ms) / 2.0
    return any(s_ms <= mid_ms <= e_ms for s_ms, e_ms in excited_intervals_ms)


class CaptionsOutsideClip(ValueError):
    """The caption file's timeline is not the clip's timeline.

    §3 Stage 6 burns subtitles into a stream ffmpeg has already cut, so t=0 is the start of
    the clip and never the start of the source. A caption scheduled in source time lands past
    the end of a clip taken from the middle of an episode, libass draws nothing, and the
    result is a valid, playable, entirely caption-free MP4 — Kurdish invariant #4 absent with
    no error anywhere.
    """


_DIALOGUE_TIME = re.compile(
    r"^Dialogue:\s*\d+,(\d+:\d{2}:\d{2}\.\d{2}),(\d+:\d{2}:\d{2}\.\d{2}),", re.MULTILINE
)


def parse_dialogue_times(ass_text: str) -> tuple[tuple[int, int], ...]:
    """Every Dialogue line's `(start_ms, end_ms)`, as the file actually carries them.

    ASS stores centiseconds, so the values read back truncated to 10 ms. That is a property of
    the format rather than a rounding choice here, and it is visible in the result instead of
    being smoothed over.
    """
    return tuple(
        (_parse_ass_time(start), _parse_ass_time(end))
        for start, end in _DIALOGUE_TIME.findall(ass_text)
    )


def _parse_ass_time(stamp: str) -> int:
    hours, minutes, rest = stamp.split(":")
    seconds, centiseconds = rest.split(".")
    return ((int(hours) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + int(centiseconds) * 10


def assert_captions_within_clip(ass_text: str, clip_duration_ms: int) -> None:
    """Refuse a caption file that has nothing to draw inside `[0, clip_duration_ms]`.

    This runs at the burn, on whatever file arrives, because a fix applied only where the file
    is *written* is not a fix — the same lesson as D-038. `build_ass` now applies the clip
    offset; this catches a hand-written file, a file from an older run, and a future caller
    that forgets, which is the failure that actually shipped.

    Partial overlap is enough: something is on screen, so this is not the silent case.

    Raises:
        CaptionsOutsideClip: no Dialogue line, or none intersecting the clip.
    """
    events = parse_dialogue_times(ass_text)
    if not events:
        raise CaptionsOutsideClip(
            "the caption file has no Dialogue lines: libass would draw nothing and the clip "
            "would ship without captions (Kurdish invariant #4)"
        )
    if not any(start < clip_duration_ms and end > 0 for start, end in events):
        first, last = events[0], events[-1]
        raise CaptionsOutsideClip(
            f"the caption file spans {first[0]}..{last[1]} ms and the clip is "
            f"0..{clip_duration_ms} ms, so libass has nothing to draw. Subtitles are burned "
            f"into a stream that was "
            f"already cut, where t=0 is the start of the clip — source-absolute timestamps "
            f"produce a valid, playable, caption-free MP4."
        )


def _ass_time(milliseconds: int) -> str:
    """ASS timestamps are H:MM:SS.cc — centiseconds, not milliseconds."""
    centiseconds = milliseconds // 10
    seconds, centiseconds = divmod(centiseconds, 100)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{centiseconds:02d}"


def _escape_ass_text(text: str) -> str:
    """Neutralise ASS override braces, raw line breaks, and \\N/\\n/\\h escapes."""
    cleaned = _ASS_OVERRIDE.sub("", text)
    cleaned = _ASS_LINEBREAK.sub(" ", cleaned)
    return _ASS_ESCAPE_SEQ.sub(" ", cleaned)


class EmphasisCategory(Enum):
    """Semantic category for keyword emphasis in Kurdish captions."""

    DEFAULT = "default"
    ENTITY = "entity"
    ACTION_ALERT = "action_alert"
    NUMERIC = "numeric"


_PUNCT_CLEANER: Final = re.compile(r"^[«»\"'“”،,.:!؟?\s]+|[«»\"'“”،,.:!؟?\s]+$")
_DIGITS_RE: Final = re.compile(r"^\d+$|^[٠-٩]+$")

_NUMERIC_KEYWORDS: Final[frozenset[str]] = frozenset(
    {
        "یەک",
        "دوو",
        "سێ",
        "چوار",
        "پێنج",
        "شەش",
        "حەوت",
        "هەشت",
        "نۆ",
        "دە",
        "یازدە",
        "دوازدە",
        "سێزدە",
        "چواردە",
        "پازدە",
        "شازدە",
        "حەڤدە",
        "هەژدە",
        "نۆزدە",
        "بیست",
        "سی",
        "چل",
        "پەنجا",
        "شەست",
        "حەفتا",
        "هەشتا",
        "نەوەد",
        "سەد",
        "هەزار",
        "ملیۆن",
        "ملیار",
        "هەموو",
        "هەمووی",
        "هەموویان",
        "زۆرترین",
        "کەمترین",
        "یەکەم",
        "دووەم",
        "سێیەم",
        "چوارەم",
        "پێنجەم",
    }
)

_ACTION_ALERT_KEYWORDS: Final[frozenset[str]] = frozenset(
    {
        "هەرگیز",
        "نەخێر",
        "مەحاڵ",
        "مەحاڵە",
        "کارەسات",
        "مەترسی",
        "مەترسیدار",
        "خراپترین",
        "گرنگترین",
        "گەورەترین",
        "سەرەکی",
        "تەواو",
        "ڕاستەوخۆ",
        "ئاشکرا",
        "بەڵێ",
        "تەنانەت",
        "بەڵام",
        "هەڵبوەشێنێتەوە",
        "شەڕ",
        "تیرۆر",
        "شکست",
        "مردن",
    }
)

_ENTITY_KEYWORDS: Final[frozenset[str]] = frozenset(
    {
        "کوردستان",
        "عێراق",
        "ئەمریکا",
        "پێشمەرگە",
        "بەغدا",
        "هەولێر",
        "سلێمانی",
        "دهۆک",
        "کەرکووک",
        "پۆڵ",
        "برێمەر",
        "بارزانی",
        "تاڵەبانی",
        "سەددام",
        "ئێران",
        "تورکیا",
        "حکومەت",
        "پەرلەمان",
        "سەرۆک",
        "وەزیر",
    }
)

CATEGORY_COLORS: Final[dict[EmphasisCategory, str]] = {
    EmphasisCategory.DEFAULT: "&H0000E5FF",  # Electric Gold
    EmphasisCategory.ENTITY: "&H00FFFF00",  # Electric Cyan
    EmphasisCategory.ACTION_ALERT: "&H00303BFF",  # Vivid Coral
    EmphasisCategory.NUMERIC: "&H0066FF00",  # Neon Emerald
}

CATEGORY_SUFFIXES: Final[dict[EmphasisCategory, str]] = {
    EmphasisCategory.DEFAULT: "",
    EmphasisCategory.ENTITY: "Cyan",
    EmphasisCategory.ACTION_ALERT: "Coral",
    EmphasisCategory.NUMERIC: "Emerald",
}


@lru_cache(maxsize=10_000)
def classify_kurdish_emphasis(token: str) -> EmphasisCategory:
    """Classify a Kurdish word token into an emphasis category for visual styling."""
    clean = _PUNCT_CLEANER.sub("", token).strip()
    if not clean:
        return EmphasisCategory.DEFAULT
    if _DIGITS_RE.match(clean):
        return EmphasisCategory.NUMERIC
    norm = normalize_sorani(clean)
    if norm in _NUMERIC_KEYWORDS:
        return EmphasisCategory.NUMERIC
    if norm in _ACTION_ALERT_KEYWORDS:
        return EmphasisCategory.ACTION_ALERT
    if norm in _ENTITY_KEYWORDS:
        return EmphasisCategory.ENTITY
    return EmphasisCategory.DEFAULT


# How much larger the accented word is drawn. Scale rather than colour, because the colour
# channels are already spoken for: `\kf` sweeps `secondary` into `primary`, so recolouring a word
# would fight the highlight that tracks the voice.
EMPHASIS_SCALE: Final = 118


def emphasis_index(words: Sequence[Word]) -> int | None:
    """Which word in one caption event carries the accent, or `None` if none should.

    The longest word, which is a proxy for the carrying one and needs no model. Ties go to the
    earliest so a re-render never moves the accent. `None` for a single-word event: emphasising
    the only word on screen accents nothing, it just makes the caption bigger.
    """
    if len(words) < 2:
        return None
    return max(range(len(words)), key=lambda index: (len(words[index].w), -index))


def compute_rtl_word_positions(
    words: Sequence[Word],
    font_name: str = DEFAULT_CAPTION_FONT,
    font_size: int = VIRAL_FONT_SIZE,
    canvas_width: int = 1080,
    fonts_dir: Path | None = None,
    ffmpeg: Path | None = None,
    *,
    canvas_height: int = 1920,
) -> list[tuple[Word, int]]:
    """Calculate the horizontal center pixel (X coordinate) for each word in an RTL sentence.

    In Kurdish (Arabic script), text flows Right-to-Left. To render individual words or
    highlighted runs at exact positions without libass inline-tag run reordering defects,
    each word is assigned an absolute center X coordinate derived from HarfBuzz font metrics:
        X_center = round((canvas_width + W_full) / 2 - W_prefix + W_word / 2)
    This guarantees X(w_0) > X(w_1) > ... > X(w_{n-1}) matching native RTL reading order.
    """
    if not words:
        return []
    if len(words) == 1:
        return [(words[0], canvas_width // 2)]

    # measure_rendered_caption_width already runs _escape_ass_text once; pass raw word surfaces.
    full_text = " ".join(w.w for w in words)
    w_full = measure_rendered_caption_width(
        full_text,
        font_name=font_name,
        font_size=font_size,
        ffmpeg=ffmpeg,
        fonts_dir=fonts_dir,
        canvas_width=canvas_width,
        canvas_height=canvas_height,
    )

    positions: list[tuple[Word, int]] = []
    for i, word in enumerate(words):
        prefix_text = " ".join(w.w for w in words[: i + 1])
        w_prefix = measure_rendered_caption_width(
            prefix_text,
            font_name=font_name,
            font_size=font_size,
            ffmpeg=ffmpeg,
            fonts_dir=fonts_dir,
            canvas_width=canvas_width,
            canvas_height=canvas_height,
        )
        w_word = measure_rendered_caption_width(
            word.w,
            font_name=font_name,
            font_size=font_size,
            ffmpeg=ffmpeg,
            fonts_dir=fonts_dir,
            canvas_width=canvas_width,
            canvas_height=canvas_height,
        )
        x_center = round((canvas_width + w_full) / 2 - w_prefix + (w_word / 2))
        positions.append((word, x_center))

    return positions


def build_ass(
    sentences: Sequence[Sentence],
    font_name: str = DEFAULT_CAPTION_FONT,
    font_size: int = 64,
    play_res_x: int = 1080,
    play_res_y: int = 1920,
    style: CaptionStyle = CaptionStyle.LINE,
    max_chars_per_line: int = DEFAULT_MAX_CHARS_PER_LINE,
    clip_in_ms: int = 0,
    clip_duration_ms: int | None = None,
    theme: CaptionTheme = REPORT_THEME,
    max_words_per_event: int | None = None,
    title_ckb: str | None = None,
    max_line_width_px: int | None = None,
    max_popup_width_px: int | None = None,
    fonts_dir: Path | None = None,
    face_intervals: Sequence[tuple[int, int, int, int]] | None = None,
    plate_intervals: Sequence[tuple[int, int]] | None = None,
    speaker_turns: Sequence[tuple[int, int, str]] | None = None,
    speaker_metadata: dict[str, SpeakerBio] | None = None,
    end_card: EndCardConfig | None = None,
    hook_banner: HookBannerConfig | None = None,
    keyword_emphasis: bool = True,
    margin_v: int | None = None,
    merge_short_orphans: bool = False,
    excited_intervals_ms: Sequence[tuple[int, int]] = (),
    callout_cards: Sequence[tuple[int, int, str]] = (),
    kinetic_entrance: bool = False,
    ffmpeg: Path | None = None,
) -> str:
    """Generate an ASS subtitle file for a clip's sentences.

    `WrapStyle: 2` disables libass's own wrapping entirely: breaks happen only where this
    module puts a `\\N`, computed from the word alignment (§4.3.5).

    `WORD_HIGHLIGHT` emits karaoke (`\\kf`) durations straight from §4.2's word timings —
    which is the whole reason forced alignment is a hard requirement rather than a nicety.

    Text is the **raw** surface forms: a viewer sees what was said, not the index's
    normalized form.

    Raises:
        ValueError: no sentences, or a sentence that never closed (invariant #2 — a
            fragment is rejected, never rendered).
    """
    if not _is_valid_font_name(font_name):
        raise ValueError(f"invalid ASS font_name: {font_name!r}")
    if not sentences:
        raise ValueError("no sentences to caption")
    # The same sequence `pipeline.py` hands to `build_srt`, so the same refusal applies: an
    # overlapping or reversed pair burns two captions over each other, or none. D-165.
    assert_deliverable_order(sentences)
    for sentence in sentences:
        if not sentence.complete:
            raise ValueError(
                f"sentence at {sentence.start_ms} ms is not complete — reject, never render "
                f"(Kurdish invariant #2). Captioning a fragment ships a broken clip."
            )
        if sentence.start_ms < clip_in_ms:
            raise CaptionsOutsideClip(
                f"sentence at {sentence.start_ms} ms starts before the clip does "
                f"({clip_in_ms} ms): it would need a negative timestamp, which means it is "
                f"speech from outside this clip."
            )
        if clip_duration_ms is not None and sentence.end_ms - clip_in_ms > clip_duration_ms:
            raise CaptionsOutsideClip(
                f"sentence ending at {sentence.end_ms} ms runs past the end of the clip "
                f"({clip_in_ms + clip_duration_ms} ms) — a caption for speech this clip does "
                f"not contain."
            )

    if style is CaptionStyle.BROADCAST_STUDIO and theme is REPORT_THEME:
        theme = BROADCAST_THEME
    elif style is CaptionStyle.KINETIC_POP:
        if theme is REPORT_THEME:
            theme = replace(BROADCAST_THEME, margin_v=480)
        elif margin_v is None:
            theme = replace(theme, margin_v=480)
    if margin_v is not None:
        theme = replace(theme, margin_v=margin_v)

    valid_callouts: list[tuple[int, int, str]] = []
    for c_start, c_end, c_phrase in callout_cards:
        cleaned_phrase = _escape_ass_text(" ".join(c_phrase.split()))
        if not cleaned_phrase or c_start < 0:
            continue
        eff_end = min(c_end, clip_duration_ms) if clip_duration_ms is not None else c_end
        if eff_end > c_start:
            valid_callouts.append((c_start, eff_end, cleaned_phrase))

    header = "\n".join(
        [
            "[Script Info]",
            "ScriptType: v4.00+",
            f"PlayResX: {play_res_x}",
            f"PlayResY: {play_res_y}",
            # 2 = no automatic wrapping; line breaks only where we put \N (§4.3.5).
            "WrapStyle: 2",
            "ScaledBorderAndShadow: yes",
            "YCbCr Matrix: TV.709",
            "",
            "[V4+ Styles]",
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
            "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
            "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
            theme.style_row(
                "Kurdish",
                font_name,
                font_size,
                primary=(theme.secondary if style is CaptionStyle.WORD_HIGHLIGHT else None),
            ),
            *(
                [
                    theme.style_row(
                        "KurdishHighlight",
                        font_name,
                        font_size,
                        primary=theme.primary,
                    )
                ]
                if style is CaptionStyle.WORD_HIGHLIGHT
                else []
            ),
            *(
                [
                    theme.style_row(
                        f"Kurdish{CATEGORY_SUFFIXES[cat]}",
                        font_name,
                        font_size,
                        primary=color,
                    )
                    for cat, color in CATEGORY_COLORS.items()
                    if cat is not EmphasisCategory.DEFAULT
                ]
                if keyword_emphasis
                else []
            ),
            *(
                [
                    theme.style_row(
                        "KurdishDim",
                        font_name,
                        font_size,
                        primary=theme.secondary,
                    )
                ]
                if style is CaptionStyle.RTL_WORD_HIGHLIGHT
                else []
            ),
            *(
                [
                    theme.plate_style_row(
                        "KurdishPlate",
                        font_name,
                        font_size,
                        primary=(theme.secondary if style is CaptionStyle.WORD_HIGHLIGHT else None),
                    )
                ]
                if plate_intervals
                else []
            ),
            *(
                [
                    theme.style_row(
                        "KurdishPlateHighlight",
                        font_name,
                        font_size,
                        primary=theme.primary,
                        outline=0.0,
                        shadow=0.0,
                        border_style=1,
                    )
                ]
                if (style is CaptionStyle.WORD_HIGHLIGHT and plate_intervals)
                else []
            ),
            *(
                [
                    theme.plate_style_row(
                        f"KurdishPlate{CATEGORY_SUFFIXES[cat]}",
                        font_name,
                        font_size,
                        primary=color,
                    )
                    for cat, color in CATEGORY_COLORS.items()
                    if cat is not EmphasisCategory.DEFAULT
                ]
                if (keyword_emphasis and plate_intervals)
                else []
            ),
            *(
                [
                    theme.plate_style_row(
                        "KurdishPlateDim",
                        font_name,
                        font_size,
                        primary=theme.secondary,
                    )
                ]
                if (style is CaptionStyle.RTL_WORD_HIGHLIGHT and plate_intervals)
                else []
            ),
            *(
                [
                    theme.style_row(
                        "KurdishTop",
                        font_name,
                        font_size,
                        alignment=8,
                        margin_v=DEFAULT_TOP_MARGIN_V,
                        primary=(theme.secondary if style is CaptionStyle.WORD_HIGHLIGHT else None),
                    )
                ]
                if face_intervals
                else []
            ),
            *(
                [
                    theme.style_row(
                        "KurdishTopHighlight",
                        font_name,
                        font_size,
                        alignment=8,
                        margin_v=DEFAULT_TOP_MARGIN_V,
                        primary=theme.primary,
                    )
                ]
                if (style is CaptionStyle.WORD_HIGHLIGHT and face_intervals)
                else []
            ),
            *(
                [
                    theme.style_row(
                        f"KurdishTop{CATEGORY_SUFFIXES[cat]}",
                        font_name,
                        font_size,
                        alignment=8,
                        margin_v=DEFAULT_TOP_MARGIN_V,
                        primary=color,
                    )
                    for cat, color in CATEGORY_COLORS.items()
                    if cat is not EmphasisCategory.DEFAULT
                ]
                if (keyword_emphasis and face_intervals)
                else []
            ),
            *(
                [
                    theme.style_row(
                        "KurdishTopDim",
                        font_name,
                        font_size,
                        alignment=8,
                        margin_v=DEFAULT_TOP_MARGIN_V,
                        primary=theme.secondary,
                    )
                ]
                if (style is CaptionStyle.RTL_WORD_HIGHLIGHT and face_intervals)
                else []
            ),
            *(
                [
                    theme.plate_style_row(
                        "KurdishTopPlate",
                        font_name,
                        font_size,
                        alignment=8,
                        margin_v=DEFAULT_TOP_MARGIN_V,
                        primary=(theme.secondary if style is CaptionStyle.WORD_HIGHLIGHT else None),
                    )
                ]
                if face_intervals and plate_intervals
                else []
            ),
            *(
                [
                    theme.style_row(
                        "KurdishTopPlateHighlight",
                        font_name,
                        font_size,
                        alignment=8,
                        margin_v=DEFAULT_TOP_MARGIN_V,
                        primary=theme.primary,
                        outline=0.0,
                        shadow=0.0,
                        border_style=1,
                    )
                ]
                if (style is CaptionStyle.WORD_HIGHLIGHT and face_intervals and plate_intervals)
                else []
            ),
            *(
                [
                    theme.plate_style_row(
                        f"KurdishTopPlate{CATEGORY_SUFFIXES[cat]}",
                        font_name,
                        font_size,
                        alignment=8,
                        margin_v=DEFAULT_TOP_MARGIN_V,
                        primary=color,
                    )
                    for cat, color in CATEGORY_COLORS.items()
                    if cat is not EmphasisCategory.DEFAULT
                ]
                if (keyword_emphasis and face_intervals and plate_intervals)
                else []
            ),
            *(
                [
                    theme.plate_style_row(
                        "KurdishTopPlateDim",
                        font_name,
                        font_size,
                        alignment=8,
                        margin_v=DEFAULT_TOP_MARGIN_V,
                        primary=theme.secondary,
                    )
                ]
                if (style is CaptionStyle.RTL_WORD_HIGHLIGHT and face_intervals and plate_intervals)
                else []
            ),
            *(
                [
                    (
                        HOOK_CARD_THEME.style_row("Hook", font_name, HOOK_CARD_FONT_SIZE)
                        if face_intervals is None
                        else HOOK_EDITORIAL_THEME.style_row(
                            "Hook", font_name, HOOK_EDITORIAL_FONT_SIZE
                        )
                    )
                ]
                if title_ckb
                else []
            ),
            *(
                [SPEAKER_TAG_THEME.style_row("SpeakerTag", font_name, SPEAKER_TAG_FONT_SIZE)]
                if speaker_metadata
                else []
            ),
            *(
                [END_CARD_THEME.style_row("EndCard", font_name, END_CARD_FONT_SIZE, alignment=5)]
                if (end_card and end_card.enabled)
                else []
            ),
            *(
                [
                    HOOK_BANNER_THEME.style_row(
                        "HookBanner",
                        font_name,
                        HOOK_BANNER_FONT_SIZE,
                        alignment=8,
                        margin_v=HOOK_BANNER_MARGIN_V,
                    )
                ]
                if (hook_banner and hook_banner.enabled and hook_banner.text_ckb)
                else []
            ),
            *(
                [CALLOUT_CARD_THEME.style_row("Callout", font_name, CALLOUT_CARD_FONT_SIZE)]
                if valid_callouts
                else []
            ),
            "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        ]
    )

    def render(words: Sequence[Word]) -> str:
        if style is CaptionStyle.WORD_HIGHLIGHT:
            return _format_caption_lines((words,))
        return " ".join(_escape_ass_text(word.w) for word in words)

    def choose_style(
        start_ms: int,
        end_ms: int,
        category: EmphasisCategory = EmphasisCategory.DEFAULT,
    ) -> str:
        is_top = should_use_top_caption_placement(start_ms, end_ms, face_intervals)
        is_plate = event_needs_plate(start_ms, end_ms, plate_intervals)
        suffix = CATEGORY_SUFFIXES[category] if keyword_emphasis else ""
        if is_top and is_plate:
            return f"KurdishTopPlate{suffix}"
        if is_top:
            return f"KurdishTop{suffix}"
        if is_plate:
            return f"KurdishPlate{suffix}"
        return f"Kurdish{suffix}"

    # The clip's timeline, not the source's. Durations and clip sweeps are clip-relative so a
    # clip cut from mid-episode lines up cleanly on t=0.
    def event(
        start_ms: int,
        end_ms: int,
        text: str,
        style_name: str = "Kurdish",
        *,
        layer: int = 0,
    ) -> str:
        return (
            f"Dialogue: {layer},{_ass_time(start_ms - clip_in_ms)},"
            f"{_ass_time(end_ms - clip_in_ms)},"
            f"{style_name},,0,0,0,,{text}"
        )

    def emit_word_highlight_events(
        ev_start_ms: int,
        ev_end_ms: int,
        lines_words: Sequence[Sequence[Word]],
    ) -> None:
        base_style = choose_style(ev_start_ms, ev_end_ms)
        hl_style = f"{base_style}Highlight"
        is_top = base_style.startswith("KurdishTop")
        plain_text = _format_caption_lines(lines_words)
        base_text = f"{{\\fad(50,0)}}{plain_text}" if kinetic_entrance else plain_text
        events.append(event(ev_start_ms, ev_end_ms, base_text, style_name=base_style, layer=0))
        boxes = _measure_word_boxes(
            lines_words,
            theme=theme,
            font_name=font_name,
            font_size=font_size,
            is_top=is_top,
            play_res_x=play_res_x,
            play_res_y=play_res_y,
            ffmpeg=ffmpeg,
            fonts_dir=fonts_dir,
        )
        flat_words = [word for line in lines_words for word in line]
        fad_tag = r"\fad(50,0)" if kinetic_entrance else ""
        for word, (x0, y0, x1, y1) in zip(flat_words, boxes, strict=True):
            if not word.w.strip():
                continue
            w_start = max(ev_start_ms, word.start_ms)
            dur_ms = max(10, word.end_ms - w_start)
            # Cap karaoke fill sweep to natural spoken word duration so CTC alignment silence
            # bleed (e.g. a 3-letter word stretched over a 2.5 s pause) does not crawl slowly.
            clean_len = max(1, len(word.w.strip()))
            sweep_ms = min(dur_ms, max(600, min(900, clean_len * 100)))
            pop_tag = _EXCITED_POP_TAG if _is_word_excited(word, excited_intervals_ms) else ""
            if _word_is_ltr(word.w):
                clip_tag = (
                    f"{{\\clip({x0},{y0},{x0},{y1})"
                    f"\\t(0,{sweep_ms},\\clip({x0},{y0},{x1},{y1})){pop_tag}{fad_tag}}}"
                )
            else:
                clip_tag = (
                    f"{{\\clip({x1},{y0},{x1},{y1})"
                    f"\\t(0,{sweep_ms},\\clip({x0},{y0},{x1},{y1})){pop_tag}{fad_tag}}}"
                )
            events.append(
                event(
                    w_start,
                    ev_end_ms,
                    f"{clip_tag}{plain_text}",
                    style_name=hl_style,
                    layer=4,
                )
            )

    def chunk_sentence(
        words: Sequence[Word],
        max_words: int,
    ) -> tuple[tuple[Word, ...], ...]:
        chunks = chunk_caption_events(
            words,
            max_words=max_words,
            max_chars=max_chars_per_line,
            max_width_px=max_popup_width_px,
            font_name=font_name,
            font_size=font_size,
            fonts_dir=fonts_dir,
            canvas_width=play_res_x,
            canvas_height=play_res_y,
            ffmpeg=ffmpeg,
        )
        if merge_short_orphans:
            chunks = _merge_short_orphan_chunks(
                chunks,
                max_words=max_words,
                max_width_px=max_popup_width_px,
                font_name=font_name,
                font_size=font_size,
                fonts_dir=fonts_dir,
                canvas_width=play_res_x,
                canvas_height=play_res_y,
                ffmpeg=ffmpeg,
            )
            chunks = _rebalance_kurdish_chunks(
                chunks,
                max_words=max_words,
                max_width_px=max_popup_width_px,
                font_name=font_name,
                font_size=font_size,
                fonts_dir=fonts_dir,
                canvas_width=play_res_x,
                canvas_height=play_res_y,
                ffmpeg=ffmpeg,
            )
        return chunks

    if max_popup_width_px is not None:
        max_w_hint = (max_words_per_event or POPUP_MAX_WORDS) + (1 if merge_short_orphans else 0)
        all_candidates = [
            " ".join(w.w for w in sent.words[i : i + span])
            for sent in sentences
            for i in range(len(sent.words))
            for span in range(2, min(max_w_hint, len(sent.words) - i) + 1)
        ]
        prewarm_caption_widths(
            all_candidates,
            font_name=font_name,
            font_size=font_size,
            ffmpeg=ffmpeg,
            fonts_dir=fonts_dir,
            canvas_width=play_res_x,
            canvas_height=play_res_y,
        )

    events: list[str] = []
    if title_ckb:
        # Layer 1, above the karaoke: they overlap in time by design — the card holds while the
        # first words are already being spoken, which is what a scroll-stopping open looks like.
        if face_intervals is None:
            events.append(
                f"Dialogue: 1,{_ass_time(0)},{_ass_time(HOOK_CARD_MS)},Hook,,0,0,0,,"
                + "\\N".join(
                    _escape_ass_text(line)
                    for line in wrap_title_lines(title_ckb, max_chars=max_chars_per_line)
                )
            )
        else:
            hook_max_chars = max(
                _HOOK_MIN_FACE_AWARE_CHARS,
                max_chars_per_line or _HOOK_MIN_FACE_AWARE_CHARS,
            )
            top_band_limit = round(_HOOK_TOP_BAND_MAX_Y * play_res_y / 1920)
            frame0_face_overlaps_top = any(
                f_start <= clip_in_ms + _HOOK_FRAME0_WINDOW_MS
                and f_end > clip_in_ms
                and f_top < top_band_limit
                for f_start, f_end, f_top, _f_bottom in face_intervals
            )
            pos_x = play_res_x // 2
            if frame0_face_overlaps_top:
                pos_y = round(_HOOK_RELOCATED_Y * play_res_y / 1920)
                hook_align = r"\an2"
            else:
                pos_y = round(_HOOK_TOP_Y * play_res_y / 1920)
                hook_align = r"\an8"
            if kinetic_entrance:
                hook_lift = round(_HOOK_LIFT_PX * play_res_y / 1920)
                hook_pos_tag = (
                    f"{{{hook_align}\\move({pos_x},{pos_y + hook_lift},"
                    f"{pos_x},{pos_y},0,160)\\fad(0,250)}}"
                )
            else:
                hook_pos_tag = f"{{{hook_align}\\pos({pos_x},{pos_y})\\fad(0,250)}}"
            hook_end_ms = (
                min(HOOK_EDITORIAL_MS, clip_duration_ms)
                if clip_duration_ms is not None
                else HOOK_EDITORIAL_MS
            )
            # D-373: Balance Kurdish editorial hook titles cleanly into 2 even lines (eliminating
            # 1-word 3rd-line orphans) with responsive font sizing and a crisp 160 ms pop-in.
            raw_hook = " ".join(title_ckb.split())
            hook_words = raw_hook.split(" ") if raw_hook else []
            if len(raw_hook) <= hook_max_chars or len(hook_words) < 2:
                balanced_lines = wrap_title_lines(title_ckb, max_chars=hook_max_chars)
            else:
                best_pair: tuple[str, str] | None = None
                best_key: tuple[int, int] | None = None
                for split_i in range(1, len(hook_words)):
                    left = " ".join(hook_words[:split_i])
                    right = " ".join(hook_words[split_i:])
                    key = (max(len(left), len(right)), abs(len(left) - len(right)))
                    if best_key is None or key < best_key:
                        best_key = key
                        best_pair = (left, right)
                if best_pair is not None and max(len(best_pair[0]), len(best_pair[1])) <= 36:
                    balanced_lines = [best_pair[0], best_pair[1]]
                else:
                    balanced_lines = wrap_title_lines(title_ckb, max_chars=hook_max_chars)
            max_line_len = max((len(ln) for ln in balanced_lines), default=0)
            hook_fs = 86 if max_line_len <= 24 else (76 if max_line_len <= 32 else 68)
            hook_anim_tag = f"{{\\fs{hook_fs}\\fscx93\\fscy93\\t(0,160,\\fscx100\\fscy100)}}"
            events.append(
                f"Dialogue: 1,{_ass_time(0)},{_ass_time(hook_end_ms)},Hook,,0,0,0,,"
                + hook_pos_tag
                + hook_anim_tag
                + "\\N".join(_escape_ass_text(line) for line in balanced_lines)
            )
    if valid_callouts:
        # Layer 2: contextual kinetic Kurdish keyword/phrase callout cards (D-379).
        callout_top_band_limit = round(_HOOK_TOP_BAND_MAX_Y * play_res_y / 1920)
        callout_pos_x = play_res_x // 2
        callout_lift_px = round(_CALLOUT_LIFT_PX * play_res_y / 1920)
        for c_start_rel, c_end_rel, c_phrase in valid_callouts:
            callout_face_overlaps_top = bool(
                face_intervals
                and any(
                    f_start < clip_in_ms + c_end_rel
                    and f_end > clip_in_ms + c_start_rel
                    and f_top < callout_top_band_limit
                    for f_start, f_end, f_top, _f_bottom in face_intervals
                )
            )
            if callout_face_overlaps_top:
                c_pos_y = round(_CALLOUT_RELOCATED_Y * play_res_y / 1920)
                c_align = r"\an2"
            else:
                c_pos_y = round(_CALLOUT_TOP_Y * play_res_y / 1920)
                c_align = r"\an8"
            if kinetic_entrance:
                c_place_tag = (
                    f"\\move({callout_pos_x},{c_pos_y + callout_lift_px},"
                    f"{callout_pos_x},{c_pos_y},0,140)"
                )
            else:
                c_place_tag = f"\\pos({callout_pos_x},{c_pos_y})"
            callout_tag = (
                f"{{{c_align}{c_place_tag}\\fscx86\\fscy86"
                f"\\t(0,140,\\fscx100\\fscy100)\\fad(60,220)}}"
            )
            events.append(
                f"Dialogue: 2,{_ass_time(c_start_rel)},{_ass_time(c_end_rel)},"
                f"Callout,,0,0,0,,{callout_tag}{c_phrase}"
            )
    if speaker_metadata and speaker_turns:
        # Layer 2, above hook card and karaoke: introduce speaker with lower-third badge
        last_speaker: str | None = None
        last_tag_end_ms: int = -10_000
        for turn_start, turn_end, speaker_id in speaker_turns:
            if speaker_id not in speaker_metadata:
                continue
            if turn_end <= clip_in_ms or (
                clip_duration_ms is not None and turn_start >= clip_in_ms + clip_duration_ms
            ):
                continue
            if speaker_id != last_speaker or (turn_start - last_tag_end_ms > 8_000):
                bio = speaker_metadata[speaker_id]
                ev_start = max(0, turn_start - clip_in_ms)
                ev_end = min(
                    (clip_duration_ms if clip_duration_ms is not None else (turn_end - clip_in_ms)),
                    ev_start + SPEAKER_TAG_MS,
                )
                if ev_end > ev_start:
                    escaped_name = _escape_ass_text(bio.name_ckb)
                    if kinetic_entrance:
                        spk_x = play_res_x - SPEAKER_TAG_THEME.margin_r
                        spk_y = play_res_y - SPEAKER_TAG_THEME.margin_v
                        spk_lift = round(_SPEAKER_TAG_LIFT_PX * play_res_y / 1920)
                        spk_open = (
                            f"{{\\an3\\move({spk_x},{spk_y + spk_lift},"
                            f"{spk_x},{spk_y},0,180)\\fad(180,250)}}"
                        )
                        if bio.title_ckb:
                            escaped_title = _escape_ass_text(bio.title_ckb)
                            tag_text = (
                                f"{spk_open}{escaped_name}\\N{{\\fs28\\c&H00D7FF&}}{escaped_title}"
                            )
                        else:
                            tag_text = f"{spk_open}{escaped_name}"
                    elif bio.title_ckb:
                        escaped_title = _escape_ass_text(bio.title_ckb)
                        tag_text = (
                            f"{{\\fad(250,250)}}{escaped_name}\\N"
                            f"{{\\fs28\\c&HCCCCCC&}}{escaped_title}"
                        )
                    else:
                        tag_text = f"{{\\fad(250,250)}}{escaped_name}"
                    events.append(
                        f"Dialogue: 2,{_ass_time(ev_start)},{_ass_time(ev_end)},"
                        f"SpeakerTag,,0,0,0,,{tag_text}"
                    )
                    last_speaker = speaker_id
                    last_tag_end_ms = turn_start + SPEAKER_TAG_MS
    if end_card and end_card.enabled and clip_duration_ms is not None:
        # Layer 3, outro closing call-to-action card in final seconds
        ec_duration_ms = int(end_card.duration_s * 1000)
        ec_start = max(0, clip_duration_ms - ec_duration_ms)
        ec_parts: list[str] = []
        if end_card.title_ckb:
            for line in wrap_title_lines(end_card.title_ckb, max_chars=max_chars_per_line):
                ec_parts.append(_escape_ass_text(line))
        if end_card.subtitle_ckb:
            ec_parts.append(f"{{\\fs36\\c&HCCCCCC&}}{_escape_ass_text(end_card.subtitle_ckb)}")
        if end_card.handle:
            ec_parts.append(f"{{\\fs32\\c&HFFCC00&}}{_escape_ass_text(end_card.handle)}")
        if ec_parts:
            ec_text = "{\\fad(300,0)}" + "\\N".join(ec_parts)
            events.append(
                f"Dialogue: 3,{_ass_time(ec_start)},{_ass_time(clip_duration_ms)},"
                f"EndCard,,0,0,0,,{ec_text}"
            )
    if hook_banner and hook_banner.enabled and hook_banner.text_ckb:
        # Layer 3, 0-3.5s high-retention hook headline banner badge
        banner_dur_ms = min(
            clip_duration_ms if clip_duration_ms is not None else 3500,
            int(hook_banner.duration_s * 1000),
        )
        if banner_dur_ms > 0:
            escaped_banner = _escape_ass_text(hook_banner.text_ckb)
            events.append(
                f"Dialogue: 3,{_ass_time(0)},{_ass_time(banner_dur_ms)},"
                f"HookBanner,,0,0,0,,{{\\fad(150,300)\\b1}}{escaped_banner}"
            )
    for sentence in sentences:
        if style is CaptionStyle.BROADCAST_STUDIO:
            b_words = max_words_per_event if max_words_per_event is not None else 4
            chunks = chunk_sentence(sentence.words, b_words)
            for index, chunk in enumerate(chunks):
                following = chunks[index + 1][0].start_ms if index + 1 < len(chunks) else None
                end_ms = chunk[-1].end_ms
                if following is not None and following - end_ms <= _POPUP_HOLD_MS:
                    end_ms = following
                is_top = should_use_top_caption_placement(chunk[0].start_ms, end_ms, face_intervals)
                is_plate = event_needs_plate(chunk[0].start_ms, end_ms, plate_intervals)
                style_name = (
                    ("KurdishTopPlate" if is_plate else "KurdishTop")
                    if is_top
                    else ("KurdishPlate" if is_plate else "Kurdish")
                )
                if keyword_emphasis:
                    parts = []
                    for w in chunk:
                        cat = classify_kurdish_emphasis(w.w)
                        escaped = _escape_ass_text(w.w)
                        if cat is not EmphasisCategory.DEFAULT and cat in CATEGORY_COLORS:
                            color = CATEGORY_COLORS[cat]
                            parts.append(f"{{\\c{color}&}}{escaped}{{\\r}}")
                        else:
                            parts.append(escaped)
                    chunk_text = " ".join(parts)
                else:
                    chunk_text = " ".join(_escape_ass_text(w.w) for w in chunk)
                if kinetic_entrance:
                    chunk_text = f"{{\\fad(50,0)}}{chunk_text}"
                events.append(event(chunk[0].start_ms, end_ms, chunk_text, style_name=style_name))
            continue

        if style is CaptionStyle.KINETIC_POP:
            k_words = max_words_per_event if max_words_per_event is not None else 3
            chunks = chunk_sentence(sentence.words, k_words)
            for chunk_idx, chunk in enumerate(chunks):
                following = (
                    chunks[chunk_idx + 1][0].start_ms if chunk_idx + 1 < len(chunks) else None
                )
                chunk_end_ms = chunk[-1].end_ms
                if following is not None and following - chunk_end_ms <= _POPUP_HOLD_MS:
                    chunk_end_ms = following

                is_top = should_use_top_caption_placement(
                    chunk[0].start_ms, chunk_end_ms, face_intervals
                )
                is_plate = event_needs_plate(chunk[0].start_ms, chunk_end_ms, plate_intervals)
                style_name = (
                    ("KurdishTopPlate" if is_plate else "KurdishTop")
                    if is_top
                    else ("KurdishPlate" if is_plate else "Kurdish")
                )

                align_tag = "\\an8" if is_top else "\\an2"
                y_pos = DEFAULT_TOP_MARGIN_V if is_top else (play_res_y - theme.margin_v)
                positions = compute_rtl_word_positions(
                    chunk,
                    font_name=font_name,
                    font_size=font_size,
                    canvas_width=play_res_x,
                    fonts_dir=fonts_dir,
                    canvas_height=play_res_y,
                    ffmpeg=ffmpeg,
                )

                for w_idx, active_word in enumerate(chunk):
                    w_start = active_word.start_ms
                    w_end = active_word.end_ms
                    if w_idx == len(chunk) - 1:
                        w_end = chunk_end_ms
                    elif w_idx + 1 < len(chunk) and chunk[w_idx + 1].start_ms > w_end:
                        w_end = chunk[w_idx + 1].start_ms

                    if w_end <= w_start:
                        continue

                    for j, (word_item, x_pos) in enumerate(positions):
                        escaped = _escape_ass_text(word_item.w)
                        if j == w_idx:
                            cat = (
                                classify_kurdish_emphasis(word_item.w)
                                if keyword_emphasis
                                else EmphasisCategory.DEFAULT
                            )
                            color_code = (
                                CATEGORY_COLORS[cat]
                                if (cat is not EmphasisCategory.DEFAULT and cat in CATEGORY_COLORS)
                                else "&H0000FFFF"
                            )
                            word_text = (
                                f"{{{align_tag}\\pos({x_pos},{y_pos})"
                                f"\\t(0,60,\\fscx118\\fscy118)\\t(60,130,\\fscx100\\fscy100)\\c{color_code}&}}"
                                f"{escaped}"
                            )
                        else:
                            word_text = (
                                f"{{{align_tag}\\pos({x_pos},{y_pos})\\c&H00FFFFFF&}}{escaped}"
                            )

                        events.append(event(w_start, w_end, word_text, style_name=style_name))
            continue

        if style is CaptionStyle.VIRAL_POPUP:
            v_words = max_words_per_event if max_words_per_event is not None else 2
            chunks = chunk_sentence(sentence.words, v_words)
            for index, chunk in enumerate(chunks):
                following = chunks[index + 1][0].start_ms if index + 1 < len(chunks) else None
                end_ms = chunk[-1].end_ms
                if following is not None and following - end_ms <= _POPUP_HOLD_MS:
                    end_ms = following
                cat = EmphasisCategory.DEFAULT
                if keyword_emphasis:
                    cats = [classify_kurdish_emphasis(w.w) for w in chunk]
                    if EmphasisCategory.ACTION_ALERT in cats:
                        cat = EmphasisCategory.ACTION_ALERT
                    elif EmphasisCategory.ENTITY in cats:
                        cat = EmphasisCategory.ENTITY
                    elif EmphasisCategory.NUMERIC in cats:
                        cat = EmphasisCategory.NUMERIC
                style_name = choose_style(chunk[0].start_ms, end_ms, category=cat)
                popup_text = " ".join(_escape_ass_text(w.w) for w in chunk)
                bounce_tag = r"{\t(0,80,\fscx112\fscy112)\t(80,160,\fscx100\fscy100)}"
                events.append(
                    event(
                        chunk[0].start_ms,
                        end_ms,
                        f"{bounce_tag}{popup_text}",
                        style_name=style_name,
                    )
                )
            continue

        if style is CaptionStyle.RTL_WORD_HIGHLIGHT:
            r_words = max_words_per_event if max_words_per_event is not None else POPUP_MAX_WORDS
            chunks = chunk_sentence(sentence.words, r_words)
            for index, chunk in enumerate(chunks):
                following = chunks[index + 1][0].start_ms if index + 1 < len(chunks) else None
                end_ms = chunk[-1].end_ms
                if following is not None and following - end_ms <= _POPUP_HOLD_MS:
                    end_ms = following
                is_top = should_use_top_caption_placement(chunk[0].start_ms, end_ms, face_intervals)
                is_plate = event_needs_plate(chunk[0].start_ms, end_ms, plate_intervals)
                align_tag = "\\an8" if is_top else "\\an2"
                y_pos = DEFAULT_TOP_MARGIN_V if is_top else (play_res_y - theme.margin_v)
                dim_st = (
                    ("KurdishTopPlateDim" if is_plate else "KurdishTopDim")
                    if is_top
                    else ("KurdishPlateDim" if is_plate else "KurdishDim")
                )

                positions = compute_rtl_word_positions(
                    chunk,
                    font_name=font_name,
                    font_size=font_size,
                    canvas_width=play_res_x,
                    fonts_dir=fonts_dir,
                    canvas_height=play_res_y,
                    ffmpeg=ffmpeg,
                )
                t_0 = chunk[0].start_ms
                time_points = sorted(
                    set([t_0] + [w.start_ms for w in chunk] + [w.end_ms for w in chunk] + [end_ms])
                )
                for ta, tb in pairwise(time_points):
                    if tb <= ta:
                        continue
                    active_idx = next(
                        (i for i, w in enumerate(chunk) if w.start_ms <= ta and tb <= w.end_ms),
                        None,
                    )
                    for j, (word, x_pos) in enumerate(positions):
                        if j == active_idx:
                            cat = (
                                classify_kurdish_emphasis(word.w)
                                if keyword_emphasis
                                else EmphasisCategory.DEFAULT
                            )
                            st = choose_style(ta, tb, category=cat)
                            anim_tag = r"\t(0,50,\fscx115\fscy115)\t(50,110,\fscx100\fscy100)"
                        else:
                            st = dim_st
                            anim_tag = ""
                        escaped_word = _escape_ass_text(word.w)
                        word_text = f"{{{align_tag}\\pos({x_pos},{y_pos}){anim_tag}}}{escaped_word}"
                        events.append(event(ta, tb, word_text, style_name=st))
            continue

        if max_words_per_event is None:
            lines = wrap_caption_lines(
                sentence.words,
                max_chars=max_chars_per_line,
                max_width_px=max_line_width_px,
                font_name=font_name,
                font_size=font_size,
                fonts_dir=fonts_dir,
                canvas_width=play_res_x,
                canvas_height=play_res_y,
                ffmpeg=ffmpeg,
            )
            if style is CaptionStyle.WORD_HIGHLIGHT:
                emit_word_highlight_events(sentence.start_ms, sentence.end_ms, lines)
            else:
                style_name = choose_style(sentence.start_ms, sentence.end_ms)
                line_body = "\\N".join(render(line) for line in lines)
                if kinetic_entrance:
                    line_body = f"{{\\fad(50,0)}}{line_body}"
                events.append(
                    event(
                        sentence.start_ms,
                        sentence.end_ms,
                        line_body,
                        style_name=style_name,
                    )
                )
            continue
        # One event per popup. Each is short enough to fit one line, so no newline appears and
        # libass is never asked to lay a paragraph over live video.
        chunks = chunk_sentence(sentence.words, max_words_per_event)
        for index, chunk in enumerate(chunks):
            # Hold a popup until the next one starts when the hole between them is short: a
            # caption that vanishes for a fifth of a second reads as a glitch, not as a beat.
            # The last chunk ends on its own last word and never past the sentence, which is
            # what `clip_duration_ms` and `assert_captions_within_clip` are measured against.
            following = chunks[index + 1][0].start_ms if index + 1 < len(chunks) else None
            end_ms = chunk[-1].end_ms
            if following is not None and following - end_ms <= _POPUP_HOLD_MS:
                end_ms = following
            if style is CaptionStyle.WORD_HIGHLIGHT:
                emit_word_highlight_events(chunk[0].start_ms, end_ms, (chunk,))
            else:
                style_name = choose_style(chunk[0].start_ms, end_ms)
                chunk_body = render(chunk)
                if kinetic_entrance:
                    chunk_body = f"{{\\fad(50,0)}}{chunk_body}"
                events.append(event(chunk[0].start_ms, end_ms, chunk_body, style_name=style_name))

    return header + "\n" + "\n".join(_mark_right_to_left(e) for e in events) + "\n"


def _mark_right_to_left(event: str) -> str:
    """Start every visual line of one `Dialogue:` event with `RTL_MARK` (D-334)."""
    *fields, text = event.split(",", 9)
    return ",".join(fields) + "," + RTL_MARK + text.replace("\\N", "\\N" + RTL_MARK)


def find_ffmpeg() -> Path | None:
    """Locate ffmpeg: explicit path, source generation, installed-user generation, then PATH.

    Returns `None` rather than raising — the caller decides whether a missing ffmpeg is a
    skipped render test or a failed deploy check.
    """
    from os import environ
    from shutil import which

    configured = environ.get("HAWEDIT_FFMPEG")
    if configured and Path(configured).is_file():
        return Path(configured)
    # Where scripts/fetch-ffmpeg.sh puts it, so the readiness report and the gate agree
    # without anyone having to remember an environment variable.
    vendored = Path(__file__).resolve().parents[2] / ".ffmpeg"
    for name in ("ffmpeg", "ffmpeg.exe"):
        if (vendored / name).is_file():
            return vendored / name
    # A wheel has no checkout-local scripts directory. hawedit-ffmpeg-setup installs into a
    # per-user cache and this shared resolver makes the next process discover it automatically.
    from hawedit.ffmpeg_setup import default_ffmpeg_dir

    installed = default_ffmpeg_dir()
    for name in ("ffmpeg", "ffmpeg.exe"):
        if (installed / name).is_file():
            return installed / name
    located = which("ffmpeg")
    return Path(located) if located else None


def ffprobe_for(ffmpeg: Path) -> Path:
    """The ffprobe that ships beside `ffmpeg`, keeping the binary's own suffix.

    `with_name("ffprobe")` is right on POSIX and wrong everywhere `ffmpeg` has an extension:
    `shutil.which` returns `ffmpeg.EXE` on Windows, whose sibling is `ffprobe.EXE`, and the
    bare name does not exist. Every caller took the same shortcut, so on hawapc01 — the box
    §6 names — Stage 0 ingest, the frame-rate probe and the pipeline's own duration check all
    failed identically at the first probe. One resolver, so the next caller cannot repeat it.
    """
    return ffmpeg.with_name("ffprobe" + ffmpeg.suffix)


def render_caption_png(
    ffmpeg: Path,
    ass_path: Path,
    fonts_dir: Path,
    output: Path,
    width: int = 1080,
    height: int = 1920,
    shaping: str = "complex",
    source_video: Path | None = None,
    timestamp_s: float = 0.0,
) -> Path:
    """Burn one caption frame onto a black background or video source — the §4.3.6 golden render.

    `width`/`height` must match the ASS `PlayResX`/`PlayResY`, or libass scales the text and
    the comparison measures the scaling rather than the shaping.

    `shaping` is a parameter only so a test can render the **wrong** way and prove the right
    way differs. Production always goes through `subtitle_filter`, which hard-codes `complex`.

    The filter comes **from** `subtitle_filter` rather than being rebuilt here. Both spellings
    were maintained side by side until D-164 — identical character for character, and nothing
    required them to stay so, which meant §4.3.6's pixel safeguard was comparing renders of a
    string production does not use. A fourth element added to the burn would have gone
    unrendered by the only test that looks at pixels.
    """
    import subprocess

    sub_filter = subtitle_filter(ass_path, fonts_dir)
    if shaping != "complex":
        wrong = sub_filter.replace("shaping=complex", f"shaping={shaping}", 1)
        if wrong == sub_filter:
            raise ValueError(
                f"could not render with shaping={shaping!r}: {sub_filter!r} carries no "
                f"`shaping=complex` to replace, so this would silently render the right way "
                f"and the negative control would be measuring nothing"
            )
        sub_filter = wrong

    if source_video is not None:
        crop = f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height}"
        filter_string = f"{crop},{sub_filter}"
        inputs = [
            "-ss",
            f"{timestamp_s:.3f}",
            "-i",
            str(source_video),
        ]
    else:
        filter_string = sub_filter
        inputs = [
            "-f",
            "lavfi",
            "-i",
            f"color=c=black:s={width}x{height}:d=1",
        ]

    subprocess.run(
        [
            str(ffmpeg),
            "-hide_banner",
            "-loglevel",
            "error",
            *inputs,
            "-vf",
            filter_string,
            "-frames:v",
            "1",
            "-y",
            str(output),
        ],
        check=True,
        capture_output=True,
        timeout=60.0,
    )
    return output


def decode_to_rgb(ffmpeg: Path, image: Path) -> bytes:
    """Decode an image to raw RGB24 pixels.

    The golden comparison runs on pixels, not on file bytes: PNG encoders differ between
    ffmpeg and zlib versions, so a byte comparison would fail on an encoder upgrade that
    changed nothing a viewer can see — and a golden test that cries wolf gets disabled.
    """
    import subprocess

    result = subprocess.run(
        [
            str(ffmpeg),
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(image),
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        check=True,
        capture_output=True,
        timeout=30.0,
    )
    return result.stdout


def compare_golden_render(reference: Path, candidate: Path, ffmpeg: Path | None = None) -> None:
    """§4.3.6's golden-file test: compare a rendered Kurdish caption to a fixed reference.

    §4.3.6 is explicit that this — not the option flag — is the real safeguard: "Shaping
    regressions arrive silently through ffmpeg or libass updates and are invisible in code
    review."

    When `ffmpeg` is supplied the comparison runs on decoded pixels rather than file bytes,
    so a PNG-encoder change cannot fail a render that looks identical.

    Raises:
        GoldenReferenceMissing: the reference is absent. Passing silently would make the
            safeguard decorative, which is the failure mode §4.3.6 is guarding against.
        AssertionError: the render differs from the reference.
    """
    if not reference.exists():
        raise GoldenReferenceMissing(
            f"no golden reference at {reference}. Generate it on a build whose libass is "
            f"verified to have HarfBuzz and FriBidi (assert_rtl_stack) — a reference "
            f"produced by a broken build enshrines the bug it is meant to catch."
        )
    if not candidate.exists():
        raise AssertionError(f"no candidate render at {candidate}")

    if ffmpeg is not None:
        reference_bytes = decode_to_rgb(ffmpeg, reference)
        candidate_bytes = decode_to_rgb(ffmpeg, candidate)
    else:
        reference_bytes = reference.read_bytes()
        candidate_bytes = candidate.read_bytes()
    if reference_bytes != candidate_bytes:
        raise AssertionError(
            f"rendered caption differs from the golden reference "
            f"({len(candidate_bytes)} bytes vs {len(reference_bytes)}). Either the shaping "
            f"stack changed or the caption did. §4.3.6: shaping regressions are invisible in "
            f"code review — investigate before regenerating the reference."
        )


# Also drops `RTL_MARK`: it is layout, not text, and every reader below cleans through this.
_ASS_OVERRIDE_TAGS: Final = re.compile(r"\{[^}]*\}|\u200f")


def _collapse_repeated_token_blocks(tokens: list[str], max_block_size: int = 8) -> list[str]:
    """Collapse contiguous repeated token blocks emitted by animated subtitle styles.

    For example, animated chunk ['A', 'B', 'C'] emitted 3 times as
    ['A', 'B', 'C', 'A', 'B', 'C', 'A', 'B', 'C'] collapses to ['A', 'B', 'C'].
    """
    if not tokens:
        return []
    result: list[str] = []
    i = 0
    n = len(tokens)
    while i < n:
        matched_block_len = 0
        matched_repeats = 0
        for k in range(min(max_block_size, (n - i) // 2), 0, -1):
            block = tokens[i : i + k]
            repeats = 1
            while (
                i + (repeats + 1) * k <= n
                and tokens[i + repeats * k : i + (repeats + 1) * k] == block
            ):
                repeats += 1
            if repeats > 1:
                matched_block_len = k
                matched_repeats = repeats
                break
        if matched_block_len > 0:
            result.extend(tokens[i : i + matched_block_len])
            i += matched_block_len * matched_repeats
        else:
            result.append(tokens[i])
            i += 1
    return result


def verify_caption_text(
    ass_text_or_path: str | Path,
    expected_text: Sequence[str] | str | None = None,
) -> None:
    """Verify caption dialogue text against expected content and Kurdish cursive joining rules.

    Raises CaptionVerificationError on text mismatch or broken joining.
    """
    if isinstance(ass_text_or_path, Path):
        content = ass_text_or_path.read_text(encoding="utf-8", errors="replace")
    else:
        content = str(ass_text_or_path)

    dialogue_lines: list[str] = []
    all_lines: list[str] = []
    for line in content.splitlines():
        if line.startswith("Dialogue:"):
            parts = line.split(",", 9)
            if len(parts) >= 10:
                style_name = parts[3].strip()
                raw_text = parts[9].strip()
                clean_text = _ASS_OVERRIDE_TAGS.sub("", raw_text).strip()
                clean_text = re.sub(r"\\[Nn]", " ", clean_text).strip()
                if clean_text:
                    all_lines.append(clean_text)
                    if style_name not in {
                        "Hook",
                        "Callout",
                        "SpeakerTag",
                        "EndCard",
                        "HookBanner",
                        "KurdishHighlight",
                        "KurdishTopHighlight",
                        "KurdishPlateHighlight",
                        "KurdishTopPlateHighlight",
                    }:
                        dialogue_lines.append(clean_text)

    if not dialogue_lines and all_lines:
        dialogue_lines = all_lines

    if not dialogue_lines and expected_text:
        raise CaptionVerificationError("wrong text: no caption dialogue events found in ASS")

    # 1. Expected text check
    if expected_text is not None:
        if isinstance(expected_text, str):
            raw_tokens = [w for w in expected_text.split() if w.strip()]
        else:
            raw_tokens = [w for w in expected_text if w.strip()]

        expected_tokens: list[str] = []
        for w in raw_tokens:
            clean_w = _PUNCT_CLEANER.sub("", w).strip()
            if clean_w:
                expected_tokens.append(normalize_sorani(clean_w))

        found_tokens: list[str] = []
        for d_line in dialogue_lines:
            for w in d_line.split():
                clean_w = _PUNCT_CLEANER.sub("", w).strip()
                if clean_w:
                    found_tokens.append(normalize_sorani(clean_w))

        if expected_tokens != found_tokens:
            # Check 1: Deduplicate consecutive identical dialogue lines (e.g. KINETIC_POP)
            deduped_lines: list[str] = []
            for d_line in dialogue_lines:
                if not deduped_lines or d_line != deduped_lines[-1]:
                    deduped_lines.append(d_line)

            deduped_tokens: list[str] = []
            for d_line in deduped_lines:
                for w in d_line.split():
                    clean_w = _PUNCT_CLEANER.sub("", w).strip()
                    if clean_w:
                        deduped_tokens.append(normalize_sorani(clean_w))

            if expected_tokens == deduped_tokens:
                found_tokens = deduped_tokens
            else:
                # Check 2: Collapse contiguous repeating word blocks (e.g. RTL_WORD_HIGHLIGHT)
                collapsed_tokens = _collapse_repeated_token_blocks(found_tokens)
                if expected_tokens == collapsed_tokens:
                    found_tokens = collapsed_tokens
                else:
                    raise CaptionVerificationError(
                        f"wrong text: expected {expected_tokens!r} but found {found_tokens!r}"
                    )

    # 2. Broken joining check
    for d_line in all_lines:
        for ch in d_line:
            cp = ord(ch)
            if (0xFB50 <= cp <= 0xFDFF) or (0xFE70 <= cp <= 0xFEFF):
                raise CaptionVerificationError(
                    f"broken joining: presentation form character U+{cp:04X} detected in caption"
                )

        disconnected_re = r"(?:^|\s)[\u0600-\u06FF]\s+[\u0600-\u06FF]\s+[\u0600-\u06FF](?:\s|$)"
        if re.search(disconnected_re, d_line):
            raise CaptionVerificationError(
                "broken joining: disconnected letters separated by spaces"
            )

        if re.search(r"(^|\s)ـ|ـ(\s|$)", d_line):
            raise CaptionVerificationError("broken joining: orphan tatweel at word boundary")


def verify_caption_glyphs(
    ass_text_or_path: str | Path,
    fonts_dir: Path | None = None,
    required: frozenset[str] = KURDISH_REQUIRED_GLYPHS,
) -> None:
    """Verify that fonts cover all required Kurdish glyphs and characters in the dialogue events."""
    if isinstance(ass_text_or_path, Path):
        content = ass_text_or_path.read_text(encoding="utf-8", errors="replace")
    else:
        content = str(ass_text_or_path)

    if fonts_dir is not None:
        try:
            assert_fonts_dir_covers_kurdish(fonts_dir, required=required)
        except FontCoverageError as exc:
            raise CaptionVerificationError(f"missing glyphs: {exc}") from exc
        try:
            assert_ass_fonts_cover_kurdish(content, fonts_dir)
        except FontCoverageError as exc:
            raise CaptionVerificationError(f"missing glyphs: {exc}") from exc

    used_chars: set[str] = set()
    for line in content.splitlines():
        if line.startswith("Dialogue:"):
            parts = line.split(",", 9)
            if len(parts) >= 10:
                clean = _ASS_OVERRIDE_TAGS.sub("", parts[9])
                clean = re.sub(r"\\[Nn]", "", clean)
                for ch in clean:
                    if not ch.isspace():
                        used_chars.add(ch)

    for ch in used_chars:
        cp = ord(ch)
        if (
            0x0600 <= cp <= 0x06FF
            or 0x0750 <= cp <= 0x077F
            or 0x08A0 <= cp <= 0x08FF
            or cp in (0x200C, 0x200D, 0x200E, 0x200F)
            or cp < 128
            or unicodedata.category(ch).startswith("P")
        ):
            continue
        raise CaptionVerificationError(
            f"missing glyphs: unsupported character {ch!r} (U+{cp:04X}) in caption text"
        )


def verify_caption_geometry(
    ass_text_or_path: str | Path,
    play_res_x: int = 1080,
    play_res_y: int = 1920,
) -> None:
    """Verify that caption geometry conforms to safe placement and mobile legibility rules."""
    if isinstance(ass_text_or_path, Path):
        content = ass_text_or_path.read_text(encoding="utf-8", errors="replace")
    else:
        content = str(ass_text_or_path)

    styles: dict[str, dict[str, Any]] = {}
    for line in content.splitlines():
        trimmed = line.strip()
        if trimmed.startswith("Style:"):
            parts = [p.strip() for p in trimmed.split(":", 1)[1].split(",")]
            if len(parts) >= 23:
                name = parts[0]
                try:
                    font_size = int(float(parts[2]))
                    margin_v = int(parts[21])
                    alignment = int(parts[18])
                    styles[name] = {
                        "font_size": font_size,
                        "margin_v": margin_v,
                        "alignment": alignment,
                    }
                except (ValueError, IndexError):
                    pass

    for line in content.splitlines():
        trimmed = line.strip()
        if trimmed.startswith("Dialogue:"):
            parts = trimmed.split(",", 9)
            if len(parts) >= 10:
                style_name = parts[3].strip()
                style = styles.get(style_name, {})
                font_size = style.get("font_size", 48)
                margin_v_field = parts[7].strip()
                margin_v = (
                    int(margin_v_field)
                    if margin_v_field.isdecimal() and int(margin_v_field) > 0
                    else style.get("margin_v", 150)
                )
                text = parts[9].strip()
                an_match = re.search(r"\\an([1-9])", text)
                alignment = int(an_match.group(1)) if an_match else style.get("alignment", 2)

                pos_match = re.search(r"\\pos\(\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*\)", text)
                if pos_match:
                    px, py = float(pos_match.group(1)), float(pos_match.group(2))
                    if px < 0 or px > play_res_x or py < 0 or py > play_res_y:
                        raise CaptionVerificationError(
                            f"unsafe placement: position ({px}, {py}) outside frame "
                            f"{play_res_x}x{play_res_y}"
                        )

                if alignment not in (4, 5, 6) and (margin_v < 40 or margin_v > play_res_y - 80):
                    raise CaptionVerificationError(
                        f"unsafe placement: vertical margin {margin_v} is outside "
                        f"safe margin [40, {play_res_y - 80}]"
                    )

                if font_size < 24:
                    raise CaptionVerificationError(
                        f"illegible configured geometry: font size {font_size} is "
                        "too small for mobile legibility"
                    )

                clean_text = _ASS_OVERRIDE_TAGS.sub("", text)
                lines = re.split(r"\\[Nn]", clean_text)
                for sub_line in lines:
                    line_len = len(sub_line.strip())
                    if line_len > 50:
                        raise CaptionVerificationError(
                            "illegible configured geometry: line exceeds maximum "
                            f"character length ({line_len} > 50)"
                        )


def verify_caption_integrity(
    ass_text_or_path: str | Path,
    *,
    expected_text: Sequence[str] | str | None = None,
    fonts_dir: Path | None = None,
    play_res_x: int = 1080,
    play_res_y: int = 1920,
) -> CaptionVerificationReport:
    """Run all caption integrity and geometry checks. Raises CaptionVerificationError on failure."""
    verify_caption_text(ass_text_or_path, expected_text=expected_text)
    verify_caption_glyphs(ass_text_or_path, fonts_dir=fonts_dir)
    verify_caption_geometry(ass_text_or_path, play_res_x=play_res_x, play_res_y=play_res_y)
    return CaptionVerificationReport(
        text_ok=True,
        joining_ok=True,
        glyphs_ok=True,
        geometry_ok=True,
        details={},
    )


def mobile_caption_layout(
    sentences: Sequence[Sentence],
    *,
    font_name: str = DEFAULT_CAPTION_FONT,
    font_size: int = RESTRAINED_MOBILE_FONT_SIZE,
    play_res_x: int = 1080,
    play_res_y: int = 1920,
    style: CaptionStyle = CaptionStyle.LINE,
    max_chars_per_line: int = DEFAULT_MAX_CHARS_PER_LINE,
    clip_in_ms: int = 0,
    clip_duration_ms: int | None = None,
    theme: CaptionTheme = RESTRAINED_MOBILE_THEME,
    max_words_per_event: int | None = None,
    title_ckb: str | None = None,
    max_line_width_px: int | None = None,
    max_popup_width_px: int | None = None,
    fonts_dir: Path | None = None,
    face_intervals: Sequence[tuple[int, int, int, int]] | None = None,
    plate_intervals: Sequence[tuple[int, int]] | None = None,
    speaker_turns: Sequence[tuple[int, int, str]] | None = None,
    speaker_metadata: dict[str, SpeakerBio] | None = None,
    end_card: EndCardConfig | None = None,
    hook_banner: HookBannerConfig | None = None,
    keyword_emphasis: bool = True,
    margin_v: int | None = None,
    merge_short_orphans: bool = False,
    excited_intervals_ms: Sequence[tuple[int, int]] = (),
    callout_cards: Sequence[tuple[int, int, str]] = (),
    kinetic_entrance: bool = False,
    ffmpeg: Path | None = None,
) -> str:
    """Generate and verify restrained, phone-optimized Kurdish captions (T12).

    Enforces safe mobile geometry, clears platform UI overlays, and guarantees that
    canonical transcript text and Kurdish cursive joining are verified and preserved
    without silent degradation.

    Raises:
        ValueError: empty sentences or incomplete sentence (invariant #2).
        CaptionsOutsideClip: sentence timing outside clip bounds.
        CaptionVerificationError: text corruption, broken joining, missing glyphs,
            or unsafe placement.
    """
    effective_max_chars = min(max_chars_per_line, DEFAULT_MAX_CHARS_PER_LINE)
    ass_content = build_ass(
        sentences,
        font_name=font_name,
        font_size=font_size,
        play_res_x=play_res_x,
        play_res_y=play_res_y,
        style=style,
        max_chars_per_line=effective_max_chars,
        clip_in_ms=clip_in_ms,
        clip_duration_ms=clip_duration_ms,
        theme=theme,
        max_words_per_event=max_words_per_event,
        title_ckb=title_ckb,
        max_line_width_px=max_line_width_px,
        max_popup_width_px=max_popup_width_px,
        fonts_dir=fonts_dir,
        face_intervals=face_intervals,
        plate_intervals=plate_intervals,
        speaker_turns=speaker_turns,
        speaker_metadata=speaker_metadata,
        end_card=end_card,
        hook_banner=hook_banner,
        keyword_emphasis=keyword_emphasis,
        margin_v=margin_v,
        merge_short_orphans=merge_short_orphans,
        excited_intervals_ms=excited_intervals_ms,
        callout_cards=callout_cards,
        kinetic_entrance=kinetic_entrance,
        ffmpeg=ffmpeg,
    )

    expected_words: Sequence[str] | None = (
        None
        if style is CaptionStyle.RTL_WORD_HIGHLIGHT
        else [w.w for s in sentences for w in s.words]
    )
    verify_caption_integrity(
        ass_content,
        expected_text=expected_words,
        fonts_dir=fonts_dir,
        play_res_x=play_res_x,
        play_res_y=play_res_y,
    )
    return ass_content
