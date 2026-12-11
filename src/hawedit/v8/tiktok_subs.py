"""HawEdit V8 Module 3 — Viral TikTok Animated Kurdish (Sorani RTL) Subtitles (D-383).

Three strict fail-stop building blocks:
1. :func:`chunk_viral_kurdish_words` — 1 word (``>= 8`` chars or power word), 2 words
   default, 3 words ONLY when ``<= 14`` chars total & no pause ``> 260 ms``, never 4+.
2. :func:`render_tiktok_overlay_video` — HarfBuzz (``uharfbuzz``, Apache-2.0) + Skia
   (``skia-python``, BSD-3-Clause) 1080×1920 alpha overlay piped to FFmpeg with spring
   pop-in, sliding rounded active-word pill (Studio Gold / Electric Lime), and hook title.
3. :func:`build_viral_tiktok_ass` — Zero-dep ``libass`` fallback with 0.00 px ghosting.
"""

from __future__ import annotations

import importlib
import json
import math
import re
import subprocess
import tempfile
import unicodedata
import uuid
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final

from hawedit.captions import (
    ASS_ENCODING_AUTO,
    DEFAULT_CAPTION_FONT,
    RTL_MARK,
    _escape_ass_text,
    _is_valid_font_name,
    assert_font_covers_kurdish,
    find_ffmpeg,
)
from hawedit.placement_optimizer import PLATFORM_UI_EXCLUSIONS, PlatformProfile
from hawedit.sentences import Sentence
from hawedit.transcripts import Word
from hawedit.v8.face_occlusion import resolve_split_screen_caption_y
from hawedit.v8.styles import ClientStylePreset, resolve_client_style_preset

__all__ = [
    "ACTIVE_DARK_TEXT_HEX",
    "DEFAULT_FONT_SIZE_PX",
    "DEFAULT_LONG_WORD_CHARS",
    "DEFAULT_MAX_SHORT_3_CHARS",
    "DEFAULT_PAUSE_SPLIT_MS",
    "DEFAULT_Y_CENTER_PX",
    "END_CARD_DURATION_MS",
    "END_CARD_SPRING_MS",
    "HOOK_DURATION_MS",
    "INACTIVE_TEXT_HEX",
    "KURDISH_PROCLITICS",
    "PILL_GLIDE_MS",
    "POWER_PILL_HEX",
    "SPEAKER_BIO_END_MS",
    "SPEAKER_BIO_FADE_OUT_MS",
    "SPEAKER_BIO_SPRING_MS",
    "SPEAKER_BIO_START_MS",
    "SPRING_BOUNCE_MS",
    "STUDIO_GOLD_PILL_HEX",
    "VISUAL_INTERRUPT_CHEST_Y_PX",
    "VISUAL_INTERRUPT_FADE_OUT_MS",
    "VISUAL_INTERRUPT_MIN_START_MS",
    "VISUAL_INTERRUPT_SPRING_MS",
    "VISUAL_INTERRUPT_TOP_Y_PX",
    "OverlayBandMetadata",
    "SubtitleReadabilityMetrics",
    "TikTokSubtitleError",
    "ViralCaptionChunk",
    "ViralCaptionWord",
    "build_viral_tiktok_ass",
    "chunk_viral_kurdish_words",
    "chunks_to_srt_sentences",
    "compute_active_overlay_y_band",
    "dedup_proclitic_stutter_words",
    "dedup_proclitic_stutter_words_with_index_map",
    "measure_subtitle_readability",
    "overlay_band_metadata_path",
    "pace_viral_captions",
    "pill_glide_progress",
    "read_overlay_band_metadata",
    "render_tiktok_frame_rgba",
    "render_tiktok_overlay_video",
    "render_tiktok_preview_png",
    "resolve_speaker_bio_window_ms",
    "spring_bounce_scale",
]

DEFAULT_MAX_SHORT_3_CHARS: Final = 14
DEFAULT_LONG_WORD_CHARS: Final = 8
DEFAULT_PAUSE_SPLIT_MS: Final = 260
DEFAULT_FONT_SIZE_PX: Final = 90
DEFAULT_Y_CENTER_PX: Final = 1380
SPRING_BOUNCE_MS: Final = 140
PILL_GLIDE_MS: Final = 60
HOOK_DURATION_MS: Final = 2400
VISUAL_INTERRUPT_MIN_START_MS: Final = 2600
VISUAL_INTERRUPT_TOP_Y_PX: Final = 210
VISUAL_INTERRUPT_CHEST_Y_PX: Final = 1130
VISUAL_INTERRUPT_SPRING_MS: Final = 140
VISUAL_INTERRUPT_FADE_OUT_MS: Final = 200
SPEAKER_BIO_START_MS: Final = 2600
SPEAKER_BIO_END_MS: Final = 6200
SPEAKER_BIO_SPRING_MS: Final = 160
SPEAKER_BIO_FADE_OUT_MS: Final = 260
END_CARD_DURATION_MS: Final = 2000
END_CARD_SPRING_MS: Final = 180

STUDIO_GOLD_PILL_HEX: Final = "#FFD700"
POWER_PILL_HEX: Final = "#B8FF2E"
ACTIVE_DARK_TEXT_HEX: Final = "#0B0B0F"
INACTIVE_TEXT_HEX: Final = "#FFFFFF"
KURDISH_PROCLITICS: Final[frozenset[str]] = frozenset({"و", "لە", "بە", "بۆ", "کە", "ئەم", "ئەو"})
_CAPTION_NON_TRAILING: Final[frozenset[str]] = KURDISH_PROCLITICS | frozenset(
    {
        "وەکو",
        "لەسەر",
        "بەسەر",
        "لەناو",
        "لەگەڵ",
        "بەتایبەتی",
        "چونکە",
        "ئەگەر",
        "نەک",
        "بەڵام",
        "بێ",
        "یا",
        "یان",
        "پێش",
    }
)

_EDGE_PUNCT_RE: Final = re.compile(
    r"^[«»\"'“”‘’()\[\]{}،,.;:!؟?…\-–—\s]+|[«»\"'“”‘’()\[\]{}،,.;:!؟?…\-–—\s]+$"
)
_TERMINAL_PUNCT: Final[frozenset[str]] = frozenset(".!؟?؛…")
_NUMERAL_DIGIT_MAP: Final = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_NUMERAL_TOKEN_RE: Final = re.compile(r"^\d+(?:[.,]\d+)?$")
_SORANI_SCALE_WORDS: Final[frozenset[str]] = frozenset({"سەد", "هەزار", "ملیۆن", "ملیار"})
_SORANI_NUMERAL_WORDS: Final[frozenset[str]] = frozenset(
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
        "پازدە",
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
    }
)
_SORANI_UNIT_WORDS: Final[frozenset[str]] = frozenset(
    {
        "گرام",
        "گرامی",
        "گرامە",
        "ساڵ",
        "ساڵە",
        "ساڵی",
        "ساڵەی",
        "دۆلار",
        "دۆلاری",
        "دۆلارە",
        "یۆرۆ",
        "سەنت",
        "سەنتەکەش",
        "سەنتی",
        "دینار",
        "دیناری",
        "چرکە",
        "چرکەی",
        "خولەک",
        "خولەکی",
        "کاتژمێر",
        "کاتژمێری",
        "مانگ",
        "مانگە",
        "مانگی",
        "هەفتە",
        "ڕۆژ",
        "ڕۆژە",
        "ڕۆژی",
        "پارچە",
        "پارچەی",
        "جار",
        "جاری",
        "مەتر",
        "مەتری",
        "سەنتیمەتر",
        "کیلۆمەتر",
        "کیلۆ",
        "کیلۆی",
        "لیتر",
        "لیتری",
        "ملیۆن",
        "ملیار",
        "سەد",
        "هەزار",
        "%",
        "٪",
    }
)
_DISPLAY_SPLIT_WORD_FUSIONS: Final[dict[tuple[str, str], str]] = {
    ("لای", "ڤە"): "لایڤە",
    ("ئارکای", "بی"): "ئارکایڤی",
    ("نەدۆزیوە", "تۆ"): "نەدۆزیوەتەوە",
    ("دۆزیوە", "تۆ"): "دۆزیوەتەوە",
    ("کاڵکوڵەی", "شنی"): "کاڵکوڵەیشنی",
    ("کالکولەیشنی", "شنی"): "کالکولەیشنی",
    ("کاڵکوڵەیشنی", "شنی"): "کاڵکوڵەیشنی",
}
_CONTEXT_DISPLAY_SPLIT_WORD_FUSIONS: Final[dict[tuple[str, str], tuple[frozenset[str], str]]] = {
    ("دەست", "کرد"): (frozenset({"ژیری", "ژیریی"}), "دەستکرد"),
}
_PHONOLOGICAL_DEDUP_STRIP_RE: Final = re.compile(r"[\u200c\u200d\u200e\u200f\u0640]")
_PHONOLOGICAL_DEDUP_TRANS: Final = str.maketrans(
    {"ڵ": "ل", "ڕ": "ر", "ك": "ک", "ي": "ی", "ھ": "ه", "ة": "ە"}
)


def _norm_phonological_dedup(raw_tok: str) -> str:
    cleaned = _PHONOLOGICAL_DEDUP_STRIP_RE.sub("", _EDGE_PUNCT_RE.sub("", raw_tok.strip()))
    return cleaned.translate(_PHONOLOGICAL_DEDUP_TRANS)


_SUFFIX_DEDUP_STOPWORDS: Final[frozenset[str]] = frozenset(
    _norm_phonological_dedup(tok)
    for tok in (
        "ئەوە",
        "ئەمە",
        "لەبەر",
        "چونکە",
        "بەڵام",
        "هەموو",
        "زۆر",
        "بۆیە",
        "بۆچی",
        "کاتێک",
        "لەسەر",
        "لەناو",
        "ئێستا",
        "ئەگەر",
    )
)
_STEM_ECHO_EXCLUDED_PARTICLES: Final[frozenset[str]] = frozenset(
    _norm_phonological_dedup(tok)
    for tok in (
        "نا",
        "با",
        "چی",
        "تا",
        "ما",
        "دا",
        "جا",
        "یا",
        "دە",
        "خۆ",
        "بێ",
        "لێ",
        "پێ",
        "تێ",
    )
)
_STEM_ECHO_DEFINITE_SUFFIXES: Final[tuple[str, ...]] = (
    "یەکە",
    "یەکی",
    "یەکان",
    "یەکەم",
    "یەکەت",
    "یەکەی",
    "ەکە",
    "ەکی",
    "ەکان",
    "ەکەم",
    "ەکەت",
    "ەکەی",
    "انە",
)
_HEX_COLOR_RE: Final = re.compile(r"^#[0-9A-Fa-f]{6}$")
_DISALLOWED_WORD_CHARS_RE: Final = re.compile(r"[\r\n\v\f\x85\u2028\u2029\0]")
_RTL_BIDI: Final[frozenset[str]] = frozenset({"R", "AL"})
_LTR_BIDI: Final[frozenset[str]] = frozenset({"L", "EN", "AN"})
_NUM_BIDI: Final[frozenset[str]] = frozenset({"EN", "AN"})
# Strictly decorative/editorial punctuation & bidi control marks that may lack glyphs in a
# chosen Kurdish font (e.g. '✓' in Vazirmatn; '…', '—', '–', '•', '-' in NotoNaskhArabic).
# Kurdish/Arabic letters, Latin letters, and digits are NEVER mapped here and always fail-stop.
_DECORATIVE_GLYPH_FALLBACKS: Final[dict[str, tuple[str, ...]]] = {
    "\u2713": ("•", "—", "-", ""),
    "\u2714": ("•", "—", "-", ""),
    "\u2022": ("·", "-", ""),
    "\u00b7": ("•", "-", ""),
    "\u2026": ("...", "."),
    "\u2014": ("-", " "),
    "\u2013": ("-", " "),
    "-": (" ", ""),
    "\u200e": ("",),
    "\u200f": ("",),
}


class TikTokSubtitleError(RuntimeError):
    """Raised on any strict fail-stop violation in V8 viral subtitle rendering."""


@dataclass(frozen=True, slots=True)
class ViralCaptionWord:
    """One timed word inside a :class:`ViralCaptionChunk`."""

    index: int
    text: str
    start_ms: int
    end_ms: int
    is_power_word: bool = False

    def __post_init__(self) -> None:
        if self.index < 0:
            raise ValueError(f"word index must be >= 0, got {self.index}")
        if not self.text or not self.text.strip():
            raise ValueError("word text must be non-empty")
        if _DISALLOWED_WORD_CHARS_RE.search(self.text):
            raise ValueError(
                f"word text must be single-line without control/NUL chars, got {self.text!r}"
            )
        if self.start_ms < 0 or self.end_ms < self.start_ms:
            raise ValueError(f"invalid word range {self.start_ms}..{self.end_ms} ms")


@dataclass(frozen=True, slots=True)
class ViralCaptionChunk:
    """One viral TikTok display chunk (strictly 1–2 words, or 3 short words ``<= 14`` chars)."""

    words: tuple[ViralCaptionWord, ...]
    start_ms: int
    end_ms: int
    has_power_word: bool = False
    accent_color: str | None = None

    def __post_init__(self) -> None:
        if not 1 <= len(self.words) <= 3:
            raise ValueError(f"ViralCaptionChunk must hold 1..3 words, got {len(self.words)}")
        if self.start_ms < 0 or self.end_ms < self.start_ms:
            raise ValueError(f"invalid chunk range {self.start_ms}..{self.end_ms} ms")
        if self.accent_color is not None and not _HEX_COLOR_RE.match(self.accent_color):
            raise ValueError(f"accent_color must be #RRGGBB hex, got {self.accent_color!r}")

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)


@dataclass(frozen=True, slots=True)
class SubtitleReadabilityMetrics:
    """Reading-speed (CPS) and typography hygiene metrics for paced caption chunks."""

    chunk_count: int
    max_cps: float
    p95_cps: float
    mean_cps: float
    orphan_single_char_chunks: int
    max_line_chars: int


def measure_subtitle_readability(
    chunks: Sequence[ViralCaptionChunk],
) -> SubtitleReadabilityMetrics:
    """Compute CPS distribution, orphan single-char chunks, and max line length."""
    if not chunks:
        return SubtitleReadabilityMetrics(
            chunk_count=0,
            max_cps=0.0,
            p95_cps=0.0,
            mean_cps=0.0,
            orphan_single_char_chunks=0,
            max_line_chars=0,
        )
    cps_values: list[float] = []
    orphan_count = 0
    max_line_chars = 0
    for ch in chunks:
        text = ch.text.strip()
        line_len = len(text)
        if line_len > max_line_chars:
            max_line_chars = line_len
        if len(_clean(text)) <= 1:
            orphan_count += 1
        dur_s = max(1, ch.end_ms - ch.start_ms) / 1000.0
        cps_values.append(line_len / dur_s)
    cps_values.sort()
    n = len(cps_values)
    pos = 0.95 * (n - 1)
    lo = int(math.floor(pos))
    hi = min(n - 1, lo + 1)
    p95 = cps_values[lo] + (cps_values[hi] - cps_values[lo]) * (pos - lo)
    return SubtitleReadabilityMetrics(
        chunk_count=n,
        max_cps=cps_values[-1],
        p95_cps=p95,
        mean_cps=sum(cps_values) / n,
        orphan_single_char_chunks=orphan_count,
        max_line_chars=max_line_chars,
    )


def _clean(text: str) -> str:
    return _EDGE_PUNCT_RE.sub("", text.strip())


def _ends_sentence(text: str) -> bool:
    s = text.rstrip("«»\"'“”‘’()[] ")
    return bool(s) and s[-1] in _TERMINAL_PUNCT


def _is_numeral_unit_pair(left_text: str, right_text: str) -> bool:
    """Return True when ``left_text`` is a numeral and ``right_text`` is its unit/scale."""
    if _ends_sentence(left_text) or any(p in left_text for p in ("،", "؛", ";", ":")):
        return False
    if left_text.rstrip("«»\"'“”‘’()[] ").endswith(","):
        return False
    left_clean = _clean(left_text)
    right_clean = _clean(right_text)
    if not left_clean or not right_clean:
        return False
    left_norm = left_clean.translate(_NUMERAL_DIGIT_MAP)
    if left_clean in _SORANI_SCALE_WORDS and right_clean in _SORANI_SCALE_WORDS:
        return False
    is_num = left_clean in _SORANI_NUMERAL_WORDS or bool(_NUMERAL_TOKEN_RE.fullmatch(left_norm))
    return is_num and right_clean in _SORANI_UNIT_WORDS


_ATOMIC_SORANI_ACRONYM_BIGRAMS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("ئەی", "ئای"),
        ("جی", "پی"),
        ("پی", "تی"),
        ("بی", "وای"),
        ("وای", "دی"),
        ("وای", "فای"),
    }
)


def _is_bound_display_pair(left_text: str, right_text: str) -> bool:
    """Return True for atomic numeral+unit pairs, inflected Sorani acronyms, or 'وای لێ*'."""
    if _is_numeral_unit_pair(left_text, right_text):
        return True
    if _ends_sentence(left_text) or any(p in left_text for p in ("،", "؛", ";", ":")):
        return False
    if left_text.rstrip("«»\"'“”‘’()[] ").endswith(","):
        return False
    left_c = _clean(left_text)
    right_c = _clean(right_text)
    if (left_c, right_c) in _ATOMIC_SORANI_ACRONYM_BIGRAMS:
        return True
    if left_c == "ئەی" and right_c.startswith("ئای"):
        return True
    if left_c == "وای" and right_c.startswith(("دی", "فای", "لێ")):
        return True
    return left_c == "پی" and right_c.startswith("تی")


def chunk_viral_kurdish_words(
    words: Sequence[Word],
    *,
    power_word_indices: AbstractSet[int] = frozenset(),
    max_short_3_chars: int = DEFAULT_MAX_SHORT_3_CHARS,
    long_word_chars: int = DEFAULT_LONG_WORD_CHARS,
    pause_split_ms: int = DEFAULT_PAUSE_SPLIT_MS,
    hard_breaks_ms: Sequence[int] = (),
) -> tuple[ViralCaptionChunk, ...]:
    """Chunk ASR words into 1–2 (max 3 short ``<= 14`` char) viral TikTok Kurdish beats."""
    if max_short_3_chars < 3:
        raise ValueError(f"max_short_3_chars must be >= 3, got {max_short_3_chars}")
    if long_word_chars < 1:
        raise ValueError(f"long_word_chars must be >= 1, got {long_word_chars}")
    if pause_split_ms < 0:
        raise ValueError(f"pause_split_ms must be >= 0, got {pause_split_ms}")
    if not words:
        return ()

    def _crosses_break(
        end_ms: int,
        start_ms: int,
        left_start_ms: int | None = None,
        right_end_ms: int | None = None,
    ) -> bool:
        l_mid = ((left_start_ms + end_ms) // 2) if left_start_ms is not None else None
        r_mid = ((start_ms + right_end_ms) // 2) if right_end_ms is not None else None
        for br in hard_breaks_ms:
            if (
                (left_start_ms is None or left_start_ms < br)
                and (right_end_ms is None or right_end_ms > br)
                and end_ms <= br + 40
                and start_ms >= br - 40
            ):
                return True
            if l_mid is not None and r_mid is not None and l_mid < br <= r_mid:
                return True
        return False

    items: list[ViralCaptionWord] = []
    for idx, w in enumerate(words):
        raw = w.w.strip()
        is_pw = idx in power_word_indices
        parts = raw.split()
        if len(parts) <= 1:
            # Fuse bare ASR ezafe 'ی' onto the preceding token (e.g. '20' + 'ی' -> '20ی').
            if (
                raw == "ی"
                and items
                and not _ends_sentence(items[-1].text)
                and not _crosses_break(items[-1].end_ms, w.start_ms, items[-1].start_ms, w.end_ms)
                and (w.start_ms - items[-1].end_ms) <= 180
                and len(items[-1].text) <= 12
            ):
                prev = items[-1]
                items[-1] = ViralCaptionWord(
                    prev.index,
                    f"{prev.text}ی",
                    prev.start_ms,
                    max(prev.end_ms, w.end_ms),
                    prev.is_power_word or is_pw,
                )
                continue
            # Fuse display-only 2-to-1 ASR split words (preserving prev.index & Invariant #1).
            if (
                items
                and not _ends_sentence(items[-1].text)
                and not any(p in items[-1].text for p in ("،", ",", "؛", ";", ":"))
                and not _crosses_break(items[-1].end_ms, w.start_ms, items[-1].start_ms, w.end_ms)
                and (w.start_ms - items[-1].end_ms) <= 220
            ):
                prev = items[-1]
                prev_clean = _clean(prev.text)
                cur_clean = _clean(raw)
                fused_core = _DISPLAY_SPLIT_WORD_FUSIONS.get((prev_clean, cur_clean))
                if fused_core is None:
                    ctx_entry = _CONTEXT_DISPLAY_SPLIT_WORD_FUSIONS.get((prev_clean, cur_clean))
                    if (
                        ctx_entry is not None
                        and len(items) >= 2
                        and _clean(items[-2].text) in ctx_entry[0]
                    ):
                        fused_core = ctx_entry[1]
                if fused_core is not None:
                    lead_idx = prev.text.find(prev_clean) if prev_clean else -1
                    lead = prev.text[:lead_idx] if lead_idx > 0 else ""
                    trail_idx = raw.rfind(cur_clean) if cur_clean else -1
                    trail = raw[trail_idx + len(cur_clean) :] if trail_idx >= 0 else ""
                    items[-1] = ViralCaptionWord(
                        prev.index,
                        f"{lead}{fused_core}{trail}",
                        prev.start_ms,
                        max(prev.end_ms, w.end_ms),
                        prev.is_power_word or is_pw,
                    )
                    continue
                norm_prev = _norm_phonological_dedup(prev_clean)
                norm_next = _norm_phonological_dedup(cur_clean)
                # Display-only dedup of exact proclitic stutters created by 1:1 repairs ('لە لە').
                if norm_prev and norm_prev == norm_next and prev_clean in KURDISH_PROCLITICS:
                    items[-1] = ViralCaptionWord(
                        prev.index,
                        prev.text,
                        prev.start_ms,
                        max(prev.end_ms, w.end_ms),
                        prev.is_power_word or is_pw,
                    )
                    continue
                # Display-only dedup of bare-stem + inflected echo ('دی' + 'دییەکە' -> 'دییەکە').
                if (
                    len(norm_prev) >= 2
                    and prev_clean not in KURDISH_PROCLITICS
                    and norm_prev not in _SUFFIX_DEDUP_STOPWORDS
                    and norm_prev not in _STEM_ECHO_EXCLUDED_PARTICLES
                    and norm_next.startswith(norm_prev)
                    and norm_next[len(norm_prev) :].startswith(_STEM_ECHO_DEFINITE_SUFFIXES)
                ):
                    items[-1] = ViralCaptionWord(
                        prev.index,
                        raw,
                        prev.start_ms,
                        max(prev.end_ms, w.end_ms),
                        prev.is_power_word or is_pw,
                    )
                    continue
                if (
                    len(norm_next) >= 3
                    and len(norm_prev) >= len(norm_next) + 3
                    and norm_prev.endswith(norm_next)
                    and norm_next not in _SUFFIX_DEDUP_STOPWORDS
                ):
                    trail_idx = raw.rfind(cur_clean) if cur_clean else -1
                    trail = raw[trail_idx + len(cur_clean) :] if trail_idx >= 0 else ""
                    merged_text = (
                        f"{prev.text}{trail}"
                        if trail and not prev.text.endswith(trail)
                        else prev.text
                    )
                    items[-1] = ViralCaptionWord(
                        prev.index,
                        merged_text,
                        prev.start_ms,
                        max(prev.end_ms, w.end_ms),
                        prev.is_power_word or is_pw,
                    )
                    continue
            items.append(ViralCaptionWord(idx, raw, w.start_ms, w.end_ms, is_pw))
            continue
        # Expand space-separated multi-word ASR repairs (e.g. 'جوابت ئەیاتەوە') proportionally
        # within [w.start_ms, w.end_ms] so sub-ms slices never overflow into subsequent words.
        total_chars = sum(max(1, len(p)) for p in parts)
        span_ms = w.end_ms - w.start_ms
        cur_ms = w.start_ms
        cum_chars = 0
        for p_idx, part in enumerate(parts):
            cum_chars += max(1, len(part))
            if p_idx == len(parts) - 1:
                next_ms = w.end_ms
            elif span_ms >= len(parts):
                target = w.start_ms + round(span_ms * (cum_chars / total_chars))
                max_end = w.end_ms - (len(parts) - 1 - p_idx)
                next_ms = max(cur_ms + 1, min(max_end, target))
            else:
                target = w.start_ms + round(span_ms * (cum_chars / total_chars))
                next_ms = max(cur_ms, min(w.end_ms, target))
            items.append(ViralCaptionWord(idx, part, cur_ms, next_ms, is_pw))
            cur_ms = next_ms
    n = len(items)

    proclitic_lookahead_ms = max(pause_split_ms, 450)

    def is_solo(pos: int) -> bool:
        return items[pos].is_power_word or len(_clean(items[pos].text)) >= long_word_chars

    def is_bound_num_unit(a: int, b: int) -> bool:
        return (
            0 <= a < b < n
            and _is_bound_display_pair(items[a].text, items[b].text)
            and not _crosses_break(
                items[a].end_ms, items[b].start_ms, items[a].start_ms, items[b].end_ms
            )
            and (items[b].start_ms - items[a].end_ms) <= proclitic_lookahead_ms
        )

    def can_pair(a: int, b: int) -> bool:
        if b >= n:
            return False
        if is_bound_num_unit(a, b):
            return True
        return (
            not is_solo(a)
            and not is_solo(b)
            and not _ends_sentence(items[a].text)
            and not _crosses_break(
                items[a].end_ms, items[b].start_ms, items[a].start_ms, items[b].end_ms
            )
            and (items[b].start_ms - items[a].end_ms) <= pause_split_ms
        )

    chunks: list[ViralCaptionChunk] = []
    i = 0
    while i < n:
        group: tuple[ViralCaptionWord, ...]
        if (is_solo(i) and not is_bound_num_unit(i, i + 1)) or not can_pair(i, i + 1):
            group = (items[i],)
        else:
            compound_3_chain = is_bound_num_unit(i, i + 1) and is_bound_num_unit(i + 1, i + 2)
            double_proc_lead = (
                _clean(items[i].text) in _CAPTION_NON_TRAILING
                and _clean(items[i + 1].text) in _CAPTION_NON_TRAILING
            )
            three_char_limit = (
                max(max_short_3_chars, 28)
                if compound_3_chain
                else (max(max_short_3_chars, 24) if double_proc_lead else max_short_3_chars)
            )
            can_third = (
                can_pair(i + 1, i + 2)
                and len(f"{items[i].text} {items[i + 1].text} {items[i + 2].text}")
                <= three_char_limit
            )
            has_next_after_3 = (
                i + 3 < n
                and not _ends_sentence(items[i + 2].text)
                and not _crosses_break(
                    items[i + 2].end_ms,
                    items[i + 3].start_ms,
                    items[i + 2].start_ms,
                    items[i + 3].end_ms,
                )
                and (items[i + 3].start_ms - items[i + 2].end_ms) <= proclitic_lookahead_ms
            )
            dangles_after_3 = can_third and (
                (_clean(items[i + 2].text) in _CAPTION_NON_TRAILING and has_next_after_3)
                or is_bound_num_unit(i + 2, i + 3)
            )
            next_binds_num_unit = is_bound_num_unit(i + 1, i + 2)
            if _clean(items[i + 1].text) in _CAPTION_NON_TRAILING or next_binds_num_unit:
                has_next_after_2 = next_binds_num_unit or (
                    i + 2 < n
                    and not _ends_sentence(items[i + 1].text)
                    and not _crosses_break(
                        items[i + 1].end_ms,
                        items[i + 2].start_ms,
                        items[i + 1].start_ms,
                        items[i + 2].end_ms,
                    )
                    and (items[i + 2].start_ms - items[i + 1].end_ms) <= proclitic_lookahead_ms
                )
                if can_third and not dangles_after_3:
                    group = (items[i], items[i + 1], items[i + 2])
                elif has_next_after_2 and not is_bound_num_unit(i, i + 1):
                    group = (items[i],)  # avoid splitting proclitic or numeral+unit across chunks
                else:
                    group = (items[i], items[i + 1])
            elif can_third:
                ends_clause = (
                    i + 3 >= n
                    or _ends_sentence(items[i + 2].text)
                    or is_solo(i + 3)
                    or _crosses_break(
                        items[i + 2].end_ms,
                        items[i + 3].start_ms,
                        items[i + 2].start_ms,
                        items[i + 3].end_ms,
                    )
                    or (items[i + 3].start_ms - items[i + 2].end_ms) > pause_split_ms
                )
                leads_proc = _clean(items[i].text) in _CAPTION_NON_TRAILING and (
                    ends_clause or can_pair(i + 3, i + 4)
                )
                group = (
                    (items[i], items[i + 1], items[i + 2])
                    if not dangles_after_3 and (ends_clause or leads_proc)
                    else (items[i], items[i + 1])
                )
            else:
                group = (items[i], items[i + 1])
        i += len(group)
        chunks.append(
            ViralCaptionChunk(
                words=group,
                start_ms=group[0].start_ms,
                end_ms=max(w.end_ms for w in group),
                has_power_word=any(w.is_power_word for w in group),
            )
        )
    return tuple(chunks)


def dedup_proclitic_stutter_words_with_index_map(
    words: Sequence[Word],
    *,
    hard_breaks_ms: Sequence[int] = (),
    max_gap_ms: int = 350,
) -> tuple[tuple[Word, ...], dict[int, tuple[int, ...]]]:
    """Collapse consecutive identical Sorani proclitic stutters and return exact src->dst mapping.

    Merges adjacent proclitic stutters (e.g. ``'لە' + 'لە' -> 'لە'`` with span
    ``[w0.start_ms, max(w0.end_ms, w1.end_ms)]``) on the canonical ``Word`` sequence itself
    so ``.words.json`` and ``.v8.srt`` stay in exact 1:1 token parity (Bit 3), even when adjacent
    words share identical ``start_ms`` timestamps (e.g. 1 ms ``op="split"`` tokens).
    """
    if len(words) < 2:
        return tuple(words), {i: (i,) for i in range(len(words))}
    breaks = tuple(sorted(set(hard_breaks_ms)))

    def _crosses(a_end: int, b_start: int, a_start: int, b_end: int) -> bool:
        if not breaks:
            return False
        a_mid = (a_start + a_end) // 2
        b_mid = (b_start + b_end) // 2
        return any(
            (a_start < br < b_end and a_end <= br + 40 and b_start >= br - 40)
            or (a_mid < br <= b_mid)
            for br in breaks
        )

    out: list[Word] = []
    idx_map: dict[int, tuple[int, ...]] = {}
    for src_i, w in enumerate(words):
        if out:
            prev = out[-1]
            prev_clean = _clean(prev.w)
            cur_clean = _clean(w.w)
            if (
                len(prev.w.split()) == 1
                and len(w.w.split()) == 1
                and not _ends_sentence(prev.w)
                and not any(p in prev.w for p in ("،", ",", "؛", ";", ":"))
                and not _crosses(prev.end_ms, w.start_ms, prev.start_ms, w.end_ms)
                and (w.start_ms - prev.end_ms) <= max_gap_ms
                and prev_clean in KURDISH_PROCLITICS
            ):
                norm_prev = _norm_phonological_dedup(prev_clean)
                norm_next = _norm_phonological_dedup(cur_clean)
                if norm_prev and norm_prev == norm_next:
                    out[-1] = Word(
                        w=prev.w,
                        start_ms=prev.start_ms,
                        end_ms=max(prev.end_ms, w.end_ms),
                        conf=max(prev.conf, w.conf),
                    )
                    idx_map[src_i] = (len(out) - 1,)
                    continue
        idx_map[src_i] = (len(out),)
        out.append(w)
    return tuple(out), idx_map


def dedup_proclitic_stutter_words(
    words: Sequence[Word],
    *,
    hard_breaks_ms: Sequence[int] = (),
    max_gap_ms: int = 350,
) -> tuple[Word, ...]:
    """Collapse consecutive identical Sorani proclitic stutters on canonical ``Word`` streams."""
    deduped, _ = dedup_proclitic_stutter_words_with_index_map(
        words, hard_breaks_ms=hard_breaks_ms, max_gap_ms=max_gap_ms
    )
    return deduped


def pace_viral_captions(
    words: Sequence[Word],
    *,
    duration_ms: int,
    power_word_indices: AbstractSet[int] = frozenset(),
    hard_breaks_ms: Sequence[int] = (),
    soft_breaks_ms: Sequence[int] = (),
) -> tuple[ViralCaptionChunk, ...]:
    """Give short caption phrases more reading time while their word highlight stays aligned."""
    strict_breaks = tuple(sorted(set(hard_breaks_ms)))
    all_breaks = (
        tuple(sorted(set(hard_breaks_ms) | set(soft_breaks_ms)))
        if soft_breaks_ms
        else strict_breaks
    )
    groups = chunk_viral_kurdish_words(
        words, power_word_indices=power_word_indices, hard_breaks_ms=all_breaks
    )

    def _crosses_breaks(
        left: ViralCaptionChunk, right: ViralCaptionChunk, breaks: Sequence[int]
    ) -> bool:
        if not breaks:
            return False
        l_mid = (left.start_ms + left.end_ms) // 2
        r_mid = (right.start_ms + right.end_ms) // 2
        return any(
            (
                left.start_ms < br < right.end_ms
                and left.end_ms <= br + 40
                and right.start_ms >= br - 40
            )
            or (l_mid < br <= r_mid)
            for br in breaks
        )

    def _crosses_hard(left: ViralCaptionChunk, right: ViralCaptionChunk) -> bool:
        return _crosses_breaks(left, right, strict_breaks)

    def _crosses_any(left: ViralCaptionChunk, right: ViralCaptionChunk) -> bool:
        return _crosses_breaks(left, right, all_breaks)

    target_ms = 650
    merged: list[ViralCaptionChunk] = []
    for g_idx, chunk in enumerate(groups):
        if merged:
            prior = merged[-1]
            combined = prior.words + chunk.words
            crosses_break = _crosses_any(prior, chunk)
            has_next_close = (
                g_idx + 1 < len(groups)
                and not _crosses_any(chunk, groups[g_idx + 1])
                and (groups[g_idx + 1].start_ms - chunk.end_ms) <= 450
            )
            dangles_end = has_next_close and (
                _clean(chunk.words[-1].text) in _CAPTION_NON_TRAILING
                or _is_bound_display_pair(chunk.words[-1].text, groups[g_idx + 1].words[0].text)
            )
            prior_all_dangling = 1 <= len(prior.words) <= 2 and all(
                _clean(pw.text) in _CAPTION_NON_TRAILING for pw in prior.words
            )
            prior_is_dangling_proc = (
                (
                    prior_all_dangling
                    or (
                        len(prior.words) == 1
                        and _is_bound_display_pair(prior.words[0].text, chunk.words[0].text)
                    )
                )
                and len(combined) <= 3
                and len(prior.text) + len(chunk.text) + 1 <= 24
                and chunk.start_ms - prior.end_ms <= 450
                and not crosses_break
                and not _ends_sentence(prior.words[-1].text)
            )
            if prior_is_dangling_proc or (
                min(prior.end_ms - prior.start_ms, chunk.end_ms - chunk.start_ms) < target_ms
                and len(combined) <= 3
                and len(prior.text) + len(chunk.text) + 1 <= 21
                and chunk.start_ms - prior.end_ms <= 140
                and chunk.end_ms - prior.start_ms <= 1450
                and not crosses_break
                and not dangles_end
                and not _ends_sentence(prior.words[-1].text)
            ):
                merged[-1] = replace(
                    prior,
                    words=combined,
                    end_ms=max(prior.end_ms, chunk.end_ms),
                    has_power_word=prior.has_power_word or chunk.has_power_word,
                )
                continue
        merged.append(chunk)

    merged = [c for c in merged if c.start_ms < duration_ms]

    def _chunk_from_words(words_seq: tuple[ViralCaptionWord, ...]) -> ViralCaptionChunk:
        return ViralCaptionChunk(
            words=words_seq,
            start_ms=words_seq[0].start_ms,
            end_ms=max(w.end_ms for w in words_seq),
            has_power_word=any(w.is_power_word for w in words_seq),
        )

    # Carry forward 1 or 2 consecutive trailing dangling particles (e.g. 'کە لە', 'و لە') from any
    # non-final chunk into the next chunk so SRT cues never terminate on dangling particles.
    c_idx = 0
    while c_idx + 1 < len(merged):
        cur_c = merged[c_idx]
        nxt_c = merged[c_idx + 1]
        if (
            not _ends_sentence(cur_c.words[-1].text)
            and not _crosses_any(cur_c, nxt_c)
            and (nxt_c.start_ms - cur_c.end_ms) <= 450
        ):
            tail_n = 0
            for cw in reversed(cur_c.words):
                if _clean(cw.text) in _CAPTION_NON_TRAILING and tail_n < 2:
                    tail_n += 1
                else:
                    break
            if tail_n > 0:
                if (
                    len(cur_c.words) > tail_n
                    and len(nxt_c.words) + tail_n <= 3
                    and not _is_bound_display_pair(
                        cur_c.words[-tail_n - 1].text, cur_c.words[-tail_n].text
                    )
                ):
                    carry = cur_c.words[-tail_n:]
                    merged[c_idx] = _chunk_from_words(cur_c.words[:-tail_n])
                    merged[c_idx + 1] = _chunk_from_words(carry + nxt_c.words)
                    c_idx += 1
                    continue
                if len(cur_c.words) == tail_n:
                    comb_w = cur_c.words + nxt_c.words
                    if len(comb_w) <= 3:
                        merged[c_idx] = _chunk_from_words(comb_w)
                        merged.pop(c_idx + 1)
                        continue
                    if (
                        tail_n == 2
                        and len(nxt_c.words) >= 2
                        and _clean(nxt_c.words[0].text) not in _CAPTION_NON_TRAILING
                        and not _is_bound_display_pair(nxt_c.words[0].text, nxt_c.words[1].text)
                    ):
                        # Rebalance ('کە', 'لە') + ('w0', 'w1') -> ('کە', 'لە', 'w0') + ('w1',)
                        merged[c_idx] = _chunk_from_words((*cur_c.words, nxt_c.words[0]))
                        merged[c_idx + 1] = _chunk_from_words(nxt_c.words[1:])
                        c_idx += 1
                        continue
        c_idx += 1

    # Force-absorb micro-orphan chunks (< 180 ms available display window) into an adjacent
    # non-hard-break chunk via direct merge (<= 3 words) or 2-chunk rebalance (preserving the
    # strict 1..3-word TikTok law) so 1-frame / 75 CPS flash cues can never be emitted.
    micro_orphan_ms = 180
    flash_floor_ms = 160

    def _window_bounds(
        c_start: int,
        c_end: int,
        prev_bound: int,
        next_start: int,
        *,
        breaks: Sequence[int] = all_breaks,
    ) -> tuple[int, int]:
        start = max(0, c_start, prev_bound)
        ceiling = min(next_start, duration_ms)
        near_break = next(
            (br for br in strict_breaks if 0 < br - start <= 40 and c_end > br + 40),
            None,
        )
        if near_break is not None and near_break < ceiling:
            start = near_break
        if start >= duration_ms or ceiling <= start:
            return start, start
        base_end = min(max(start + 1, c_end), ceiling)
        next_break = min((br for br in breaks if br >= base_end), default=ceiling)
        hold_ceiling = max(base_end, min(ceiling, next_break))
        return start, hold_ceiling

    def _avail_ms(items: list[ViralCaptionChunk], pos: int) -> int:
        p_end = items[pos - 1].end_ms if pos > 0 else 0
        n_start = items[pos + 1].start_ms if pos + 1 < len(items) else duration_ms
        w_start, w_end = _window_bounds(items[pos].start_ms, items[pos].end_ms, p_end, n_start)
        return max(0, w_end - w_start)

    max_passes = len(merged) * 2 + 4
    for _ in range(max_passes):
        changed_pass = False
        for pos in range(len(merged)):
            avail = _avail_ms(merged, pos)
            if avail >= micro_orphan_ms:
                continue
            is_flash = avail < flash_floor_ms
            allow_soft_rescue = is_flash and len(merged[pos].words) == 1
            rescue_breaks = strict_breaks if allow_soft_rescue else all_breaks
            max_span = 3000 if is_flash else 2200
            max_gap = 600 if is_flash else 350

            best_key: tuple[int, int, int, int, int, int] | None = None
            best_slice: tuple[int, int] | None = None
            best_replacement: list[ViralCaptionChunk] | None = None

            neighbors: list[tuple[int, int]] = []
            if pos > 0:
                neighbors.append((pos - 1, pos + 1))
            if pos + 1 < len(merged):
                neighbors.append((pos, pos + 2))

            for sl_start, sl_end in neighbors:
                left = merged[sl_start]
                right = merged[sl_start + 1]
                if _crosses_breaks(left, right, rescue_breaks):
                    continue
                gap = max(0, right.start_ms - left.end_ms)
                if gap > max_gap:
                    continue
                all_words = left.words + right.words
                same_sent = not _ends_sentence(left.words[-1].text)
                prev_bound = merged[sl_start - 1].end_ms if sl_start > 0 else 0
                next_bound = merged[sl_end].start_ms if sl_end < len(merged) else duration_ms

                if len(all_words) <= 3:
                    merged_chunk = _chunk_from_words(all_words)
                    span = merged_chunk.end_ms - merged_chunk.start_ms
                    if span <= max_span:
                        ms_start, ms_end = _window_bounds(
                            merged_chunk.start_ms,
                            merged_chunk.end_ms,
                            prev_bound,
                            next_bound,
                            breaks=rescue_breaks,
                        )
                        new_dur = max(0, ms_end - ms_start)
                        dangles = (
                            sl_end < len(merged)
                            and not _crosses_any(merged_chunk, merged[sl_end])
                            and (
                                _clean(merged_chunk.words[-1].text) in _CAPTION_NON_TRAILING
                                or _is_bound_display_pair(
                                    merged_chunk.words[-1].text, merged[sl_end].words[0].text
                                )
                            )
                        )
                        cand_key = (
                            0 if new_dur >= micro_orphan_ms else 1,
                            0 if same_sent else 1,
                            0 if span <= 2200 and gap <= 350 else 1,
                            1 if dangles else 0,
                            gap,
                            len(merged_chunk.text),
                        )
                        if best_key is None or cand_key < best_key:
                            best_key = cand_key
                            best_slice = (sl_start, sl_end)
                            best_replacement = [merged_chunk]
                else:
                    old_min = min(_avail_ms(merged, sl_start), _avail_ms(merged, sl_start + 1))
                    for split_k in range(1, len(all_words)):
                        if split_k > 3 or (len(all_words) - split_k) > 3:
                            continue
                        w1 = all_words[:split_k]
                        w2 = all_words[split_k:]
                        c1 = _chunk_from_words(w1)
                        c2 = _chunk_from_words(w2)
                        if _crosses_breaks(c1, c2, rescue_breaks):
                            continue
                        if _is_bound_display_pair(w1[-1].text, w2[0].text):
                            continue
                        if max(c1.end_ms - c1.start_ms, c2.end_ms - c2.start_ms) > max_span:
                            continue
                        s1, e1 = _window_bounds(
                            c1.start_ms, c1.end_ms, prev_bound, c2.start_ms, breaks=rescue_breaks
                        )
                        d1 = max(0, e1 - s1)
                        s2, e2 = _window_bounds(
                            c2.start_ms, c2.end_ms, c1.end_ms, next_bound, breaks=rescue_breaks
                        )
                        d2 = max(0, e2 - s2)
                        new_min = min(d1, d2)
                        if new_min <= old_min:
                            continue
                        dangles = _clean(w1[-1].text) in _CAPTION_NON_TRAILING
                        cand_key = (
                            0 if new_min >= micro_orphan_ms else 1,
                            0 if same_sent else 1,
                            1,
                            1 if dangles else 0,
                            -new_min,
                            gap,
                        )
                        if best_key is None or cand_key < best_key:
                            best_key = cand_key
                            best_slice = (sl_start, sl_end)
                            best_replacement = [c1, c2]

            if best_slice is not None and best_replacement is not None:
                merged[best_slice[0] : best_slice[1]] = best_replacement
                changed_pass = True
                break
        if not changed_pass:
            break

    def _min_chunk_display_ms(ch: ViralCaptionChunk) -> int:
        clean_vis = " ".join(ch.text.replace("\u200e", "").replace("\u200f", "").split())
        return max(280, math.ceil(len(clean_vis) * 43))

    paced: list[ViralCaptionChunk] = []
    for index, chunk in enumerate(merged):
        if chunk.start_ms >= duration_ms:
            continue
        prev_end = paced[-1].end_ms if paced else 0
        start = max(0, chunk.start_ms, prev_end)
        next_start = merged[index + 1].start_ms if index + 1 < len(merged) else duration_ms
        # Never extend past the next chunk's start (prevents overlapping cues in SRT/HyperFrames).
        ceiling = min(next_start, duration_ms)
        near_break = next(
            (br for br in strict_breaks if 0 < br - start <= 40 and chunk.end_ms > br + 40),
            None,
        )
        if near_break is not None and near_break + flash_floor_ms <= ceiling:
            start = near_break
        if start >= duration_ms:
            # Spoken chunk began inside the clip but prior cues consumed time up to duration_ms.
            # Preserve Invariant #1: absorb into paced[-1] if safe, else reclaim 1 ms from tail.
            if (
                paced
                and len(paced[-1].words) + len(chunk.words) <= 3
                and not _crosses_hard(paced[-1], chunk)
            ):
                prv_p = paced[-1]
                comb_words = _clamp_chunk_words_to_bounds(
                    (*prv_p.words, *chunk.words), prv_p.start_ms, prv_p.end_ms
                )
                paced[-1] = replace(
                    prv_p,
                    words=comb_words,
                    has_power_word=prv_p.has_power_word or chunk.has_power_word,
                )
                continue
            donor = next(
                (
                    k
                    for k in range(len(paced) - 1, -1, -1)
                    if paced[k].end_ms - paced[k].start_ms >= 2
                ),
                None,
            )
            if donor is None:
                continue
            d_chunk = paced[donor]
            d_end = d_chunk.end_ms - 1
            paced[donor] = replace(
                d_chunk,
                words=_clamp_chunk_words_to_bounds(d_chunk.words, d_chunk.start_ms, d_end),
                end_ms=d_end,
            )
            for shift_i in range(donor + 1, len(paced)):
                sc = paced[shift_i]
                ns, ne = sc.start_ms - 1, sc.end_ms - 1
                paced[shift_i] = replace(
                    sc,
                    words=_clamp_chunk_words_to_bounds(sc.words, ns, ne),
                    start_ms=ns,
                    end_ms=ne,
                )
            prev_end = paced[-1].end_ms
            start = prev_end
            ceiling = duration_ms
        if ceiling <= start:
            # Sub-ms expanded or touching chunks must NEVER be dropped (Invariant #1).
            if (
                paced
                and len(paced[-1].words) + len(chunk.words) <= 3
                and not _crosses_hard(paced[-1], chunk)
                and not _ends_sentence(paced[-1].words[-1].text)
            ):
                prv_p = paced[-1]
                new_end = max(prv_p.end_ms, min(duration_ms, chunk.end_ms))
                comb_words = _clamp_chunk_words_to_bounds(
                    (*prv_p.words, *chunk.words), prv_p.start_ms, new_end
                )
                paced[-1] = replace(
                    prv_p,
                    words=comb_words,
                    end_ms=new_end,
                    has_power_word=prv_p.has_power_word or chunk.has_power_word,
                )
                continue
            ceiling = min(duration_ms, start + 1)
        base_end = min(max(start + 1, chunk.end_ms), ceiling)
        # Never extend post-speech hold past an upcoming break (e.g. solo -> 50/50 split cut).
        next_break = min((br for br in all_breaks if br >= base_end), default=ceiling)
        hold_ceiling = max(base_end, min(ceiling, next_break))
        # Reserve up to 80 ms of pre-speech lead-in headroom when next_chunk itself is CPS-tight.
        if (
            index + 1 < len(merged)
            and hold_ceiling > base_end
            and not _crosses_any(chunk, merged[index + 1])
        ):
            nxt_chunk = merged[index + 1]
            nxt_min_ms = _min_chunk_display_ms(nxt_chunk)
            nxt_after_start = merged[index + 2].start_ms if index + 2 < len(merged) else duration_ms
            nxt_break = min(
                (br for br in all_breaks if br >= nxt_chunk.end_ms),
                default=min(nxt_after_start, duration_ms),
            )
            nxt_ceil = max(nxt_chunk.end_ms, min(nxt_after_start, duration_ms, nxt_break))
            nxt_avail_ms = nxt_ceil - nxt_chunk.start_ms
            if nxt_avail_ms < nxt_min_ms:
                needed_by_next = min(80, nxt_min_ms - nxt_avail_ms)
                hold_ceiling = max(base_end, min(hold_ceiling, next_start - needed_by_next))
        std_end = max(
            base_end,
            min(start + target_ms, chunk.end_ms + 240, hold_ceiling),
        )
        min_display_ms = _min_chunk_display_ms(chunk)
        # Lift any chunk (including >= 16-char lines > target_ms) to a comfortable reading floor
        # (<= 23.3 CPS) using available post-speech pause without crossing next_chunk or breaks.
        if std_end - start < min_display_ms:
            end = max(std_end, min(start + min_display_ms, hold_ceiling))
        else:
            end = std_end
        # D-400: Pre-speech lead-in CPS smoothing — if a rapid chunk still sits below comfortable
        # display duration (~24 CPS), borrow up to 80 ms of silence before start without crossing
        # the prior chunk or a break.
        prev_break = max((br for br in all_breaks if br <= start), default=prev_end)
        lead_floor = max(prev_end, prev_break)
        if end - start < min_display_ms and start > lead_floor:
            deficit = min_display_ms - (end - start)
            lead_in = min(80, deficit, start - lead_floor)
            if lead_in > 0:
                start -= lead_in
        # Rescue unmergeable micro-orphan (< flash_floor_ms): single-word flash cues may cross
        # soft_breaks_ms (never hard_breaks_ms) so 140 ms flash cues like 'پێش' never ship.
        if end - start < flash_floor_ms:
            can_cross_soft = len(chunk.words) == 1
            rescue_br = strict_breaks if can_cross_soft else all_breaks
            if can_cross_soft:
                next_hard = min((br for br in strict_breaks if br >= base_end), default=ceiling)
                soft_hold_ceil = max(base_end, min(ceiling, next_hard))
                if soft_hold_ceil > end:
                    end = min(start + flash_floor_ms, soft_hold_ceil)
            if can_cross_soft and end - start < flash_floor_ms:
                prev_hard = max((br for br in strict_breaks if br <= start), default=prev_end)
                soft_lead_floor = max(prev_end, prev_hard)
                if start > soft_lead_floor:
                    deficit = flash_floor_ms - (end - start)
                    start -= min(deficit, start - soft_lead_floor)
            if (
                end - start < flash_floor_ms
                and index + 1 < len(merged)
                and not (
                    _crosses_hard(chunk, merged[index + 1])
                    if can_cross_soft
                    else _crosses_any(chunk, merged[index + 1])
                )
            ):
                nxt_end = min(
                    duration_ms,
                    max(merged[index + 1].end_ms, merged[index + 1].start_ms + flash_floor_ms),
                )
                wanted_end = min(duration_ms, start + flash_floor_ms)
                if nxt_end - wanted_end >= flash_floor_ms and not any(
                    end < br <= wanted_end for br in rescue_br
                ):
                    end = wanted_end
            if can_cross_soft and end - start < flash_floor_ms and paced:
                prv_p = paced[-1]
                wanted_start = max(0, end - flash_floor_ms)
                if (
                    wanted_start < start
                    and wanted_start <= prv_p.end_ms
                    and (wanted_start - prv_p.start_ms) >= max(flash_floor_ms, len(prv_p.words))
                    and not _crosses_hard(prv_p, chunk)
                    and not any(wanted_start <= br <= start for br in strict_breaks)
                ):
                    prv_words = _clamp_chunk_words_to_bounds(
                        prv_p.words, prv_p.start_ms, wanted_start
                    )
                    paced[-1] = replace(prv_p, words=prv_words, end_ms=wanted_start)
                    start = wanted_start
        straddled_strict_break = False
        for br in strict_breaks:
            if start < br < end:
                if (br - start) >= max(160, end - br):
                    end = br
                    straddled_strict_break = True
                elif (end - br) >= 160:
                    start = br
                    straddled_strict_break = True
        if end <= start:
            continue
        if straddled_strict_break:
            clamped_words = _clamp_chunk_words_to_bounds(chunk.words, start, end)
        else:
            clamped_words = tuple(
                replace(
                    w,
                    start_ms=max(start, min(w.start_ms, end)),
                    end_ms=max(max(start, min(w.start_ms, end)), min(w.end_ms, end)),
                )
                for w in chunk.words
            )
        paced.append(replace(chunk, words=clamped_words, start_ms=start, end_ms=end))

    # Bounded <= 80 ms display-boundary CPS smoothing for rapid bursts (> 26 CPS) adjacent
    # to slow cues (<= 23 CPS, >= 360 ms), keeping breaks and monotonic bounds intact.
    for idx in range(len(paced)):
        ch = paced[idx]
        vis_len = len(" ".join(ch.text.replace("\u200e", "").replace("\u200f", "").split()))
        dur = ch.end_ms - ch.start_ms
        if vis_len == 0 or dur <= 0 or (vis_len * 1000.0 / dur) <= 26.0:
            continue
        need = max(0, math.ceil(vis_len * 1000.0 / 24.5) - dur)
        if (
            need > 0
            and idx + 1 < len(paced)
            and ch.end_ms == paced[idx + 1].start_ms
            and not _crosses_any(ch, paced[idx + 1])
        ):
            nxt = paced[idx + 1]
            nxt_vis = len(" ".join(nxt.text.replace("\u200e", "").replace("\u200f", "").split()))
            nxt_min = max(360, math.ceil(nxt_vis * 1000.0 / 23.0))
            slack = (nxt.end_ms - nxt.start_ms) - nxt_min
            if slack > 0:
                shift = min(80, need, slack)
                new_b = ch.end_ms + shift
                if (
                    new_b < nxt.end_ms
                    and (nxt.end_ms - new_b) >= max(1, len(nxt.words))
                    and not any(ch.end_ms < br <= new_b for br in all_breaks)
                ):
                    paced[idx] = replace(ch, end_ms=new_b)
                    nxt_words = _clamp_chunk_words_to_bounds(nxt.words, new_b, nxt.end_ms)
                    paced[idx + 1] = replace(nxt, words=nxt_words, start_ms=new_b)
                    ch = paced[idx]
                    dur = ch.end_ms - ch.start_ms
                    need = max(0, math.ceil(vis_len * 1000.0 / 24.5) - dur)
        if (
            need > 0
            and idx > 0
            and ch.start_ms == paced[idx - 1].end_ms
            and not _crosses_any(paced[idx - 1], ch)
        ):
            prv = paced[idx - 1]
            prv_vis = len(" ".join(prv.text.replace("\u200e", "").replace("\u200f", "").split()))
            prv_min = max(360, math.ceil(prv_vis * 1000.0 / 23.0))
            slack = (prv.end_ms - prv.start_ms) - prv_min
            if slack > 0:
                shift = min(80, need, slack)
                new_b = ch.start_ms - shift
                if (
                    new_b > prv.start_ms
                    and (new_b - prv.start_ms) >= max(1, len(prv.words))
                    and not any(new_b <= br < ch.start_ms for br in all_breaks)
                ):
                    prv_words = _clamp_chunk_words_to_bounds(prv.words, prv.start_ms, new_b)
                    paced[idx - 1] = replace(prv, words=prv_words, end_ms=new_b)
                    paced[idx] = replace(ch, start_ms=new_b)

    # Open-silence CPS relief for fast cues (> 26.5 CPS -> target 25.5 CPS): absorb up to
    # <= 140 ms backward + <= 140 ms forward of free open silence (never crossing all_breaks or
    # overlapping neighbors). If a cue STILL exceeds 42.0 CPS (threatening Grill's 45.0 CPS
    # ceiling), allow bounded <= 100 ms borrowing from adjacent cues above 36.0 CPS / 260 ms.
    for idx in range(len(paced)):
        ch = paced[idx]
        vis_len = len(" ".join(ch.text.replace("\u200e", "").replace("\u200f", "").split()))
        dur = ch.end_ms - ch.start_ms
        if vis_len == 0 or dur <= 0 or (vis_len * 1000.0 / dur) <= 26.5:
            continue
        need_open = max(0, math.ceil(vis_len * 1000.0 / 25.5) - dur)
        prev_end = paced[idx - 1].end_ms if idx > 0 else 0
        prev_br = max((br for br in all_breaks if br <= ch.start_ms), default=prev_end)
        open_floor = max(prev_end, prev_br)
        if need_open > 0 and ch.start_ms > open_floor:
            shift = min(140, need_open, ch.start_ms - open_floor)
            if shift > 0:
                ch = replace(ch, start_ms=ch.start_ms - shift)
                paced[idx] = ch
                dur = ch.end_ms - ch.start_ms
                need_open = max(0, math.ceil(vis_len * 1000.0 / 25.5) - dur)
        next_start = paced[idx + 1].start_ms if idx + 1 < len(paced) else duration_ms
        next_br = min((br for br in all_breaks if br >= ch.end_ms), default=next_start)
        open_ceil = min(next_start, next_br)
        if need_open > 0 and open_ceil > ch.end_ms:
            shift = min(140, need_open, open_ceil - ch.end_ms)
            if shift > 0:
                ch = replace(ch, end_ms=ch.end_ms + shift)
                paced[idx] = ch
                dur = ch.end_ms - ch.start_ms
        if (vis_len * 1000.0 / dur) <= 42.0:
            continue
        need_42 = max(0, math.ceil(vis_len * 1000.0 / 42.0) - dur)
        if (
            need_42 > 0
            and idx + 1 < len(paced)
            and ch.end_ms == paced[idx + 1].start_ms
            and not _crosses_any(ch, paced[idx + 1])
        ):
            nxt = paced[idx + 1]
            nxt_vis = len(" ".join(nxt.text.replace("\u200e", "").replace("\u200f", "").split()))
            nxt_min = max(260, math.ceil(nxt_vis * 1000.0 / 36.0))
            slack = (nxt.end_ms - nxt.start_ms) - nxt_min
            if slack > 0:
                shift = min(100, need_42, slack)
                new_b = ch.end_ms + shift
                if (
                    new_b < nxt.end_ms
                    and (nxt.end_ms - new_b) >= max(1, len(nxt.words))
                    and not any(ch.end_ms <= br <= new_b for br in all_breaks)
                ):
                    ch = replace(ch, end_ms=new_b)
                    paced[idx] = ch
                    nxt_words = _clamp_chunk_words_to_bounds(nxt.words, new_b, nxt.end_ms)
                    paced[idx + 1] = replace(nxt, words=nxt_words, start_ms=new_b)
                    dur = ch.end_ms - ch.start_ms
                    need_42 = max(0, math.ceil(vis_len * 1000.0 / 42.0) - dur)
        if (
            need_42 > 0
            and idx > 0
            and ch.start_ms == paced[idx - 1].end_ms
            and not _crosses_any(paced[idx - 1], ch)
        ):
            prv = paced[idx - 1]
            prv_vis = len(" ".join(prv.text.replace("\u200e", "").replace("\u200f", "").split()))
            prv_min = max(260, math.ceil(prv_vis * 1000.0 / 36.0))
            slack = (prv.end_ms - prv.start_ms) - prv_min
            if slack > 0:
                shift = min(100, need_42, slack)
                new_b = ch.start_ms - shift
                if (
                    new_b > prv.start_ms
                    and (new_b - prv.start_ms) >= max(1, len(prv.words))
                    and not any(new_b <= br <= ch.start_ms for br in all_breaks)
                ):
                    prv_words = _clamp_chunk_words_to_bounds(prv.words, prv.start_ms, new_b)
                    paced[idx - 1] = replace(prv, words=prv_words, end_ms=new_b)
                    paced[idx] = replace(ch, start_ms=new_b)
    return tuple(paced)


def _clamp_chunk_words_to_bounds(
    chunk_words: Sequence[ViralCaptionWord],
    lo_ms: int,
    hi_ms: int,
) -> tuple[ViralCaptionWord, ...]:
    """Clamp chunk word spans into ``[lo_ms, hi_ms]`` while preserving ``start_ms < end_ms``."""
    n = len(chunk_words)
    if n == 0 or hi_ms <= lo_ms:
        return tuple(chunk_words)
    clamped: list[ViralCaptionWord] = []
    prev_s = lo_ms
    for i, w in enumerate(chunk_words):
        rem = n - i
        min_s = max(prev_s, lo_ms + i) if (hi_ms - lo_ms) >= n else lo_ms
        max_s = max(min_s, hi_ms - rem) if (hi_ms - lo_ms) >= n else max(lo_ms, hi_ms - 1)
        s_ms = max(min_s, min(w.start_ms, max_s))
        max_e = max(s_ms + 1, hi_ms - (rem - 1)) if (hi_ms - lo_ms) >= n else hi_ms
        e_ms = max(s_ms + 1, min(w.end_ms, max_e))
        clamped.append(replace(w, start_ms=s_ms, end_ms=e_ms))
        prev_s = s_ms
    return tuple(clamped)


def chunks_to_srt_sentences(
    chunks: Sequence[ViralCaptionChunk],
    words: Sequence[Word],
) -> tuple[Sentence, ...]:
    """Convert paced ``ViralCaptionChunk`` items to SRT ``Sentence`` cues preserving lead-in."""
    from hawedit.sentences import Sentence

    out: list[Sentence] = []
    prev_end = 0
    for chunk in chunks:
        if not chunk.words:
            continue
        c_start = max(chunk.start_ms, prev_end)
        c_end = max(c_start + 1, chunk.end_ms)
        last_i = len(chunk.words) - 1
        sent_words: list[Word] = []
        for i, w in enumerate(chunk.words):
            raw_s = c_start if i == 0 else w.start_ms
            w_start = max(c_start, min(raw_s, c_end - 1))
            raw_e = c_end if i == last_i else w.end_ms
            w_end = max(w_start + 1, min(raw_e, c_end) if i < last_i else raw_e)
            sent_words.append(
                Word(
                    w.text,
                    w_start,
                    w_end,
                    words[w.index].conf if 0 <= w.index < len(words) else 1.0,
                )
            )
        out.append(Sentence(words=tuple(sent_words), complete=True))
        prev_end = sent_words[-1].end_ms
    return tuple(out)


def spring_bounce_scale(elapsed_ms: float, *, duration_ms: float = SPRING_BOUNCE_MS) -> float:
    """Damped spring-bounce pop ``0.82 -> 1.07 -> 1.00`` over ``duration_ms``."""
    if elapsed_ms <= 0.0:
        return 0.82
    if elapsed_ms >= duration_ms:
        return 1.00
    peak = duration_ms * 0.5
    if elapsed_ms < peak:
        u = elapsed_ms / peak
        return 0.82 + 0.25 * (1.0 - (1.0 - u) ** 3)
    u = (elapsed_ms - peak) / (duration_ms - peak)
    return 1.07 - 0.07 * (3.0 * u * u - 2.0 * u * u * u)


def _effective_pill_glide_ms(
    word_dur_ms: float | None, *, glide_ms: float = PILL_GLIDE_MS
) -> float:
    """Cap pill glide duration for fast words; snap immediately when ``word_dur_ms < 80 ms``."""
    if word_dur_ms is None:
        return float(glide_ms)
    if word_dur_ms < 80.0:
        return 0.0
    return min(float(glide_ms), float(word_dur_ms) * 0.45)


def pill_glide_progress(
    elapsed_ms: float,
    *,
    glide_ms: float = PILL_GLIDE_MS,
    word_dur_ms: float | None = None,
) -> float:
    """Cubic ease-out progress ``0.0 -> 1.0`` for active-word pill RTL glide."""
    eff_glide_ms = _effective_pill_glide_ms(word_dur_ms, glide_ms=glide_ms)
    if eff_glide_ms <= 0.0:
        return 1.0
    if elapsed_ms <= 0.0:
        return 0.0
    if elapsed_ms >= eff_glide_ms:
        return 1.0
    u = elapsed_ms / eff_glide_ms
    return 1.0 - (1.0 - u) ** 3


def _hex_to_rgb(c: str) -> tuple[int, int, int]:
    if not _HEX_COLOR_RE.match(c):
        raise ValueError(f"expected #RRGGBB hex color, got {c!r}")
    return (int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16))


def _hex_to_ass_bgr(c: str) -> str:
    r, g, b = _hex_to_rgb(c)
    return f"&H00{b:02X}{g:02X}{r:02X}"


def _has_rtl(text: str) -> bool:
    return any(unicodedata.bidirectional(ch) in _RTL_BIDI for ch in text)


def _split_directional_runs(text: str, *, base_rtl: bool) -> list[tuple[str, bool]]:
    """Split text into ``(run, is_rtl)`` segments using stdlib ``unicodedata`` (UAX #9 N1/N2).

    Neutral/weak characters (spaces, hyphens, punctuation) between opposing directional
    runs resolve to ``base_rtl`` so tokens like ``AIـەکە``, ``AI-یەکە``, and
    ``AI و مرۆڤ`` keep Latin characters strictly LTR while preserving RTL word/suffix order.
    """
    if not text:
        return []
    n = len(text)
    classes = [unicodedata.bidirectional(ch) for ch in text]
    strong_dirs: list[bool | None] = [
        True if bc in _RTL_BIDI else (False if bc in _LTR_BIDI else None) for bc in classes
    ]
    if all(d is None for d in strong_dirs):
        return [(text, base_rtl)]

    # Attach European terminators (e.g. '%', '٪', '$') to adjacent EN or AN digits.
    for idx, bc in enumerate(classes):
        if bc == "ET" and (
            (idx > 0 and classes[idx - 1] in _NUM_BIDI)
            or (idx + 1 < n and classes[idx + 1] in _NUM_BIDI)
        ):
            strong_dirs[idx] = False
    for idx in range(1, n):
        if (
            classes[idx] == "ET"
            and strong_dirs[idx] is None
            and classes[idx - 1] == "ET"
            and strong_dirs[idx - 1] is False
        ):
            strong_dirs[idx] = False
    for idx in range(n - 2, -1, -1):
        if (
            classes[idx] == "ET"
            and strong_dirs[idx] is None
            and classes[idx + 1] == "ET"
            and strong_dirs[idx + 1] is False
        ):
            strong_dirs[idx] = False
    # Bind prefix signs ('+', '-') before EN/AN (or currency-prefixed digits) and prefix '@'/'#'
    # before Latin/EN/AN runs to LTR so '-50', '+25%', '@handle', '#AI' never visually reverse.
    for idx, ch in enumerate(text):
        if strong_dirs[idx] is not None:
            continue
        at_token_lead = idx == 0 or strong_dirs[idx - 1] is None
        if classes[idx] == "ES" and at_token_lead and idx + 1 < n:
            if classes[idx + 1] in _NUM_BIDI or (
                classes[idx + 1] == "ET" and strong_dirs[idx + 1] is False
            ):
                strong_dirs[idx] = False
        elif ch in ("@", "#") and at_token_lead and idx + 1 < n and classes[idx + 1] in _LTR_BIDI:
            strong_dirs[idx] = False

    # Resolve remaining weak/neutral chars via nearest surrounding strong runs (UAX #9 N1/N2).
    resolved: list[bool] = []
    for idx, d in enumerate(strong_dirs):
        if d is not None:
            resolved.append(d)
            continue
        prev_d = base_rtl
        for j in range(idx - 1, -1, -1):
            cand = strong_dirs[j]
            if cand is not None:
                prev_d = cand
                break
        next_d = base_rtl
        for j in range(idx + 1, n):
            cand = strong_dirs[j]
            if cand is not None:
                next_d = cand
                break
        resolved.append(prev_d if prev_d == next_d else base_rtl)

    runs: list[tuple[str, bool]] = []
    start = 0
    for idx in range(1, n):
        if resolved[idx] != resolved[start]:
            runs.append((text[start:idx], resolved[start]))
            start = idx
    runs.append((text[start:], resolved[start]))
    return runs


def _load_skia_harfbuzz() -> tuple[Any, Any]:
    """Load BSD-3-Clause ``skia-python`` and Apache-2.0 ``uharfbuzz`` fail-stop."""
    try:
        skia_mod = importlib.import_module("skia")
    except ImportError as exc:
        raise TikTokSubtitleError("skia-python is required for V8 RGBA subtitles") from exc
    try:
        hb_mod = importlib.import_module("uharfbuzz")
    except ImportError as exc:
        raise TikTokSubtitleError("uharfbuzz is required for V8 Kurdish RTL shaping") from exc
    return skia_mod, hb_mod


@dataclass(frozen=True, slots=True)
class _ShapedWord:
    blob: Any
    advance_px: float
    ink_left: float
    ink_top: float
    ink_right: float
    ink_bottom: float


@dataclass(frozen=True, slots=True)
class _LaidOutWord:
    word: ViralCaptionWord
    shaped: _ShapedWord
    x_origin: float
    pill_left: float
    pill_right: float


@dataclass(frozen=True, slots=True)
class _LaidOutChunk:
    chunk: ViralCaptionChunk
    words: tuple[_LaidOutWord, ...]
    baseline_y: float
    pill_top: float
    pill_bottom: float
    center_x: float
    center_y: float
    font_size_px: float


@dataclass(frozen=True, slots=True)
class _HookTitleLayout:
    lines: tuple[tuple[_ShapedWord, float, float], ...]
    box_left: float
    box_top: float
    box_right: float
    box_bottom: float
    center_x: float
    center_y: float
    accent_bar_rect: tuple[float, float, float, float] | None = None
    accent_line_index: int | None = None
    is_rtl: bool = True


@dataclass(frozen=True, slots=True)
class _ParsedInterruptCard:
    kind: str  # "checklist" | "vs" | "timeline" | "stat" | "plain"
    hero: str | None
    body_lines: tuple[str, ...]


class _UnsetType:
    """Typed sentinel distinguishing omitted optional arguments from explicit ``None``."""


_UNSET: Final[_UnsetType] = _UnsetType()


def resolve_speaker_bio_window_ms(
    duration_ms: int,
    *,
    blocked_windows_ms: Sequence[tuple[int, int]] = (),
    preferred_start_ms: int = SPEAKER_BIO_START_MS,
    target_dur_ms: int = 3600,
    min_dur_ms: int = 2000,
    end_card_start_ms: int | None = None,
) -> tuple[int, int] | None:
    """Choose the earliest talking-head-only window for a speaker lower-third badge.

    Subtracts ``blocked_windows_ms`` (e.g. B-roll and split-screen windows) from
    ``[preferred_start_ms, end_limit]`` where ``end_limit`` respects ``end_card_start_ms``.
    Prefers the earliest gap of length ``>= target_dur_ms``; otherwise selects the longest
    (tie-breaking earliest) gap ``>= min_dur_ms``; returns ``None`` if no clean gap fits.
    """
    if isinstance(duration_ms, bool) or not isinstance(duration_ms, int) or duration_ms <= 0:
        raise ValueError(f"duration_ms must be an int > 0, got {duration_ms!r}")
    if (
        isinstance(preferred_start_ms, bool)
        or not isinstance(preferred_start_ms, int)
        or preferred_start_ms < 0
    ):
        raise ValueError(f"preferred_start_ms must be an int >= 0, got {preferred_start_ms!r}")
    if isinstance(target_dur_ms, bool) or not isinstance(target_dur_ms, int) or target_dur_ms <= 0:
        raise ValueError(f"target_dur_ms must be an int > 0, got {target_dur_ms!r}")
    if isinstance(min_dur_ms, bool) or not isinstance(min_dur_ms, int) or min_dur_ms <= 0:
        raise ValueError(f"min_dur_ms must be an int > 0, got {min_dur_ms!r}")
    if min_dur_ms > target_dur_ms:
        raise ValueError(f"min_dur_ms ({min_dur_ms}) must be <= target_dur_ms ({target_dur_ms})")

    end_limit = (
        duration_ms
        if end_card_start_ms is None
        else min(duration_ms, max(0, int(end_card_start_ms)))
    )
    earliest = preferred_start_ms
    if end_limit - earliest < min_dur_ms:
        return None

    clamped_blocked: list[tuple[int, int]] = []
    for raw_s, raw_e in blocked_windows_ms:
        s_ms = int(raw_s)
        e_ms = int(raw_e)
        if e_ms <= s_ms:
            continue
        cs = max(earliest, s_ms)
        ce = min(end_limit, e_ms)
        if ce > cs:
            clamped_blocked.append((cs, ce))
    clamped_blocked.sort()
    merged_blocked: list[list[int]] = []
    for bs, be in clamped_blocked:
        if merged_blocked and bs <= merged_blocked[-1][1]:
            merged_blocked[-1][1] = max(merged_blocked[-1][1], be)
        else:
            merged_blocked.append([bs, be])

    free_gaps: list[tuple[int, int]] = []
    cursor = earliest
    for bs, be in merged_blocked:
        if bs > cursor:
            free_gaps.append((cursor, bs))
        cursor = max(cursor, be)
    if end_limit > cursor:
        free_gaps.append((cursor, end_limit))

    for f0, f1 in free_gaps:
        if (f1 - f0) >= target_dur_ms:
            return (f0, f0 + target_dur_ms)

    qualifying = [(f0, f1) for f0, f1 in free_gaps if (f1 - f0) >= min_dur_ms]
    if not qualifying:
        return None
    best_f0, best_f1 = max(qualifying, key=lambda span: (span[1] - span[0], -span[0]))
    return (best_f0, min(best_f1, best_f0 + target_dur_ms))


def _resolve_bio_window_arg(
    speaker_bio_window_ms: tuple[int, int] | None | _UnsetType,
    *,
    default_start_ms: int = SPEAKER_BIO_START_MS,
    default_end_ms: int = SPEAKER_BIO_END_MS,
    duration_ms: int | None = None,
) -> tuple[int, int] | None:
    """Resolve explicit/omitted ``speaker_bio_window_ms``; ``None`` suppresses the badge."""
    if speaker_bio_window_ms is None:
        return None
    if isinstance(speaker_bio_window_ms, _UnsetType):
        s_ms = default_start_ms
        e_ms = min(default_end_ms, duration_ms) if duration_ms is not None else default_end_ms
        return (s_ms, e_ms) if e_ms > s_ms else None
    if not isinstance(speaker_bio_window_ms, tuple) or len(speaker_bio_window_ms) != 2:
        raise ValueError("speaker_bio_window_ms must be a (start_ms, end_ms) 2-tuple or None")
    raw_s, raw_e = speaker_bio_window_ms
    if (
        isinstance(raw_s, bool)
        or isinstance(raw_e, bool)
        or not isinstance(raw_s, int)
        or not isinstance(raw_e, int)
        or raw_s < 0
        or raw_e <= raw_s
    ):
        raise ValueError(
            "speaker_bio_window_ms must have ints 0 <= start_ms < end_ms, "
            f"got {speaker_bio_window_ms!r}"
        )
    e_ms = min(raw_e, duration_ms) if duration_ms is not None else raw_e
    return (raw_s, e_ms) if e_ms > raw_s else None


def _parse_visual_interrupt_card(
    text_ckb: str, *, max_single_line_chars: int | None = None
) -> _ParsedInterruptCard:
    """Parse ``LIST:``, ``VS:``, ``TIMELINE:``, ``HERO | LABEL``, or plain interrupt text."""
    from hawedit.v8._card_wire import parse_card_wire

    stat_wrap = max_single_line_chars if max_single_line_chars is not None else 24
    plain_wrap = max_single_line_chars if max_single_line_chars is not None else 26
    card = parse_card_wire(text_ckb)
    if card.kind == "checklist":
        return _ParsedInterruptCard(
            kind="checklist",
            hero=card.title,
            body_lines=tuple(f"• {it}" for it in card.items),
        )
    if card.kind == "vs":
        return _ParsedInterruptCard(kind="vs", hero=card.title, body_lines=card.items)
    if card.kind == "timeline":
        return _ParsedInterruptCard(kind="timeline", hero=card.title, body_lines=card.items[:4])
    if card.kind == "stat":
        if len(card.items) > 1 or ";;" in text_ckb:
            return _ParsedInterruptCard(
                kind="stat",
                hero=card.title,
                body_lines=tuple(f"• {p}" for p in card.items),
            )
        return _ParsedInterruptCard(
            kind="stat",
            hero=card.title,
            body_lines=tuple(
                _balance_hook_lines(card.items[0].split(), max_single_line_chars=stat_wrap)
            ),
        )
    if card.items:
        return _ParsedInterruptCard(kind="plain", hero=None, body_lines=card.items)
    return _ParsedInterruptCard(
        kind="plain",
        hero=None,
        body_lines=(
            tuple(_balance_hook_lines(card.title.split(), max_single_line_chars=plain_wrap))
            if card.title
            else ()
        ),
    )


def _platform_bottom_chrome_norm(platform_profile: PlatformProfile) -> float:
    exclusions = PLATFORM_UI_EXCLUSIONS.get(platform_profile)
    if exclusions is None:
        raise ValueError(f"Unsupported platform_profile: {platform_profile!r}")
    return min(
        (float(e.box[1]) for e in exclusions if float(e.box[3]) >= 0.99 and float(e.box[1]) > 0.5),
        default=0.80,
    )


def _platform_card_ui_limits_px(
    platform_profile: PlatformProfile, width: int, height: int
) -> tuple[float, float]:
    exclusions = PLATFORM_UI_EXCLUSIONS.get(platform_profile)
    if exclusions is None:
        raise ValueError(f"Unsupported platform_profile: {platform_profile!r}")
    top_norm = max(
        (
            float(e.box[3])
            for e in exclusions
            if float(e.box[0]) <= 0.1 and float(e.box[2]) >= 0.9 and float(e.box[1]) <= 0.05
        ),
        default=0.0,
    )
    right_norm = min(
        (float(e.box[0]) for e in exclusions if float(e.box[0]) >= 0.5 and float(e.box[2]) >= 0.95),
        default=1.0,
    )
    return top_norm * float(height), right_norm * float(width)


def _platform_default_y_center_px(platform_profile: PlatformProfile, height: int) -> int:
    """Compute platform-safe vertical caption center directly from PLATFORM_UI_EXCLUSIONS."""
    bot_norm = _platform_bottom_chrome_norm(platform_profile)
    # 0.08125 * 1920 = 156 px clearance above bottom UI chrome -> 1380 px on Reels (0.80).
    raw = int(round((bot_norm - 0.08125) * float(height)))
    return max(1, min(height - 1, raw))


def _platform_default_ass_margin_v(platform_profile: PlatformProfile, play_res_y: int) -> int:
    """Compute platform-safe ASS MarginV anchored to 480 px on 1920p Reels."""
    y_reels = _platform_default_y_center_px("reels", play_res_y)
    y_plat = _platform_default_y_center_px(platform_profile, play_res_y)
    base_margin = int(round(480.0 * (float(play_res_y) / 1920.0)))
    return max(40, min(play_res_y - 40, base_margin + (y_reels - y_plat)))


def _matching_split_sub_spans(
    start_ms: int,
    end_ms: int,
    split_screen_windows_ms: Sequence[tuple[int, int]],
) -> list[tuple[int, int]]:
    """Return clamped split sub-intervals if chunk midpoint or majority overlaps split-screen."""
    if not split_screen_windows_ms or end_ms <= start_ms:
        return []
    mid = (start_ms + end_ms) // 2
    dur = max(1, end_ms - start_ms)
    sub_spans: list[tuple[int, int]] = []
    for s_ms, e_ms in split_screen_windows_ms:
        if e_ms <= s_ms:
            continue
        ov = min(end_ms, e_ms) - max(start_ms, s_ms)
        if s_ms <= mid < e_ms or (ov > 0 and ov * 2 >= dur):
            cs = max(start_ms, s_ms)
            ce = min(end_ms, e_ms)
            if ce > cs:
                sub_spans.append((cs, ce))
    return sub_spans


def _resolve_chunk_y_center(
    chunk: ViralCaptionChunk,
    *,
    y_center_px: int,
    height: int,
    duration_ms: int | None,
    has_end_card: bool,
    split_screen_windows_ms: Sequence[tuple[int, int]],
    protected_boxes_ms: Sequence[tuple[int, int, int, int]] = (),
    face_boxes_ms: Sequence[tuple[int, int, int, int]] = (),
    platform_profile: PlatformProfile = "reels",
) -> int:
    if protected_boxes_ms:
        from hawedit.visual_saliency import resolve_chunk_safe_y_centers

        return resolve_chunk_safe_y_centers(
            (chunk,),
            y_center_px=y_center_px,
            height=height,
            duration_ms=duration_ms,
            has_end_card=has_end_card,
            split_screen_windows_ms=split_screen_windows_ms,
            protected_boxes_ms=protected_boxes_ms,
            avoid_boxes_ms=face_boxes_ms,
            platform_profile=platform_profile,
        )[0]
    if split_screen_windows_ms:
        mid = (chunk.start_ms + chunk.end_ms) // 2
        in_end_card = (
            has_end_card
            and duration_ms is not None
            and mid >= max(0, duration_ms - END_CARD_DURATION_MS)
        )
        split_sub_spans = (
            _matching_split_sub_spans(chunk.start_ms, chunk.end_ms, split_screen_windows_ms)
            if not in_end_card
            else []
        )
        if split_sub_spans:
            top_px_f, _ = _platform_card_ui_limits_px(platform_profile, width=1080, height=height)
            bot_px = int(round(_platform_bottom_chrome_norm(platform_profile) * float(height)))
            active_faces = [
                (int(ft), int(fb))
                for fs, fe, ft, fb in face_boxes_ms
                if fb > ft and any(fe > sub_s and fs < sub_e for sub_s, sub_e in split_sub_spans)
            ]
            return resolve_split_screen_caption_y(
                height=height,
                obstacles=active_faces,
                platform_top_px=int(round(top_px_f)),
                platform_bot_px=bot_px,
            )
    return y_center_px


@dataclass(frozen=True, slots=True)
class _VisualInterruptLayout:
    start_ms: int
    end_ms: int
    position: str
    border_rgb: tuple[int, int, int]
    lines: tuple[tuple[_ShapedWord, float, float], ...]
    box_left: float
    box_top: float
    box_right: float
    box_bottom: float
    center_x: float
    center_y: float
    dirty_band: tuple[int, int]
    stat_hero: tuple[_ShapedWord, float, float] | None = None
    divider_rect: tuple[float, float, float, float] | None = None
    secondary_divider_rect: tuple[float, float, float, float] | None = None
    card_kind: str = "plain"
    stat_hero_frames: tuple[tuple[_ShapedWord, float, float], ...] = ()
    stat_bar_rect: tuple[float, float, float, float] | None = None
    stat_bar_pct: float = 0.0
    vs_boxes: tuple[tuple[float, float, float, float], ...] = ()
    vs_pill_rect: tuple[float, float, float, float] | None = None
    vs_pill_label: tuple[_ShapedWord, float, float] | None = None
    timeline_track_rect: tuple[float, float, float, float] | None = None
    timeline_nodes: tuple[tuple[float, float, _ShapedWord, float, float], ...] = ()


@dataclass(frozen=True, slots=True)
class _SpeakerBioLayout:
    start_ms: int
    end_ms: int
    is_rtl: bool
    name_line: tuple[_ShapedWord, float, float]
    role_line: tuple[_ShapedWord, float, float] | None
    box_left: float
    box_top: float
    box_right: float
    box_bottom: float
    accent_bar_rect: tuple[float, float, float, float]
    center_x: float
    center_y: float
    dirty_band: tuple[int, int]


@dataclass(frozen=True, slots=True)
class _EndCardLayout:
    start_ms: int
    end_ms: int
    title_lines: tuple[tuple[_ShapedWord, float, float], ...]
    subtitle_lines: tuple[tuple[_ShapedWord, float, float], ...]
    handle_line: tuple[_ShapedWord, float, float] | None
    handle_pill_rect: tuple[float, float, float, float] | None
    accent_bar_rect: tuple[float, float, float, float]
    box_left: float
    box_top: float
    box_right: float
    box_bottom: float
    center_x: float
    center_y: float
    dirty_band: tuple[int, int]


class _SkiaHarfBuzzShaper:
    """HarfBuzz RTL Kurdish shaper paired with a matching Skia variable-weight typeface."""

    def __init__(self, font_path: Path, *, weight: float = 800.0) -> None:
        if not font_path.is_file():
            raise TikTokSubtitleError(f"subtitle font file does not exist: {font_path}")
        assert_font_covers_kurdish(font_path)
        skia, hb = _load_skia_harfbuzz()
        self.skia: Any = skia
        self._hb: Any = hb
        hb_face = hb.Face(hb.Blob(font_path.read_bytes()))
        self._upem = float(hb_face.upem)
        if self._upem <= 0.0:
            raise TikTokSubtitleError(f"font {font_path} reports invalid upem={self._upem}")
        hb_font = hb.Font(hb_face)
        tf = skia.Typeface.MakeFromFile(str(font_path))
        if tf is None:
            raise TikTokSubtitleError(f"Skia could not load typeface from {font_path}")
        params = tf.getVariationDesignParameters()
        wght = next((p for p in params if p.tag == 0x77676874), None) if params else None
        if wght is not None:
            w_val = max(float(wght.min), min(float(wght.max), weight))
            hb_font.set_variations({"wght": w_val})
            coord = skia.FontArguments.VariationPosition.Coordinate(wght.tag, w_val)
            pos = skia.FontArguments.VariationPosition(
                skia.FontArguments.VariationPosition.Coordinates([coord])
            )
            cloned = tf.makeClone(skia.FontArguments().setVariationDesignPosition(pos))
            if cloned is not None:
                tf = cloned
        self._hb_font: Any = hb_font
        self._typeface: Any = tf
        self._sk_fonts: dict[int, Any] = {}
        self._covered_codepoints: frozenset[int] = frozenset(hb_face.unicodes)
        self._decorative_map: dict[str, str] = self._build_decorative_fallback_map()

    def _char_shapes_cleanly(self, ch: str) -> bool:
        if ord(ch) not in self._covered_codepoints:
            return False
        buf = self._hb.Buffer()
        buf.add_str(ch)
        is_ltr = unicodedata.bidirectional(ch) in _LTR_BIDI
        buf.direction, buf.script, buf.language = (
            ("ltr", "Latn", "en") if is_ltr else ("rtl", "Arab", "ckb")
        )
        self._hb.shape(self._hb_font, buf)
        return all(int(info.codepoint) != 0 for info in buf.glyph_infos)

    def _build_decorative_fallback_map(self) -> dict[str, str]:
        mapping: dict[str, str] = {}
        for ch, candidates in _DECORATIVE_GLYPH_FALLBACKS.items():
            if self._char_shapes_cleanly(ch):
                continue
            for cand in candidates:
                if cand == "" or all(self._char_shapes_cleanly(c) for c in cand):
                    mapping[ch] = cand
                    break
        return mapping

    def sanitize_decorative_text(self, text: str) -> str:
        """Map/strip decorative punctuation uncovered by this font; never drop letters."""
        if not self._decorative_map or not any(ch in text for ch in self._decorative_map):
            return text
        out = text
        for src, dst in self._decorative_map.items():
            if src in out:
                out = out.replace(src, dst)
        return " ".join(out.split())

    def _sk_font(self, size_px: float) -> Any:
        key = round(size_px * 10)
        if key not in self._sk_fonts:
            f = self.skia.Font(self._typeface, size_px)
            f.setSubpixel(True)
            f.setEdging(self.skia.Font.Edging.kAntiAlias)
            self._sk_fonts[key] = f
        return self._sk_fonts[key]

    def shape_token(self, text: str, size_px: float, *, base_rtl: bool = True) -> _ShapedWord:
        skia, hb, scale = self.skia, self._hb, size_px / self._upem
        clean_text = self.sanitize_decorative_text(text)
        if not clean_text:
            if any(ch in self._decorative_map for ch in text) and all(
                ch.isspace() or ch in self._decorative_map for ch in text
            ):
                return _ShapedWord(None, 0.0, 0.0, 0.0, 0.0, 0.0)
            raise TikTokSubtitleError(f"HarfBuzz shaped zero glyphs for {text!r}")
        runs = _split_directional_runs(clean_text, base_rtl=base_rtl)
        glyphs: list[int] = []
        positions: list[Any] = []
        coords: list[tuple[float, float]] = []
        pen_x = 0.0
        for run_text, run_rtl in reversed(runs) if base_rtl else runs:
            buf = hb.Buffer()
            buf.add_str(run_text)
            buf.direction, buf.script, buf.language = (
                ("rtl", "Arab", "ckb") if run_rtl else ("ltr", "Latn", "en")
            )
            hb.shape(self._hb_font, buf)
            for info, pos in zip(buf.glyph_infos, buf.glyph_positions, strict=True):
                gid = int(info.codepoint)
                if gid == 0:
                    raise TikTokSubtitleError(f"HarfBuzz emitted .notdef for {run_text!r}")
                gx = pen_x + pos.x_offset * scale
                gy = -pos.y_offset * scale
                glyphs.append(gid)
                positions.append(skia.Point(gx, gy))
                coords.append((gx, gy))
                pen_x += pos.x_advance * scale
        if not glyphs:
            raise TikTokSubtitleError(f"HarfBuzz shaped zero glyphs for {text!r}")
        sk_font = self._sk_font(size_px)
        builder = skia.TextBlobBuilder()
        builder.allocRunPos(sk_font, glyphs, positions)
        blob = builder.make()
        if blob is None:
            raise TikTokSubtitleError(f"Skia TextBlobBuilder returned None for {text!r}")
        # Compute tight per-glyph ink bounds instead of blob.bounds() (which uses conservative
        # font-table xMax and blows out active-word pills by 500+ px on NotoNaskhArabic).
        ink_l: float | None = None
        ink_t: float | None = None
        ink_r: float | None = None
        ink_b: float | None = None
        for rect, (gx, gy) in zip(sk_font.getBounds(glyphs), coords, strict=True):
            if rect.isEmpty():
                continue
            rl = float(rect.left()) + gx
            rt = float(rect.top()) + gy
            rr = float(rect.right()) + gx
            rb = float(rect.bottom()) + gy
            ink_l = rl if ink_l is None else min(ink_l, rl)
            ink_t = rt if ink_t is None else min(ink_t, rt)
            ink_r = rr if ink_r is None else max(ink_r, rr)
            ink_b = rb if ink_b is None else max(ink_b, rb)
        if ink_l is None or ink_t is None or ink_r is None or ink_b is None:
            b = blob.bounds()
            ink_l, ink_t, ink_r, ink_b = (
                float(b.left()),
                float(b.top()),
                float(b.right()),
                float(b.bottom()),
            )
        return _ShapedWord(blob, pen_x, ink_l, ink_t, ink_r, ink_b)

    def layout_chunk(
        self,
        chunk: ViralCaptionChunk,
        *,
        width: int,
        y_center_px: int,
        platform_profile: PlatformProfile = "reels",
    ) -> _LaidOutChunk:
        rtl = any(_has_rtl(w.text) for w in chunk.words)
        scale_w = min(1.0, float(width) / 1080.0)
        _, plat_right_px = _platform_card_ui_limits_px(platform_profile, width=width, height=1920)
        left_safe = 64.0 * scale_w
        right_safe = min(float(width) - 64.0 * scale_w, plat_right_px - 24.0 * scale_w)
        if right_safe <= left_safe + 48.0:
            left_safe = 24.0 * scale_w
            right_safe = max(left_safe + 48.0, float(width) - 24.0 * scale_w)
        # Fit (total_w + 2 * pad_x) * 1.07 inside the platform-safe horizontal span.
        max_w = max(48.0, (right_safe - left_safe) / 1.07)
        center_x = (left_safe + right_safe) * 0.5
        soft_floor = max(12.0, 46.0 * scale_w)

        def measure(px: float) -> tuple[list[_ShapedWord], float, float]:
            shaped = [self.shape_token(w.text, px, base_rtl=rtl) for w in chunk.words]
            gap = px * (0.48 if rtl else 0.30)
            return shaped, gap, sum(s.advance_px for s in shaped) + gap * (len(shaped) - 1)

        px = float(DEFAULT_FONT_SIZE_PX) * scale_w
        shaped, gap, total_w = measure(px)
        pad_x = px * 0.24
        if total_w + 2.0 * pad_x > max_w and total_w > 0.0:
            px = max(soft_floor, px * ((max_w - 2.0 * pad_x) / total_w))
            shaped, gap, total_w = measure(px)
            pad_x = px * 0.24
        if total_w + 2.0 * pad_x > max_w and total_w > 0.0:
            avail_w = max(16.0, max_w - 2.0 * pad_x)
            px = max(12.0, px * (avail_w / total_w))
            shaped, gap, total_w = measure(px)
            pad_x = px * 0.24

        origins: list[float] = []
        cursor = center_x + total_w * 0.5 if rtl else center_x - total_w * 0.5
        for s in shaped:
            if rtl:
                cursor -= s.advance_px
                origins.append(cursor)
                cursor -= gap
            else:
                origins.append(cursor)
                cursor += s.advance_px + gap

        ascent = min(min(s.ink_top for s in shaped), -px * 0.72)
        descent = max(max(s.ink_bottom for s in shaped), px * 0.28)
        baseline_y = float(y_center_px) - (ascent + descent) * 0.5
        laid_out = tuple(
            _LaidOutWord(
                w,
                s,
                x,
                x + min(0.0, s.ink_left) - pad_x,
                x + max(s.advance_px, s.ink_right) + pad_x,
            )
            for w, s, x in zip(chunk.words, shaped, origins, strict=True)
        )
        return _LaidOutChunk(
            chunk,
            laid_out,
            baseline_y,
            baseline_y + ascent - px * 0.16,
            baseline_y + descent + px * 0.18,
            center_x,
            float(y_center_px),
            px,
        )

    def layout_hook_title(
        self, hook_title_ckb: str, *, width: int, y_top_px: float = 250.0
    ) -> _HookTitleLayout:
        tokens = hook_title_ckb.strip().split()
        if not tokens:
            raise ValueError("hook_title_ckb must not be whitespace-only")
        lines_text = _balance_hook_lines(
            tokens, max_single_line_chars=16 if len(tokens) >= 3 else 24
        )
        scale_w = min(1.0, float(width) / 1080.0)
        max_w = max(64.0, float(width) - 180.0 * scale_w)
        pad_x, pad_y, size = 34.0 * scale_w, 22.0 * scale_w, 54.0 * scale_w
        soft_floor = max(12.0, 34.0 * scale_w)
        accent_h, accent_gap = 5.0 * scale_w, 12.0 * scale_w
        shaped = [self.shape_token(t, size, base_rtl=_has_rtl(t)) for t in lines_text]
        widest = max(s.advance_px for s in shaped)
        if widest + 2.0 * pad_x > max_w and widest > 0.0:
            size = max(soft_floor, size * ((max_w - 2.0 * pad_x) / widest))
            shaped = [self.shape_token(t, size, base_rtl=_has_rtl(t)) for t in lines_text]
            widest = max(s.advance_px for s in shaped)
        if widest + 2.0 * pad_x > max_w and widest > 0.0:
            avail_w = max(16.0, max_w - 2.0 * pad_x)
            size = max(12.0, size * (avail_w / widest))
            shaped = [self.shape_token(t, size, base_rtl=_has_rtl(t)) for t in lines_text]
            widest = max(s.advance_px for s in shaped)
        accent_w = max(84.0, min(widest * 0.44, 150.0))
        accent_top = y_top_px + 14.0
        accent_bar = (
            (width - accent_w) * 0.5,
            accent_top,
            (width + accent_w) * 0.5,
            accent_top + accent_h,
        )
        first_base = accent_top + accent_h + accent_gap - min(s.ink_top for s in shaped)
        placed = tuple(
            (s, (width - s.advance_px) * 0.5, first_base + idx * size * 1.32)
            for idx, s in enumerate(shaped)
        )
        box_bottom = placed[-1][2] + max(s.ink_bottom for s in shaped) + pad_y
        accent_idx: int | None = len(shaped) - 1 if len(shaped) >= 2 else None
        return _HookTitleLayout(
            placed,
            (width - widest) * 0.5 - pad_x,
            y_top_px,
            (width + widest) * 0.5 + pad_x,
            box_bottom,
            width * 0.5,
            (y_top_px + box_bottom) * 0.5,
            accent_bar_rect=accent_bar,
            accent_line_index=accent_idx,
            is_rtl=any(_has_rtl(t) for t in lines_text),
        )

    def layout_visual_interrupt(
        self,
        start_ms: int,
        end_ms: int,
        text_ckb: str,
        position: str,
        *,
        width: int,
        height: int,
        y_center_px: int,
        preset: ClientStylePreset,
        platform_profile: PlatformProfile = "reels",
    ) -> _VisualInterruptLayout:
        tokens = text_ckb.strip().split()
        if not tokens:
            raise ValueError("visual_interrupt text_ckb must not be empty")
        border_hex = (
            preset.interrupt_top_border_hex
            if position in ("top", "upper_left", "upper_right")
            else preset.interrupt_chest_border_hex
        )
        border_rgb = _hex_to_rgb(border_hex)
        platform_top_y_px, platform_right_x_px = _platform_card_ui_limits_px(
            platform_profile, width, height
        )
        # Pad box bounds by outer blur shadow (sigma=11 -> ~33 px) + stroke + 1.04x spring pop-in
        # so zero rendered alpha>0 pixels bleed into platform top header, right rail, or captions.
        shadow_pad_x = 50.0 * (float(width) / 1080.0)
        shadow_pad_top = 34.0 * (float(height) / 1920.0)
        right_edge_max = platform_right_x_px - shadow_pad_x
        is_corner = position in ("upper_left", "upper_right")
        card = _parse_visual_interrupt_card(
            text_ckb, max_single_line_chars=16 if is_corner else None
        )

        def _horizontal_bounds(inner_w: float, pad_x_val: float) -> tuple[float, float, float]:
            box_w = min(max_w, inner_w + 2.0 * pad_x_val)
            if position in ("upper_left", "upper_right"):
                box_w = min(max_w, max(box_w, 0.240 * float(width)))
            if position == "upper_left":
                b_left = 0.045 * float(width)
                b_right = b_left + box_w
                return b_left, b_right, (b_left + b_right) * 0.5
            if position == "upper_right":
                b_right = 0.955 * float(width)
                b_left = max(0.045 * float(width), b_right - box_w)
                return b_left, b_right, (b_left + b_right) * 0.5
            b_left = (width - box_w) * 0.5
            b_right = b_left + box_w
            if position in ("chest", "lower_chest") and b_right > right_edge_max:
                shift = b_right - right_edge_max
                min_left = 0.06 * float(width) if position == "lower_chest" else 36.0
                b_left = max(min_left, b_left - shift)
                b_right = min(right_edge_max, b_left + box_w)
            return b_left, b_right, (b_left + b_right) * 0.5

        def _vertical_top(box_h_val: float, structured: bool) -> float:
            if position in ("upper_left", "upper_right"):
                ul_top = (
                    (platform_top_y_px + shadow_pad_top)
                    if platform_profile != "generic"
                    else max(8.0, 98.0 * (float(height) / 1920.0))
                )
                return max(8.0, min(float(height) - box_h_val - 16.0, ul_top))
            if position == "lower_chest":
                target_y = 0.58 * float(height)
                if y_center_px > 400:
                    max_bot = min(float(y_center_px - 162), 1218.0 * (float(height) / 1920.0))
                    target_y = min(target_y, max_bot - box_h_val * 0.5)
                return max(72.0, min(float(height) - box_h_val - 72.0, target_y - box_h_val * 0.5))
            if position == "top":
                target_y = float(VISUAL_INTERRUPT_TOP_Y_PX + (28 if structured else 0))
                min_top = (
                    (platform_top_y_px + shadow_pad_top) if platform_profile != "generic" else 72.0
                )
                return max(
                    min_top, min(float(height) - box_h_val - 72.0, target_y - box_h_val * 0.5)
                )
            target_y = float(VISUAL_INTERRUPT_CHEST_Y_PX)
            if y_center_px > 400:
                max_bot = min(float(y_center_px - 162), 1218.0 * (float(height) / 1920.0))
                target_y = min(target_y, max_bot - box_h_val * 0.5)
            return max(72.0, min(float(height) - box_h_val - 72.0, target_y - box_h_val * 0.5))

        # Structured card mode: Stat ('HERO | LABEL'), Checklist ('LIST:...'), VS, or Timeline
        if card.hero is not None and card.body_lines:
            is_structured = card.kind in ("checklist", "vs", "timeline")
            is_numeric_hero = (
                card.kind == "stat"
                and re.search(r"[0-9\u0660-\u0669\u06F0-\u06F9]", card.hero) is not None
            )
            if is_corner:
                max_w = max(80.0, 0.370 * float(width))
                pad_x = min(20.0, max_w * 0.12)
                pad_y = 14.0
                hero_sz = 52.0 if is_numeric_hero else 38.0
                label_sz = 34.0
                min_hero, min_lbl = 26.0, 26.0
                div_gap_top, div_h, div_gap_bot = 12.0, 3.0, 12.0
            elif position == "lower_chest":
                max_w = max(
                    120.0,
                    min(0.76 * float(width), right_edge_max - 0.06 * float(width)),
                )
                pad_x = min(28.0, max_w * 0.12)
                pad_y = 14.0
                hero_sz = 40.0 if is_structured else 52.0
                label_sz = 30.0 if is_structured else 32.0
                min_hero, min_lbl = 26.0, 22.0
                div_gap_top, div_h, div_gap_bot = 8.0, 3.0, 10.0
            else:
                base_max_w = float(width - 180)
                if position == "chest":
                    max_w = max(160.0, min(base_max_w, right_edge_max - 36.0))
                else:
                    max_w = max(160.0, base_max_w)
                pad_x, pad_y = 42.0, 22.0
                hero_sz = 50.0 if is_structured else 82.0
                label_sz = 38.0 if is_structured else 40.0
                min_hero = 32.0 if is_structured else 48.0
                min_lbl = 26.0
                div_gap_top, div_h, div_gap_bot = 14.0, 4.0, 16.0

            inner_max_w = max(36.0, max_w - 2.0 * pad_x)
            hero_s = self.shape_token(card.hero, hero_sz, base_rtl=_has_rtl(card.hero))
            if hero_s.advance_px > inner_max_w and hero_s.advance_px > 0.0:
                hero_sz = max(min_hero, hero_sz * (inner_max_w / hero_s.advance_px))
                hero_s = self.shape_token(card.hero, hero_sz, base_rtl=_has_rtl(card.hero))
                if hero_s.advance_px > inner_max_w and hero_s.advance_px > 0.0:
                    hero_sz = max(10.0, hero_sz * (inner_max_w / hero_s.advance_px))
                    hero_s = self.shape_token(card.hero, hero_sz, base_rtl=_has_rtl(card.hero))

            # Animated horizontal Timeline Bar ('TIMELINE:TITLE | s1 ;; s2 ;; s3')
            if card.kind == "timeline" and len(card.body_lines) >= 2 and inner_max_w >= 260.0:
                n_nodes = len(card.body_lines)
                tl_lbl_sz = min(label_sz, 30.0)
                col_w = inner_max_w / float(n_nodes)
                max_node_w = max(44.0, col_w - 16.0)
                tl_shaped = [
                    self.shape_token(t, tl_lbl_sz, base_rtl=_has_rtl(t)) for t in card.body_lines
                ]
                widest_node = max(s.advance_px for s in tl_shaped)
                if widest_node > max_node_w and widest_node > 0.0:
                    tl_lbl_sz = max(14.0, tl_lbl_sz * (max_node_w / widest_node))
                    tl_shaped = [
                        self.shape_token(t, tl_lbl_sz, base_rtl=_has_rtl(t))
                        for t in card.body_lines
                    ]
                    widest_node = max(s.advance_px for s in tl_shaped)
                needed_tl_w = n_nodes * (widest_node + 16.0)
                widest = min(
                    inner_max_w,
                    max(hero_s.advance_px, needed_tl_w, min(inner_max_w, 560.0)),
                )
                hero_h = hero_s.ink_bottom - hero_s.ink_top
                rail_h = 8.0
                node_r = 10.0
                lbl_top = min(s.ink_top for s in tl_shaped)
                lbl_bot = max(s.ink_bottom for s in tl_shaped)
                lbl_h = lbl_bot - lbl_top
                box_h = pad_y + hero_h + 22.0 + node_r * 2.0 + 14.0 + lbl_h + pad_y
                box_left, box_right, box_cx = _horizontal_bounds(widest, pad_x)
                box_top = _vertical_top(box_h, True)
                box_bottom = box_top + box_h
                hero_base = box_top + pad_y - hero_s.ink_top
                track_l = box_left + pad_x + 20.0
                track_r = box_right - pad_x - 20.0
                track_cy = box_top + pad_y + hero_h + 22.0 + node_r
                track_rect = (track_l, track_cy - rail_h * 0.5, track_r, track_cy + rail_h * 0.5)
                lbl_base = track_cy + node_r + 14.0 - lbl_top
                nodes_out: list[tuple[float, float, _ShapedWord, float, float]] = []
                span_w = max(1.0, track_r - track_l)
                for idx, s_tok in enumerate(tl_shaped):
                    frac = idx / float(max(1, n_nodes - 1))
                    nx = track_l + frac * span_w
                    tx = max(
                        box_left + pad_x,
                        min(box_right - pad_x - s_tok.advance_px, nx - s_tok.advance_px * 0.5),
                    )
                    nodes_out.append((nx, track_cy, s_tok, tx, lbl_base))
                dirty = (max(0, math.floor(box_top - 64)), min(height, math.ceil(box_bottom + 64)))
                return _VisualInterruptLayout(
                    start_ms=start_ms,
                    end_ms=end_ms,
                    position=position,
                    border_rgb=border_rgb,
                    lines=(),
                    box_left=box_left,
                    box_top=box_top,
                    box_right=box_right,
                    box_bottom=box_bottom,
                    center_x=box_cx,
                    center_y=(box_top + box_bottom) * 0.5,
                    dirty_band=dirty,
                    stat_hero=(hero_s, box_cx - hero_s.advance_px * 0.5, hero_base),
                    card_kind="timeline",
                    timeline_track_rect=track_rect,
                    timeline_nodes=tuple(nodes_out),
                )

            # True 2-column VS Split Card with center VS pill when card width permits
            if card.kind == "vs" and len(card.body_lines) == 2 and inner_max_w >= 340.0:
                pill_d = 52.0
                col_gap = 14.0
                col_w = (inner_max_w - pill_d - 2.0 * col_gap) * 0.5
                col_pad_x = 14.0
                col_inner_w = max(48.0, col_w - 2.0 * col_pad_x)
                vs_lbl_sz = min(label_sz, 32.0)
                vs_shaped = [
                    self.shape_token(t, vs_lbl_sz, base_rtl=_has_rtl(t)) for t in card.body_lines
                ]
                max_side_w = max(s.advance_px for s in vs_shaped)
                if max_side_w > col_inner_w and max_side_w > 0.0:
                    vs_lbl_sz = max(14.0, vs_lbl_sz * (col_inner_w / max_side_w))
                    vs_shaped = [
                        self.shape_token(t, vs_lbl_sz, base_rtl=_has_rtl(t))
                        for t in card.body_lines
                    ]
                    max_side_w = max(s.advance_px for s in vs_shaped)
                needed_vs_w = 2.0 * (max_side_w + 2.0 * col_pad_x) + pill_d + 2.0 * col_gap
                widest = min(
                    inner_max_w,
                    max(hero_s.advance_px, needed_vs_w, min(inner_max_w, 640.0)),
                )
                eff_col_w = (widest - pill_d - 2.0 * col_gap) * 0.5
                hero_h = hero_s.ink_bottom - hero_s.ink_top
                side_top = min(s.ink_top for s in vs_shaped)
                side_bot = max(s.ink_bottom for s in vs_shaped)
                side_h = max(pill_d + 10.0, (side_bot - side_top) + 26.0)
                box_h = pad_y + hero_h + div_gap_top + div_h + 12.0 + side_h + pad_y
                box_left, box_right, box_cx = _horizontal_bounds(widest, pad_x)
                box_top = _vertical_top(box_h, True)
                box_bottom = box_top + box_h
                hero_base = box_top + pad_y - hero_s.ink_top
                vs_div_y = box_top + pad_y + hero_h + div_gap_top
                vs_div_w = min(widest * 0.55, 220.0)
                vs_div_rect = (
                    box_cx - vs_div_w * 0.5,
                    vs_div_y,
                    box_cx + vs_div_w * 0.5,
                    vs_div_y + div_h,
                )
                row_top = vs_div_y + div_h + 12.0
                row_bot = row_top + side_h
                row_cy = (row_top + row_bot) * 0.5
                vs_sec_div = (box_cx - 1.0, row_top + 4.0, box_cx + 1.0, row_bot - 4.0)
                left_box = (box_left + pad_x, row_top, box_left + pad_x + eff_col_w, row_bot)
                right_box = (box_right - pad_x - eff_col_w, row_top, box_right - pad_x, row_bot)
                pill_rect = (
                    box_cx - pill_d * 0.5,
                    row_cy - pill_d * 0.5,
                    box_cx + pill_d * 0.5,
                    row_cy + pill_d * 0.5,
                )
                vs_txt = self.shape_token("VS", 22.0, base_rtl=False)
                vs_txt_base = row_cy - (vs_txt.ink_top + vs_txt.ink_bottom) * 0.5
                lbl_base = row_cy - (side_top + side_bot) * 0.5
                left_cx = (left_box[0] + left_box[2]) * 0.5
                right_cx = (right_box[0] + right_box[2]) * 0.5
                placed_vs = (
                    (vs_shaped[0], left_cx - vs_shaped[0].advance_px * 0.5, lbl_base),
                    (vs_shaped[1], right_cx - vs_shaped[1].advance_px * 0.5, lbl_base),
                )
                dirty = (max(0, math.floor(box_top - 64)), min(height, math.ceil(box_bottom + 64)))
                return _VisualInterruptLayout(
                    start_ms=start_ms,
                    end_ms=end_ms,
                    position=position,
                    border_rgb=border_rgb,
                    lines=placed_vs,
                    box_left=box_left,
                    box_top=box_top,
                    box_right=box_right,
                    box_bottom=box_bottom,
                    center_x=box_cx,
                    center_y=(box_top + box_bottom) * 0.5,
                    dirty_band=dirty,
                    stat_hero=(hero_s, box_cx - hero_s.advance_px * 0.5, hero_base),
                    divider_rect=vs_div_rect,
                    secondary_divider_rect=vs_sec_div,
                    card_kind="vs",
                    vs_boxes=(left_box, right_box),
                    vs_pill_rect=pill_rect,
                    vs_pill_label=(vs_txt, box_cx - vs_txt.advance_px * 0.5, vs_txt_base),
                )

            shaped_labels = [
                self.shape_token(t, label_sz, base_rtl=_has_rtl(t)) for t in card.body_lines
            ]
            widest_lbl = max(s.advance_px for s in shaped_labels)
            if widest_lbl > inner_max_w and widest_lbl > 0.0:
                label_sz = max(min_lbl, label_sz * (inner_max_w / widest_lbl))
                shaped_labels = [
                    self.shape_token(t, label_sz, base_rtl=_has_rtl(t)) for t in card.body_lines
                ]
                widest_lbl = max(s.advance_px for s in shaped_labels)
                if widest_lbl > inner_max_w and widest_lbl > 0.0:
                    label_sz = max(10.0, label_sz * (inner_max_w / widest_lbl))
                    shaped_labels = [
                        self.shape_token(t, label_sz, base_rtl=_has_rtl(t)) for t in card.body_lines
                    ]
                    widest_lbl = max(s.advance_px for s in shaped_labels)
            min_inner = min(220.0, inner_max_w)
            widest = min(inner_max_w, max(hero_s.advance_px, widest_lbl, min_inner))
            hero_h = hero_s.ink_bottom - hero_s.ink_top
            is_two_side_vs = card.kind == "vs" and len(shaped_labels) == 2
            lbl_step = label_sz * (1.55 if is_two_side_vs else 1.32 if is_structured else 1.28)
            lbl_top = min(s.ink_top for s in shaped_labels)
            lbl_bot = max(s.ink_bottom for s in shaped_labels)
            lbl_h = (len(shaped_labels) - 1) * lbl_step + (lbl_bot - lbl_top)
            # Detect numeric stat hero for stepped counter + optional percentage progress bar.
            num_match = (
                re.search(r"(\d+(?:\.\d+)?)", card.hero)
                if card.kind == "stat" and card.hero
                else None
            )
            stat_bar_pct = 0.0
            if num_match is not None and ("%" in card.hero or "٪" in card.hero):
                try:
                    stat_bar_pct = max(6.0, min(100.0, float(num_match.group(1))))
                except ValueError:
                    stat_bar_pct = 0.0
            bar_extra_h = 10.0 if stat_bar_pct > 0.0 else 0.0
            box_h = pad_y + hero_h + div_gap_top + div_h + bar_extra_h + div_gap_bot + lbl_h + pad_y
            box_left, box_right, box_cx = _horizontal_bounds(widest, pad_x)
            box_top = _vertical_top(box_h, True)
            box_bottom = box_top + box_h
            hero_base = box_top + pad_y - hero_s.ink_top
            div_y = box_top + pad_y + hero_h + div_gap_top
            div_w = min(widest * 0.45, 130.0) if is_corner else min(widest * 0.65, 220.0)
            div_rect = (box_cx - div_w * 0.5, div_y, box_cx + div_w * 0.5, div_y + div_h)
            stat_bar_rect: tuple[float, float, float, float] | None = None
            if stat_bar_pct > 0.0:
                bar_w = min(widest * 0.86, inner_max_w)
                stat_bar_rect = (
                    box_cx - bar_w * 0.5,
                    div_y,
                    box_cx + bar_w * 0.5,
                    div_y + div_h + bar_extra_h,
                )
            stat_hero_frames: list[tuple[_ShapedWord, float, float]] = []
            if num_match is not None:
                raw_num = num_match.group(1)
                target_f = float(raw_num)
                if math.isfinite(target_f) and 3.0 <= abs(target_f) <= 1e15:
                    decimals = len(raw_num.split(".")[1]) if "." in raw_num else 0
                    pre_str = card.hero[: num_match.start(1)]
                    post_str = card.hero[num_match.end(1) :]
                    for step_i in range(6):
                        frac = step_i / 5.0
                        val = target_f * frac
                        val_s = f"{val:.{decimals}f}" if decimals > 0 else str(round(val))
                        step_txt = f"{pre_str}{val_s}{post_str}"
                        step_sh = (
                            hero_s
                            if step_i == 5
                            else self.shape_token(step_txt, hero_sz, base_rtl=_has_rtl(step_txt))
                        )
                        stat_hero_frames.append(
                            (step_sh, box_cx - step_sh.advance_px * 0.5, hero_base)
                        )
            first_lbl_base = div_y + div_h + bar_extra_h + div_gap_bot - lbl_top
            placed_lbl = tuple(
                (s, box_cx - s.advance_px * 0.5, first_lbl_base + idx * lbl_step)
                for idx, s in enumerate(shaped_labels)
            )
            sec_div: tuple[float, float, float, float] | None = None
            if is_two_side_vs:
                mid_y = (
                    (placed_lbl[0][2] + shaped_labels[0].ink_bottom)
                    + (placed_lbl[1][2] + shaped_labels[1].ink_top)
                ) * 0.5
                sec_w = min(widest * 0.45, 160.0)
                sec_div = (box_cx - sec_w * 0.5, mid_y - 1.0, box_cx + sec_w * 0.5, mid_y + 1.0)
            dirty = (max(0, math.floor(box_top - 64)), min(height, math.ceil(box_bottom + 64)))
            return _VisualInterruptLayout(
                start_ms=start_ms,
                end_ms=end_ms,
                position=position,
                border_rgb=border_rgb,
                lines=placed_lbl,
                box_left=box_left,
                box_top=box_top,
                box_right=box_right,
                box_bottom=box_bottom,
                center_x=box_cx,
                center_y=(box_top + box_bottom) * 0.5,
                dirty_band=dirty,
                stat_hero=(hero_s, box_cx - hero_s.advance_px * 0.5, hero_base),
                divider_rect=None if stat_bar_rect is not None else div_rect,
                secondary_divider_rect=sec_div,
                card_kind=card.kind,
                stat_hero_frames=tuple(stat_hero_frames),
                stat_bar_rect=stat_bar_rect,
                stat_bar_pct=stat_bar_pct,
            )

        lines_text = list(card.body_lines)
        if not lines_text:
            raise ValueError("visual_interrupt text_ckb has no renderable content")
        if is_corner:
            max_w = max(80.0, 0.370 * float(width))
            pad_x, pad_y, size, min_sz = min(20.0, max_w * 0.12), 14.0, 34.0, 26.0
        elif position == "lower_chest":
            max_w = max(
                120.0,
                min(0.76 * float(width), right_edge_max - 0.06 * float(width)),
            )
            pad_x, pad_y, size, min_sz = min(28.0, max_w * 0.12), 14.0, 38.0, 24.0
        else:
            base_max_w = float(width - 160)
            max_w = (
                max(160.0, min(base_max_w, right_edge_max - 36.0))
                if position == "chest"
                else max(160.0, base_max_w)
            )
            pad_x, pad_y, size, min_sz = 34.0, 20.0, 48.0, 32.0
        inner_max_w = max(36.0, max_w - 2.0 * pad_x)
        shaped = [self.shape_token(t, size, base_rtl=_has_rtl(t)) for t in lines_text]
        widest = max(s.advance_px for s in shaped)
        if widest > inner_max_w and widest > 0.0:
            size = max(min_sz, size * (inner_max_w / widest))
            shaped = [self.shape_token(t, size, base_rtl=_has_rtl(t)) for t in lines_text]
            widest = max(s.advance_px for s in shaped)
            if widest > inner_max_w and widest > 0.0:
                size = max(10.0, size * (inner_max_w / widest))
                shaped = [self.shape_token(t, size, base_rtl=_has_rtl(t)) for t in lines_text]
                widest = max(s.advance_px for s in shaped)
        widest = min(inner_max_w, widest)
        line_step = size * 1.30
        top_asc = min(s.ink_top for s in shaped)
        bot_desc = max(s.ink_bottom for s in shaped)
        content_h = (len(shaped) - 1) * line_step + (bot_desc - top_asc)
        box_h = content_h + 2.0 * pad_y

        box_left, box_right, box_cx = _horizontal_bounds(widest, pad_x)
        box_top = _vertical_top(box_h, False)
        box_bottom = box_top + box_h
        first_base = box_top + pad_y - top_asc
        placed = tuple(
            (s, box_cx - s.advance_px * 0.5, first_base + idx * line_step)
            for idx, s in enumerate(shaped)
        )
        dirty = (max(0, math.floor(box_top - 64)), min(height, math.ceil(box_bottom + 64)))
        return _VisualInterruptLayout(
            start_ms=start_ms,
            end_ms=end_ms,
            position=position,
            border_rgb=border_rgb,
            lines=placed,
            box_left=box_left,
            box_top=box_top,
            box_right=box_right,
            box_bottom=box_bottom,
            center_x=box_cx,
            center_y=(box_top + box_bottom) * 0.5,
            dirty_band=dirty,
        )

    def layout_speaker_bio(
        self,
        name_ckb: str,
        role_ckb: str | None,
        *,
        width: int,
        height: int,
        y_center_px: int,
        start_ms: int = SPEAKER_BIO_START_MS,
        end_ms: int = SPEAKER_BIO_END_MS,
    ) -> _SpeakerBioLayout:
        is_rtl = _has_rtl(name_ckb) or (role_ckb is not None and _has_rtl(role_ckb))
        name_sz, role_sz = 42.0, 30.0
        pad_x, pad_y, bar_w, bar_gap, edge_pad, line_gap = 30.0, 20.0, 7.0, 20.0, 18.0, 14.0
        max_text_w = float(width - 280) - (pad_x + edge_pad + bar_w + bar_gap)

        name_s = self.shape_token(name_ckb, name_sz, base_rtl=_has_rtl(name_ckb))
        role_s = (
            self.shape_token(role_ckb, role_sz, base_rtl=_has_rtl(role_ckb))
            if role_ckb is not None
            else None
        )
        widest = max(name_s.advance_px, role_s.advance_px if role_s is not None else 0.0)
        if widest > max_text_w and widest > 0.0:
            shrink = max(0.62, max_text_w / widest)
            name_sz *= shrink
            role_sz *= shrink
            name_s = self.shape_token(name_ckb, name_sz, base_rtl=_has_rtl(name_ckb))
            role_s = (
                self.shape_token(role_ckb, role_sz, base_rtl=_has_rtl(role_ckb))
                if role_ckb is not None
                else None
            )
            widest = max(name_s.advance_px, role_s.advance_px if role_s is not None else 0.0)

        text_w = max(120.0, widest)
        box_w = text_w + pad_x + edge_pad + bar_w + bar_gap
        name_h = name_s.ink_bottom - name_s.ink_top
        role_h = (role_s.ink_bottom - role_s.ink_top) if role_s is not None else 0.0
        content_h = name_h + (line_gap + role_h if role_s is not None else 0.0)
        box_h = content_h + 2.0 * pad_y

        # Place cleanly BELOW bottom TikTok subtitle pill (>= 150 px from pill center)
        # so it never collides with subtitle pill, hook card (0..2400 ms), or chest badges.
        preferred_top = float(y_center_px + 150)
        if preferred_top + box_h <= float(height) - 96.0:
            box_top = preferred_top
        else:
            box_top = max(72.0, float(y_center_px - 150) - box_h)
        box_bottom = box_top + box_h

        if is_rtl:
            # Anchor inside TikTok right safe margin (136 px clear of right-edge UI buttons).
            box_right = float(width - 136)
            box_left = max(72.0, box_right - box_w)
            bar_right = box_right - edge_pad
            bar_left = bar_right - bar_w
            text_right = bar_left - bar_gap
            name_x = text_right - name_s.advance_px
            role_x = (text_right - role_s.advance_px) if role_s is not None else 0.0
        else:
            box_left = 96.0
            box_right = min(float(width - 136), box_left + box_w)
            bar_left = box_left + edge_pad
            bar_right = bar_left + bar_w
            text_left = bar_right + bar_gap
            name_x = text_left
            role_x = text_left

        name_base = box_top + pad_y - name_s.ink_top
        role_line = (
            (role_s, role_x, name_base + name_s.ink_bottom + line_gap - role_s.ink_top)
            if role_s is not None
            else None
        )
        accent_bar = (bar_left, box_top + 16.0, bar_right, box_bottom - 16.0)
        dirty = (max(0, math.floor(box_top - 48)), min(height, math.ceil(box_bottom + 48)))
        return _SpeakerBioLayout(
            start_ms=start_ms,
            end_ms=end_ms,
            is_rtl=is_rtl,
            name_line=(name_s, name_x, name_base),
            role_line=role_line,
            box_left=box_left,
            box_top=box_top,
            box_right=box_right,
            box_bottom=box_bottom,
            accent_bar_rect=accent_bar,
            center_x=(box_left + box_right) * 0.5,
            center_y=(box_top + box_bottom) * 0.5,
            dirty_band=dirty,
        )

    def layout_end_card(
        self,
        title_ckb: str,
        subtitle_ckb: str | None,
        handle: str | None,
        *,
        start_ms: int,
        end_ms: int,
        width: int,
        height: int,
        y_center_px: int,
    ) -> _EndCardLayout:
        max_inner_w = float(width - 220)
        pad_x, pad_y = 52.0, 44.0
        accent_w, accent_h, accent_gap = 88.0, 7.0, 28.0

        title_texts = _balance_hook_lines(title_ckb.split(), max_single_line_chars=22)
        title_sz = 56.0
        title_shaped = [self.shape_token(t, title_sz, base_rtl=_has_rtl(t)) for t in title_texts]
        title_widest = max(s.advance_px for s in title_shaped)
        if title_widest > max_inner_w and title_widest > 0.0:
            title_sz = max(34.0, title_sz * (max_inner_w / title_widest))
            title_shaped = [
                self.shape_token(t, title_sz, base_rtl=_has_rtl(t)) for t in title_texts
            ]
            title_widest = max(s.advance_px for s in title_shaped)
        title_step = title_sz * 1.32
        t_asc = min(s.ink_top for s in title_shaped)
        t_desc = max(s.ink_bottom for s in title_shaped)
        title_h = (len(title_shaped) - 1) * title_step + (t_desc - t_asc)

        sub_shaped: list[_ShapedWord] = []
        sub_sz, sub_step, sub_asc, sub_h, sub_widest = 36.0, 0.0, 0.0, 0.0, 0.0
        if subtitle_ckb is not None:
            sub_texts = _balance_hook_lines(subtitle_ckb.split(), max_single_line_chars=30)
            sub_shaped = [self.shape_token(t, sub_sz, base_rtl=_has_rtl(t)) for t in sub_texts]
            sub_widest = max(s.advance_px for s in sub_shaped)
            if sub_widest > max_inner_w and sub_widest > 0.0:
                sub_sz = max(24.0, sub_sz * (max_inner_w / sub_widest))
                sub_shaped = [self.shape_token(t, sub_sz, base_rtl=_has_rtl(t)) for t in sub_texts]
                sub_widest = max(s.advance_px for s in sub_shaped)
            sub_step = sub_sz * 1.30
            sub_asc = min(s.ink_top for s in sub_shaped)
            sub_desc = max(s.ink_bottom for s in sub_shaped)
            sub_h = (len(sub_shaped) - 1) * sub_step + (sub_desc - sub_asc)

        handle_shaped: _ShapedWord | None = None
        h_pad_x, h_pad_y, handle_pill_w, handle_pill_h = 34.0, 16.0, 0.0, 0.0
        if handle is not None:
            h_sz = 38.0
            handle_shaped = self.shape_token(handle, h_sz, base_rtl=_has_rtl(handle))
            if (
                handle_shaped.advance_px + 2.0 * h_pad_x > max_inner_w
                and handle_shaped.advance_px > 0.0
            ):
                h_sz = max(24.0, h_sz * ((max_inner_w - 2.0 * h_pad_x) / handle_shaped.advance_px))
                handle_shaped = self.shape_token(handle, h_sz, base_rtl=_has_rtl(handle))
            handle_pill_w = handle_shaped.advance_px + 2.0 * h_pad_x
            handle_pill_h = (handle_shaped.ink_bottom - handle_shaped.ink_top) + 2.0 * h_pad_y

        sub_gap = 24.0 if sub_shaped else 0.0
        handle_gap = 32.0 if handle_shaped is not None else 0.0
        content_h = accent_h + accent_gap + title_h + sub_gap + sub_h + handle_gap + handle_pill_h
        box_h = content_h + 2.0 * pad_y
        widest = max(title_widest, sub_widest, handle_pill_w)
        box_w = min(float(width - 120), max(560.0, widest + 2.0 * pad_x))

        # Vertically centered in upper-middle frame, keeping clear of bottom subtitle pill.
        target_cy = float(height) * 0.46
        if y_center_px > 600:
            target_cy = min(target_cy, float(y_center_px - 150) - box_h * 0.5)
        box_top = max(140.0, min(float(height) - box_h - 140.0, target_cy - box_h * 0.5))
        box_bottom = box_top + box_h
        box_left = (width - box_w) * 0.5
        box_right = (width + box_w) * 0.5

        cursor_y = box_top + pad_y
        accent_bar = (
            width * 0.5 - accent_w * 0.5,
            cursor_y,
            width * 0.5 + accent_w * 0.5,
            cursor_y + accent_h,
        )
        cursor_y += accent_h + accent_gap

        title_first_base = cursor_y - t_asc
        title_lines = tuple(
            (s, (width - s.advance_px) * 0.5, title_first_base + idx * title_step)
            for idx, s in enumerate(title_shaped)
        )
        cursor_y += title_h

        subtitle_lines: tuple[tuple[_ShapedWord, float, float], ...] = ()
        if sub_shaped:
            cursor_y += sub_gap
            sub_first_base = cursor_y - sub_asc
            subtitle_lines = tuple(
                (s, (width - s.advance_px) * 0.5, sub_first_base + idx * sub_step)
                for idx, s in enumerate(sub_shaped)
            )
            cursor_y += sub_h

        handle_line: tuple[_ShapedWord, float, float] | None = None
        handle_pill_rect: tuple[float, float, float, float] | None = None
        if handle_shaped is not None:
            cursor_y += handle_gap
            hp_left = (width - handle_pill_w) * 0.5
            hp_right = (width + handle_pill_w) * 0.5
            hp_top = cursor_y
            hp_bottom = cursor_y + handle_pill_h
            handle_pill_rect = (hp_left, hp_top, hp_right, hp_bottom)
            h_base = hp_top + h_pad_y - handle_shaped.ink_top
            handle_line = (handle_shaped, (width - handle_shaped.advance_px) * 0.5, h_base)

        dirty = (max(0, math.floor(box_top - 64)), min(height, math.ceil(box_bottom + 64)))
        return _EndCardLayout(
            start_ms=start_ms,
            end_ms=end_ms,
            title_lines=title_lines,
            subtitle_lines=subtitle_lines,
            handle_line=handle_line,
            handle_pill_rect=handle_pill_rect,
            accent_bar_rect=accent_bar,
            box_left=box_left,
            box_top=box_top,
            box_right=box_right,
            box_bottom=box_bottom,
            center_x=width * 0.5,
            center_y=(box_top + box_bottom) * 0.5,
            dirty_band=dirty,
        )


def _balance_hook_lines(tokens: Sequence[str], *, max_single_line_chars: int = 24) -> list[str]:
    joined = " ".join(tokens)
    if len(tokens) <= 2 or len(joined) <= max_single_line_chars:
        return [joined]
    best = min(
        range(1, len(tokens)),
        key=lambda k: abs(len(" ".join(tokens[:k])) - len(" ".join(tokens[k:])))
        + (8 if _clean(tokens[k - 1]) in KURDISH_PROCLITICS else 0),
    )
    return [" ".join(tokens[:best]), " ".join(tokens[best:])]


def _active_word_state(
    layout: _LaidOutChunk, t_ms: float, preset: ClientStylePreset
) -> tuple[int, float, float, tuple[int, int, int], int, tuple[int, int, int], bool]:
    words = layout.words
    idx = 0
    for k, lw in enumerate(words):
        if t_ms >= lw.word.start_ms:
            idx = k
        else:
            break

    def word_colors(lw: _LaidOutWord) -> tuple[tuple[int, int, int], int, tuple[int, int, int]]:
        if lw.word.is_power_word:
            return (_hex_to_rgb(preset.power_pill_hex), 255, _hex_to_rgb(preset.power_text_hex))
        pill_hex = layout.chunk.accent_color or preset.active_pill_hex
        return (
            _hex_to_rgb(pill_hex),
            preset.active_pill_alpha,
            _hex_to_rgb(preset.active_text_hex),
        )

    cur = words[idx]
    cur_rgb, cur_alpha, cur_ink = word_colors(cur)
    active_span_ms = float(
        (words[idx + 1].word.start_ms if idx + 1 < len(words) else layout.chunk.end_ms)
        - cur.word.start_ms
    )
    spoken_dur_ms = float(cur.word.end_ms - cur.word.start_ms)
    word_dur_ms = min(spoken_dur_ms, active_span_ms) if active_span_ms > 0.0 else spoken_dur_ms
    eff_glide_ms = _effective_pill_glide_ms(word_dur_ms)
    if idx == 0 or eff_glide_ms <= 0.0 or (dt := t_ms - cur.word.start_ms) >= eff_glide_ms:
        return (
            idx,
            cur.pill_left,
            cur.pill_right,
            cur_rgb,
            cur_alpha,
            cur_ink,
            cur.word.is_power_word,
        )
    prev = words[idx - 1]
    prev_rgb, prev_alpha, prev_ink = word_colors(prev)
    g = pill_glide_progress(dt, glide_ms=eff_glide_ms)
    rgb = (
        round(prev_rgb[0] + (cur_rgb[0] - prev_rgb[0]) * g),
        round(prev_rgb[1] + (cur_rgb[1] - prev_rgb[1]) * g),
        round(prev_rgb[2] + (cur_rgb[2] - prev_rgb[2]) * g),
    )
    ink = (
        round(prev_ink[0] + (cur_ink[0] - prev_ink[0]) * g),
        round(prev_ink[1] + (cur_ink[1] - prev_ink[1]) * g),
        round(prev_ink[2] + (cur_ink[2] - prev_ink[2]) * g),
    )
    fill_alpha = round(prev_alpha + (cur_alpha - prev_alpha) * g)
    return (
        idx,
        prev.pill_left + (cur.pill_left - prev.pill_left) * g,
        prev.pill_right + (cur.pill_right - prev.pill_right) * g,
        rgb,
        fill_alpha,
        ink,
        cur.word.is_power_word,
    )


def _draw_hook_title(
    skia: Any, canvas: Any, hook: _HookTitleLayout, t_ms: float, preset: ClientStylePreset
) -> None:
    if not 0.0 <= t_ms < HOOK_DURATION_MS:
        return
    scale = spring_bounce_scale(t_ms, duration_ms=140.0)
    alpha = (
        0.35 + 0.65 * (t_ms / 45.0)
        if t_ms < 45.0
        else (
            max(0.0, (HOOK_DURATION_MS - t_ms) / 250.0) if t_ms > HOOK_DURATION_MS - 250.0 else 1.0
        )
    )
    hr, hg, hb, ha = preset.hook_fill_rgba
    br, bg, bb = _hex_to_rgb(preset.hook_border_hex)
    ar, ag, ab_c = _hex_to_rgb(preset.accent_hex)
    pr, pg, pb = _hex_to_rgb(preset.power_pill_hex)
    hook_layout = getattr(preset, "hook_layout", "pill_card")
    full_a = max(0, min(255, round(alpha * 255)))
    canvas.save()
    canvas.translate(hook.center_x, hook.center_y)
    canvas.scale(scale, scale)
    canvas.translate(-hook.center_x, -hook.center_y)
    if hook_layout == "kinetic_headline":
        # Frameless high-impact editorial headline: soft diffused scrim + thick preset marker bar.
        scrim_rrect = skia.RRect.MakeRectXY(
            skia.Rect.MakeLTRB(
                hook.box_left - 14.0,
                hook.box_top - 4.0,
                hook.box_right + 14.0,
                hook.box_bottom + 8.0,
            ),
            36.0,
            36.0,
        )
        canvas.drawRRect(
            scrim_rrect,
            skia.Paint(
                AntiAlias=True,
                Color=skia.ColorSetARGB(round(135 * alpha), 6, 8, 14),
                MaskFilter=skia.MaskFilter.MakeBlur(skia.kNormal_BlurStyle, 22.0),
            ),
        )
        bar_pad = max(24.0, (hook.box_right - hook.box_left) * 0.14)
        underline_rrect = skia.RRect.MakeRectXY(
            skia.Rect.MakeLTRB(
                hook.box_left + bar_pad,
                hook.box_bottom - 5.0,
                hook.box_right - bar_pad,
                hook.box_bottom + 5.0,
            ),
            5.0,
            5.0,
        )
        canvas.drawRRect(
            underline_rrect,
            skia.Paint(
                AntiAlias=True,
                Color=skia.ColorSetARGB(round(140 * alpha), br, bg, bb),
                MaskFilter=skia.MaskFilter.MakeBlur(skia.kNormal_BlurStyle, 8.0),
            ),
        )
        canvas.drawRRect(
            underline_rrect,
            skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(full_a, br, bg, bb)),
        )
        t_stroke = skia.Paint(
            AntiAlias=True,
            Style=skia.Paint.kStroke_Style,
            StrokeWidth=5.0,
            StrokeJoin=skia.Paint.kRound_Join,
            Color=skia.ColorSetARGB(round(220 * alpha), 8, 8, 12),
        )
        t_sh = skia.Paint(
            AntiAlias=True,
            Color=skia.ColorSetARGB(round(215 * alpha), 0, 0, 0),
            MaskFilter=skia.MaskFilter.MakeBlur(skia.kNormal_BlurStyle, 6.0),
        )
        t_fg = skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(full_a, 255, 255, 255))
        t_accent = skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(full_a, pr, pg, pb))
        for line_idx, (shaped, bx, by) in enumerate(hook.lines):
            if shaped.blob is None:
                continue
            canvas.drawTextBlob(shaped.blob, bx, by + 5.0, t_sh)
            canvas.drawTextBlob(shaped.blob, bx, by, t_stroke)
            paint = t_accent if hook.accent_line_index == line_idx else t_fg
            canvas.drawTextBlob(shaped.blob, bx, by, paint)
        canvas.restore()
        return

    corner_r = 14.0 if hook_layout == "editorial_ribbon" else 24.0
    ed_extra = 14.0 if hook_layout == "editorial_ribbon" else 0.0
    ed_extra_l = ed_extra if not hook.is_rtl else 0.0
    ed_extra_r = ed_extra if hook.is_rtl else 0.0
    rrect = skia.RRect.MakeRectXY(
        skia.Rect.MakeLTRB(
            hook.box_left - ed_extra_l,
            hook.box_top,
            hook.box_right + ed_extra_r,
            hook.box_bottom,
        ),
        corner_r,
        corner_r,
    )
    sh = skia.Paint(
        AntiAlias=True,
        Color=skia.ColorSetARGB(round(145 * alpha), 0, 0, 0),
        MaskFilter=skia.MaskFilter.MakeBlur(skia.kNormal_BlurStyle, 11.0),
    )
    canvas.save()
    canvas.translate(0.0, 8.0)
    canvas.drawRRect(rrect, sh)
    canvas.restore()
    canvas.drawRRect(
        rrect, skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(round(ha * alpha), hr, hg, hb))
    )
    border_w = 1.5 if hook_layout == "editorial_ribbon" else 2.0
    border_a = (
        round(preset.hook_border_alpha * 0.62 * alpha)
        if hook_layout == "editorial_ribbon"
        else round(preset.hook_border_alpha * alpha)
    )
    canvas.drawRRect(
        rrect,
        skia.Paint(
            AntiAlias=True,
            Style=skia.Paint.kStroke_Style,
            StrokeWidth=border_w,
            Color=skia.ColorSetARGB(border_a, br, bg, bb),
        ),
    )
    if hook_layout == "editorial_ribbon":
        # Vertical brand ribbon: right edge for RTL, mirrored to left edge for LTR.
        if hook.is_rtl:
            rib_l = hook.box_right + ed_extra_r - 16.0
            rib_r = hook.box_right + ed_extra_r - 7.0
        else:
            rib_l = hook.box_left - ed_extra_l + 7.0
            rib_r = hook.box_left - ed_extra_l + 16.0
        rib_rrect = skia.RRect.MakeRectXY(
            skia.Rect.MakeLTRB(
                rib_l,
                hook.box_top + 16.0,
                rib_r,
                hook.box_bottom - 16.0,
            ),
            4.5,
            4.5,
        )
        canvas.drawRRect(
            rib_rrect,
            skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(full_a, br, bg, bb)),
        )
    elif hook.accent_bar_rect is not None:
        al, at, ar_, ab = hook.accent_bar_rect
        bar_rrect = skia.RRect.MakeRectXY(skia.Rect.MakeLTRB(al, at, ar_, ab), 3.0, 3.0)
        canvas.drawRRect(
            bar_rrect,
            skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(full_a, ar, ag, ab_c)),
        )
    t_sh = skia.Paint(
        AntiAlias=True,
        Color=skia.ColorSetARGB(round(170 * alpha), 0, 0, 0),
        MaskFilter=skia.MaskFilter.MakeBlur(skia.kNormal_BlurStyle, 4.0),
    )
    t_fg = skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(full_a, 255, 255, 255))
    accent_ink_rgb = (br, bg, bb) if hook_layout == "editorial_ribbon" else (ar, ag, ab_c)
    t_accent = skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(full_a, *accent_ink_rgb))
    for line_idx, (shaped, bx, by) in enumerate(hook.lines):
        if shaped.blob is None:
            continue
        canvas.drawTextBlob(shaped.blob, bx, by + 3.0, t_sh)
        paint = t_accent if hook.accent_line_index == line_idx else t_fg
        canvas.drawTextBlob(shaped.blob, bx, by, paint)
    canvas.restore()


def _draw_caption_chunk(
    skia: Any, canvas: Any, layout: _LaidOutChunk, t_ms: float, preset: ClientStylePreset
) -> None:
    dt = t_ms - layout.chunk.start_ms
    active_idx, p_left, p_right, rgb, pill_alpha, active_ink_rgb, is_power = _active_word_state(
        layout, t_ms, preset
    )
    chunk_scale = spring_bounce_scale(dt)
    fade = 1.0 if dt >= 25.0 else 0.68 + 0.32 * max(0.0, dt / 25.0)
    a_full = max(0, min(255, round(fade * 255)))
    a_pill = max(0, min(255, round(fade * pill_alpha)))
    radius = min(26.0, (layout.pill_bottom - layout.pill_top) * 0.28)

    cur_lw = layout.words[active_idx]
    w_dt = max(0.0, t_ms - cur_lw.word.start_ms)
    w_u = min(1.0, w_dt / 80.0)
    w_ease = 1.0 - (1.0 - w_u) ** 3
    w_scale = 1.0 + (0.10 if is_power else 0.06) * w_ease
    w_lift_y = -2.5 * w_ease
    p_cx = (p_left + p_right) * 0.5
    p_cy = (layout.pill_top + layout.pill_bottom) * 0.5
    cur_cx = (cur_lw.pill_left + cur_lw.pill_right) * 0.5
    sp_half_w = (p_right - p_left) * 0.5 * w_scale
    sp_half_h = (layout.pill_bottom - layout.pill_top) * 0.5 * w_scale
    sp_cy = p_cy + w_lift_y
    scaled_pill = skia.RRect.MakeRectXY(
        skia.Rect.MakeLTRB(
            p_cx - sp_half_w,
            sp_cy - sp_half_h,
            p_cx + sp_half_w,
            sp_cy + sp_half_h,
        ),
        radius * w_scale,
        radius * w_scale,
    )

    canvas.save()
    canvas.translate(layout.center_x, layout.center_y)
    canvas.scale(chunk_scale, chunk_scale)
    canvas.translate(-layout.center_x, -layout.center_y)

    # Soft feathered dark caption scrim + pill drop shadow clipped OUTSIDE scaled_pill so
    # fade-in / glass pills stay pure vivid hue (never muddied by dark underlayers).
    chunk_left = min(lw.pill_left for lw in layout.words) - 18.0
    chunk_right = max(lw.pill_right for lw in layout.words) + 18.0
    canvas.save()
    canvas.clipRect(
        skia.Rect.MakeLTRB(
            chunk_left - 80.0,
            layout.pill_top - 64.0,
            chunk_right + 80.0,
            layout.pill_bottom + 64.0,
        )
    )
    canvas.clipRRect(scaled_pill, skia.ClipOp.kDifference, True)
    scrim_rrect = skia.RRect.MakeRectXY(
        skia.Rect.MakeLTRB(
            chunk_left,
            layout.pill_top - 6.0,
            chunk_right,
            layout.pill_bottom + 6.0,
        ),
        28.0,
        28.0,
    )
    canvas.drawRRect(
        scrim_rrect,
        skia.Paint(
            AntiAlias=True,
            Color=skia.ColorSetARGB(round(90 * fade), 6, 8, 14),
            MaskFilter=skia.MaskFilter.MakeBlur(skia.kNormal_BlurStyle, 24.0),
        ),
    )
    canvas.restore()

    canvas.save()
    canvas.clipRRect(scaled_pill, skia.ClipOp.kDifference, True)
    canvas.translate(0.0, 8.0)
    canvas.drawRRect(
        scaled_pill,
        skia.Paint(
            AntiAlias=True,
            Color=skia.ColorSetARGB(round(165 * fade), 0, 0, 0),
            MaskFilter=skia.MaskFilter.MakeBlur(skia.kNormal_BlurStyle, 11.0),
        ),
    )
    canvas.restore()
    canvas.drawRRect(scaled_pill, skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(a_pill, *rgb)))
    if not is_power and preset.active_pill_border_hex is not None:
        border_rgb = _hex_to_rgb(preset.active_pill_border_hex)
        border_a = round(preset.active_pill_border_alpha * fade)
    else:
        border_rgb = (255, 255, 255)
        border_a = round((75 if is_power else preset.active_pill_border_alpha) * fade)
    if preset.active_pill_border_width_px > 0.0 and border_a > 0:
        canvas.drawRRect(
            scaled_pill,
            skia.Paint(
                AntiAlias=True,
                Style=skia.Paint.kStroke_Style,
                StrokeWidth=preset.active_pill_border_width_px,
                Color=skia.ColorSetARGB(border_a, *border_rgb),
            ),
        )
    outline_rgb = _hex_to_rgb(preset.inactive_outline_hex)
    white_rgb = _hex_to_rgb(preset.inactive_text_hex)
    stroke_w = max(12.0, layout.font_size_px * 0.18)

    def _inactive_paints(word_fade: float) -> tuple[Any, Any, Any]:
        wa = max(0, min(255, round(word_fade * 255)))
        w_sh = skia.Paint(
            AntiAlias=True,
            Color=skia.ColorSetARGB(round(215 * word_fade), 0, 0, 0),
            MaskFilter=skia.MaskFilter.MakeBlur(skia.kNormal_BlurStyle, 6.0),
        )
        w_stroke = skia.Paint(
            AntiAlias=True,
            Style=skia.Paint.kStroke_Style,
            StrokeWidth=stroke_w,
            StrokeJoin=skia.Paint.kRound_Join,
            StrokeCap=skia.Paint.kRound_Cap,
            Color=skia.ColorSetARGB(wa, *outline_rgb),
        )
        w_fill = skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(wa, *white_rgb))
        return w_sh, w_stroke, w_fill

    sh_full, stroke_full, fill_full = _inactive_paints(fade)
    sh_dim, stroke_dim, fill_dim = _inactive_paints(fade * 0.82)

    canvas.save()
    canvas.clipRRect(scaled_pill, skia.ClipOp.kDifference, True)
    for k, lw in enumerate(layout.words):
        if lw.shaped.blob is None:
            continue
        if k == active_idx:
            canvas.save()
            canvas.translate(cur_cx, p_cy + w_lift_y)
            canvas.scale(w_scale, w_scale)
            canvas.translate(-cur_cx, -p_cy)
            canvas.drawTextBlob(lw.shaped.blob, lw.x_origin, layout.baseline_y + 5.5, sh_full)
            canvas.drawTextBlob(lw.shaped.blob, lw.x_origin, layout.baseline_y, stroke_full)
            canvas.drawTextBlob(lw.shaped.blob, lw.x_origin, layout.baseline_y, fill_full)
            canvas.restore()
        else:
            w_sh, w_stroke, w_fill = (
                (sh_dim, stroke_dim, fill_dim)
                if k > active_idx
                else (
                    sh_full,
                    stroke_full,
                    fill_full,
                )
            )
            canvas.drawTextBlob(lw.shaped.blob, lw.x_origin, layout.baseline_y + 5.5, w_sh)
            canvas.drawTextBlob(lw.shaped.blob, lw.x_origin, layout.baseline_y, w_stroke)
            canvas.drawTextBlob(lw.shaped.blob, lw.x_origin, layout.baseline_y, w_fill)
    canvas.restore()

    canvas.save()
    canvas.clipRRect(scaled_pill, skia.ClipOp.kIntersect, True)
    ink_luma = 0.2126 * active_ink_rgb[0] + 0.7152 * active_ink_rgb[1] + 0.0722 * active_ink_rgb[2]
    ink_sh = (
        skia.Paint(
            AntiAlias=True,
            Color=skia.ColorSetARGB(round(145 * fade), 0, 0, 0),
            MaskFilter=skia.MaskFilter.MakeBlur(skia.kNormal_BlurStyle, 3.0),
        )
        if ink_luma > 140.0
        else None
    )
    ink = skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(a_full, *active_ink_rgb))
    for k, lw in enumerate(layout.words):
        if lw.shaped.blob is None:
            continue
        if k == active_idx:
            canvas.save()
            canvas.translate(cur_cx, p_cy + w_lift_y)
            canvas.scale(w_scale, w_scale)
            canvas.translate(-cur_cx, -p_cy)
            if ink_sh is not None:
                canvas.drawTextBlob(lw.shaped.blob, lw.x_origin, layout.baseline_y + 2.5, ink_sh)
            canvas.drawTextBlob(lw.shaped.blob, lw.x_origin, layout.baseline_y, ink)
            canvas.restore()
        else:
            if ink_sh is not None:
                canvas.drawTextBlob(lw.shaped.blob, lw.x_origin, layout.baseline_y + 2.5, ink_sh)
            canvas.drawTextBlob(lw.shaped.blob, lw.x_origin, layout.baseline_y, ink)
    canvas.restore()
    canvas.restore()


def _normalize_visual_interrupts(
    visual_interrupts: Sequence[tuple[int, int, str, str]],
) -> list[tuple[int, int, str, str]]:
    """Validate visual interrupts and enforce strict post-hook (>= 2600 ms) clearance."""
    out: list[tuple[int, int, str, str]] = []
    for start_ms, end_ms, text_ckb, position in visual_interrupts:
        if start_ms < 0 or end_ms <= start_ms:
            raise ValueError(f"invalid visual_interrupt time range {start_ms}..{end_ms} ms")
        cleaned = " ".join(text_ckb.strip().split())
        if not cleaned:
            raise ValueError("visual_interrupt text_ckb must not be empty")
        if position not in ("top", "chest", "lower_chest", "upper_left", "upper_right"):
            raise ValueError(
                "visual_interrupt position must be 'top', 'chest', 'lower_chest', "
                f"'upper_left', or 'upper_right', got {position!r}"
            )
        eff_start = max(start_ms, VISUAL_INTERRUPT_MIN_START_MS)
        if end_ms <= eff_start:
            continue
        out.append((eff_start, end_ms, cleaned, position))
    return out


def _normalize_speaker_bio(
    speaker_bio: tuple[str, str | None] | None,
) -> tuple[str, str | None] | None:
    if speaker_bio is None:
        return None
    if not isinstance(speaker_bio, tuple) or len(speaker_bio) != 2:
        raise ValueError("speaker_bio must be a (name_ckb, role_ckb) 2-tuple")
    name_raw, role_raw = speaker_bio
    if not isinstance(name_raw, str):
        raise ValueError("speaker_bio name_ckb must be a string")
    name_clean = " ".join(name_raw.strip().split())
    if not name_clean:
        raise ValueError("speaker_bio name_ckb must not be empty")
    if role_raw is not None and not isinstance(role_raw, str):
        raise ValueError("speaker_bio role_ckb must be a string or None")
    role_clean = " ".join(role_raw.strip().split()) if role_raw is not None else None
    return (name_clean, role_clean or None)


def _normalize_end_card(
    end_card: tuple[str, str | None, str | None] | None,
) -> tuple[str, str | None, str | None] | None:
    if end_card is None:
        return None
    if not isinstance(end_card, tuple) or len(end_card) != 3:
        raise ValueError("end_card must be a (title_ckb, subtitle_ckb, handle) 3-tuple")
    title_raw, subtitle_raw, handle_raw = end_card
    if not isinstance(title_raw, str):
        raise ValueError("end_card title_ckb must be a string")
    title_clean = " ".join(title_raw.strip().split())
    if not title_clean:
        raise ValueError("end_card title_ckb must not be empty")
    if subtitle_raw is not None and not isinstance(subtitle_raw, str):
        raise ValueError("end_card subtitle_ckb must be a string or None")
    if handle_raw is not None and not isinstance(handle_raw, str):
        raise ValueError("end_card handle must be a string or None")
    subtitle_clean = " ".join(subtitle_raw.strip().split()) if subtitle_raw is not None else None
    handle_clean = " ".join(handle_raw.strip().split()) if handle_raw is not None else None
    return (title_clean, subtitle_clean or None, handle_clean or None)


def _resolve_end_card_window(
    duration_ms: int | None,
    chunks: Sequence[ViralCaptionChunk],
    *,
    t_ms: int | None = None,
) -> tuple[int, int]:
    if duration_ms is not None:
        if duration_ms <= 0:
            raise ValueError(f"duration_ms must be > 0, got {duration_ms}")
        return (max(0, duration_ms - END_CARD_DURATION_MS), duration_ms)
    if chunks:
        max_end = max(c.end_ms for c in chunks)
        return (max(0, max_end - END_CARD_DURATION_MS), max_end)
    if t_ms is not None:
        return (max(0, t_ms - 500), t_ms + 1500)
    return (0, END_CARD_DURATION_MS)


def _interrupt_spring_scale(
    elapsed_ms: float, *, duration_ms: float = VISUAL_INTERRUPT_SPRING_MS
) -> float:
    """Spring pop-in ``0.86 -> 1.04 -> 1.00`` over ``duration_ms``."""
    if elapsed_ms <= 0.0:
        return 0.86
    if elapsed_ms >= duration_ms:
        return 1.00
    peak = duration_ms * 0.5
    if elapsed_ms < peak:
        u = elapsed_ms / peak
        return 0.86 + 0.18 * (1.0 - (1.0 - u) ** 3)
    u = (elapsed_ms - peak) / (duration_ms - peak)
    return 1.04 - 0.04 * (3.0 * u * u - 2.0 * u * u * u)


def _draw_visual_interrupt(
    skia: Any,
    canvas: Any,
    item: _VisualInterruptLayout,
    t_ms: float,
    preset: ClientStylePreset,
) -> None:
    if not item.start_ms <= t_ms < item.end_ms:
        return
    dt = t_ms - item.start_ms
    rem = item.end_ms - t_ms
    scale = _interrupt_spring_scale(dt)
    if dt < 40.0:
        alpha = 0.25 + 0.75 * (dt / 40.0)
    elif rem < VISUAL_INTERRUPT_FADE_OUT_MS:
        alpha = max(0.0, rem / VISUAL_INTERRUPT_FADE_OUT_MS)
    else:
        alpha = 1.0

    corner_r = 16.0 if item.position in ("lower_chest", "upper_left", "upper_right") else 22.0
    rrect = skia.RRect.MakeRectXY(
        skia.Rect.MakeLTRB(item.box_left, item.box_top, item.box_right, item.box_bottom),
        corner_r,
        corner_r,
    )
    ir, ig, ib, ia = preset.interrupt_fill_rgba
    canvas.save()
    canvas.translate(item.center_x, item.center_y)
    canvas.scale(scale, scale)
    canvas.translate(-item.center_x, -item.center_y)

    canvas.save()
    canvas.translate(0.0, 8.0)
    canvas.drawRRect(
        rrect,
        skia.Paint(
            AntiAlias=True,
            Color=skia.ColorSetARGB(round(150 * alpha), 0, 0, 0),
            MaskFilter=skia.MaskFilter.MakeBlur(skia.kNormal_BlurStyle, 11.0),
        ),
    )
    canvas.restore()
    canvas.drawRRect(
        rrect, skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(round(ia * alpha), ir, ig, ib))
    )
    canvas.drawRRect(
        rrect,
        skia.Paint(
            AntiAlias=True,
            Style=skia.Paint.kStroke_Style,
            StrokeWidth=3.0,
            Color=skia.ColorSetARGB(round(240 * alpha), *item.border_rgb),
        ),
    )
    canvas.save()
    canvas.clipRRect(rrect, doAntiAlias=True)
    t_sh = skia.Paint(
        AntiAlias=True,
        Color=skia.ColorSetARGB(round(170 * alpha), 0, 0, 0),
        MaskFilter=skia.MaskFilter.MakeBlur(skia.kNormal_BlurStyle, 4.0),
    )
    raw_p = min(1.0, max(0.0, dt / 560.0))
    count_p = 1.0 - (1.0 - raw_p) ** 3
    if item.stat_hero_frames:
        f_idx = min(
            len(item.stat_hero_frames) - 1,
            max(0, int(round(count_p * (len(item.stat_hero_frames) - 1)))),
        )
        hero_tuple: tuple[_ShapedWord, float, float] | None = item.stat_hero_frames[f_idx]
    else:
        hero_tuple = item.stat_hero
    if hero_tuple is not None:
        hero_s, hx, hy = hero_tuple
        if hero_s.blob is not None:
            is_corner_item = item.position in ("upper_left", "upper_right")
            glow_sigma = 4.0 if is_corner_item else 10.0
            glow_alpha = 85 if is_corner_item else 125
            hero_glow = skia.Paint(
                AntiAlias=True,
                Color=skia.ColorSetARGB(round(glow_alpha * alpha), *item.border_rgb),
                MaskFilter=skia.MaskFilter.MakeBlur(skia.kNormal_BlurStyle, glow_sigma),
            )
            hero_fg = skia.Paint(
                AntiAlias=True,
                Color=skia.ColorSetARGB(max(0, min(255, round(alpha * 255))), *item.border_rgb),
            )
            canvas.drawTextBlob(hero_s.blob, hx, hy + 4.0, t_sh)
            canvas.drawTextBlob(hero_s.blob, hx, hy, hero_glow)
            canvas.drawTextBlob(hero_s.blob, hx, hy, hero_fg)
    if item.stat_bar_rect is not None and item.stat_bar_pct > 0.0:
        bl, bt, br, bb = item.stat_bar_rect
        bar_r = (bb - bt) * 0.5
        canvas.drawRRect(
            skia.RRect.MakeRectXY(skia.Rect.MakeLTRB(bl, bt, br, bb), bar_r, bar_r),
            skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(round(55 * alpha), 255, 255, 255)),
        )
        fill_w = max(bar_r * 2.0, (br - bl) * (item.stat_bar_pct / 100.0) * count_p)
        canvas.drawRRect(
            skia.RRect.MakeRectXY(
                skia.Rect.MakeLTRB(bl, bt, min(br, bl + fill_w), bb), bar_r, bar_r
            ),
            skia.Paint(
                AntiAlias=True, Color=skia.ColorSetARGB(round(235 * alpha), *item.border_rgb)
            ),
        )
    if item.divider_rect is not None:
        dl, dt_, dr, db = item.divider_rect
        canvas.drawRRect(
            skia.RRect.MakeRectXY(skia.Rect.MakeLTRB(dl, dt_, dr, db), 2.0, 2.0),
            skia.Paint(
                AntiAlias=True,
                Color=skia.ColorSetARGB(round(215 * alpha), *item.border_rgb),
            ),
        )
    if item.vs_boxes:
        for b_i, (vl, vt, vr, vb) in enumerate(item.vs_boxes):
            box_rr = skia.RRect.MakeRectXY(skia.Rect.MakeLTRB(vl, vt, vr, vb), 14.0, 14.0)
            canvas.drawRRect(
                box_rr,
                skia.Paint(
                    AntiAlias=True, Color=skia.ColorSetARGB(round(26 * alpha), 255, 255, 255)
                ),
            )
            stroke_rgb = item.border_rgb if b_i == 0 else _hex_to_rgb(preset.power_pill_hex)
            canvas.drawRRect(
                box_rr,
                skia.Paint(
                    AntiAlias=True,
                    Style=skia.Paint.kStroke_Style,
                    StrokeWidth=2.0,
                    Color=skia.ColorSetARGB(round(165 * alpha), *stroke_rgb),
                ),
            )
    if item.vs_pill_rect is not None:
        pl, pt, pr, pb = item.vs_pill_rect
        p_r = (pr - pl) * 0.5
        canvas.drawRRect(
            skia.RRect.MakeRectXY(skia.Rect.MakeLTRB(pl, pt, pr, pb), p_r, p_r),
            skia.Paint(
                AntiAlias=True, Color=skia.ColorSetARGB(round(240 * alpha), *item.border_rgb)
            ),
        )
        if item.vs_pill_label is not None and item.vs_pill_label[0].blob is not None:
            vs_s, vx, vy = item.vs_pill_label
            ink_rgb = _hex_to_rgb(preset.active_text_hex)
            canvas.drawTextBlob(
                vs_s.blob,
                vx,
                vy,
                skia.Paint(
                    AntiAlias=True,
                    Color=skia.ColorSetARGB(max(0, min(255, round(alpha * 255))), *ink_rgb),
                ),
            )
    if item.timeline_track_rect is not None:
        tl, tt, tr, tb = item.timeline_track_rect
        tr_r = (tb - tt) * 0.5
        canvas.drawRRect(
            skia.RRect.MakeRectXY(skia.Rect.MakeLTRB(tl, tt, tr, tb), tr_r, tr_r),
            skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(round(60 * alpha), 255, 255, 255)),
        )
        fill_r = tl + (tr - tl) * count_p
        if fill_r > tl + 1.0:
            canvas.drawRRect(
                skia.RRect.MakeRectXY(skia.Rect.MakeLTRB(tl, tt, fill_r, tb), tr_r, tr_r),
                skia.Paint(
                    AntiAlias=True, Color=skia.ColorSetARGB(round(240 * alpha), *item.border_rgb)
                ),
            )
        tl_fg = skia.Paint(
            AntiAlias=True,
            Color=skia.ColorSetARGB(max(0, min(255, round(alpha * 255))), 255, 255, 255),
        )
        for nx, ny, n_sh, tx, ty in item.timeline_nodes:
            lit = nx <= fill_r + 6.0
            dot_alpha = round((250 if lit else 110) * alpha)
            canvas.drawCircle(
                nx,
                ny,
                10.0,
                skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(dot_alpha, *item.border_rgb)),
            )
            canvas.drawCircle(
                nx,
                ny,
                4.5,
                skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(round(230 * alpha), 12, 16, 26)),
            )
            if n_sh.blob is not None:
                canvas.drawTextBlob(n_sh.blob, tx, ty + 3.0, t_sh)
                canvas.drawTextBlob(n_sh.blob, tx, ty, tl_fg)
    if item.secondary_divider_rect is not None:
        sl, st_, sr_, sb = item.secondary_divider_rect
        canvas.drawRRect(
            skia.RRect.MakeRectXY(skia.Rect.MakeLTRB(sl, st_, sr_, sb), 1.0, 1.0),
            skia.Paint(
                AntiAlias=True,
                Color=skia.ColorSetARGB(round(135 * alpha), 255, 255, 255),
            ),
        )
    t_fg = skia.Paint(
        AntiAlias=True, Color=skia.ColorSetARGB(max(0, min(255, round(alpha * 255))), 255, 255, 255)
    )
    for shaped, bx, by in item.lines:
        if shaped.blob is None:
            continue
        canvas.drawTextBlob(shaped.blob, bx, by + 3.0, t_sh)
        canvas.drawTextBlob(shaped.blob, bx, by, t_fg)
    canvas.restore()
    canvas.restore()


def _draw_speaker_bio(
    skia: Any,
    canvas: Any,
    bio: _SpeakerBioLayout,
    t_ms: float,
    preset: ClientStylePreset,
) -> None:
    if not bio.start_ms <= t_ms < bio.end_ms:
        return
    dt = t_ms - bio.start_ms
    rem = bio.end_ms - t_ms
    scale = _interrupt_spring_scale(dt, duration_ms=float(SPEAKER_BIO_SPRING_MS))
    slide_u = min(1.0, max(0.0, dt / float(SPEAKER_BIO_SPRING_MS)))
    slide_px = (1.0 - (1.0 - slide_u) ** 3 - 1.0) * (-18.0 if bio.is_rtl else 18.0)
    if dt < 60.0:
        alpha = 0.15 + 0.85 * (dt / 60.0)
    elif rem < SPEAKER_BIO_FADE_OUT_MS:
        alpha = max(0.0, rem / float(SPEAKER_BIO_FADE_OUT_MS))
    else:
        alpha = 1.0

    rrect = skia.RRect.MakeRectXY(
        skia.Rect.MakeLTRB(bio.box_left, bio.box_top, bio.box_right, bio.box_bottom), 20.0, 20.0
    )
    hr, hg, hb, ha = preset.hook_fill_rgba
    fill_a = max(224, ha)
    accent_rgb = _hex_to_rgb(preset.accent_hex)
    border_rgb = _hex_to_rgb(preset.hook_border_hex)
    a_full = max(0, min(255, round(alpha * 255)))

    canvas.save()
    canvas.translate(bio.center_x + slide_px, bio.center_y)
    canvas.scale(scale, scale)
    canvas.translate(-bio.center_x, -bio.center_y)

    canvas.save()
    canvas.translate(0.0, 7.0)
    canvas.drawRRect(
        rrect,
        skia.Paint(
            AntiAlias=True,
            Color=skia.ColorSetARGB(round(150 * alpha), 0, 0, 0),
            MaskFilter=skia.MaskFilter.MakeBlur(skia.kNormal_BlurStyle, 10.0),
        ),
    )
    canvas.restore()
    canvas.drawRRect(
        rrect,
        skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(round(fill_a * alpha), hr, hg, hb)),
    )
    canvas.drawRRect(
        rrect,
        skia.Paint(
            AntiAlias=True,
            Style=skia.Paint.kStroke_Style,
            StrokeWidth=2.0,
            Color=skia.ColorSetARGB(round(205 * alpha), *border_rgb),
        ),
    )
    bl, bt, br_x, bb = bio.accent_bar_rect
    bar_rrect = skia.RRect.MakeRectXY(skia.Rect.MakeLTRB(bl, bt, br_x, bb), 3.5, 3.5)
    canvas.drawRRect(
        bar_rrect, skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(a_full, *accent_rgb))
    )

    t_sh = skia.Paint(
        AntiAlias=True,
        Color=skia.ColorSetARGB(round(160 * alpha), 0, 0, 0),
        MaskFilter=skia.MaskFilter.MakeBlur(skia.kNormal_BlurStyle, 3.0),
    )
    name_fg = skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(a_full, 255, 255, 255))
    name_s, nx, ny = bio.name_line
    if name_s.blob is not None:
        canvas.drawTextBlob(name_s.blob, nx, ny + 2.5, t_sh)
        canvas.drawTextBlob(name_s.blob, nx, ny, name_fg)
    if bio.role_line is not None:
        role_s, rx, ry = bio.role_line
        if role_s.blob is not None:
            role_fg = skia.Paint(
                AntiAlias=True, Color=skia.ColorSetARGB(round(235 * alpha), 216, 224, 238)
            )
            canvas.drawTextBlob(role_s.blob, rx, ry + 2.0, t_sh)
            canvas.drawTextBlob(role_s.blob, rx, ry, role_fg)
    canvas.restore()


def _draw_end_card(
    skia: Any,
    canvas: Any,
    card: _EndCardLayout,
    t_ms: float,
    preset: ClientStylePreset,
) -> None:
    if not card.start_ms <= t_ms < card.end_ms:
        return
    dt = t_ms - card.start_ms
    scale = _interrupt_spring_scale(dt, duration_ms=float(END_CARD_SPRING_MS))
    alpha = min(1.0, max(0.0, dt / 140.0)) if dt < 140.0 else 1.0
    a_full = max(0, min(255, round(alpha * 255)))

    rrect = skia.RRect.MakeRectXY(
        skia.Rect.MakeLTRB(card.box_left, card.box_top, card.box_right, card.box_bottom), 32.0, 32.0
    )
    hr, hg, hb, _ = preset.hook_fill_rgba
    border_rgb = _hex_to_rgb(preset.hook_border_hex)
    accent_rgb = _hex_to_rgb(preset.accent_hex)

    canvas.save()
    canvas.translate(card.center_x, card.center_y)
    canvas.scale(scale, scale)
    canvas.translate(-card.center_x, -card.center_y)

    canvas.save()
    canvas.translate(0.0, 12.0)
    canvas.drawRRect(
        rrect,
        skia.Paint(
            AntiAlias=True,
            Color=skia.ColorSetARGB(round(175 * alpha), 0, 0, 0),
            MaskFilter=skia.MaskFilter.MakeBlur(skia.kNormal_BlurStyle, 18.0),
        ),
    )
    canvas.restore()
    canvas.drawRRect(
        rrect, skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(round(238 * alpha), hr, hg, hb))
    )
    canvas.drawRRect(
        rrect,
        skia.Paint(
            AntiAlias=True,
            Style=skia.Paint.kStroke_Style,
            StrokeWidth=3.0,
            Color=skia.ColorSetARGB(round(235 * alpha), *border_rgb),
        ),
    )

    al, at, ar, ab = card.accent_bar_rect
    canvas.drawRRect(
        skia.RRect.MakeRectXY(skia.Rect.MakeLTRB(al, at, ar, ab), 3.5, 3.5),
        skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(a_full, *accent_rgb)),
    )

    t_sh = skia.Paint(
        AntiAlias=True,
        Color=skia.ColorSetARGB(round(170 * alpha), 0, 0, 0),
        MaskFilter=skia.MaskFilter.MakeBlur(skia.kNormal_BlurStyle, 4.0),
    )
    t_fg = skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(a_full, 255, 255, 255))
    for shaped, bx, by in card.title_lines:
        if shaped.blob is None:
            continue
        canvas.drawTextBlob(shaped.blob, bx, by + 3.0, t_sh)
        canvas.drawTextBlob(shaped.blob, bx, by, t_fg)

    if card.subtitle_lines:
        s_fg = skia.Paint(
            AntiAlias=True, Color=skia.ColorSetARGB(round(235 * alpha), 216, 223, 236)
        )
        for shaped, bx, by in card.subtitle_lines:
            if shaped.blob is None:
                continue
            canvas.drawTextBlob(shaped.blob, bx, by + 2.0, t_sh)
            canvas.drawTextBlob(shaped.blob, bx, by, s_fg)

    if card.handle_line is not None and card.handle_pill_rect is not None:
        hl, ht, hr_x, hb_y = card.handle_pill_rect
        h_rad = min(24.0, (hb_y - ht) * 0.48)
        h_rrect = skia.RRect.MakeRectXY(skia.Rect.MakeLTRB(hl, ht, hr_x, hb_y), h_rad, h_rad)
        hp_rgb = _hex_to_rgb(preset.active_pill_hex)
        hp_a = max(0, min(255, round(preset.active_pill_alpha * alpha)))
        canvas.drawRRect(
            h_rrect, skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(hp_a, *hp_rgb))
        )
        if preset.active_pill_border_hex is not None:
            hb_rgb = _hex_to_rgb(preset.active_pill_border_hex)
            canvas.drawRRect(
                h_rrect,
                skia.Paint(
                    AntiAlias=True,
                    Style=skia.Paint.kStroke_Style,
                    StrokeWidth=preset.active_pill_border_width_px,
                    Color=skia.ColorSetARGB(
                        round(preset.active_pill_border_alpha * alpha), *hb_rgb
                    ),
                ),
            )
        h_ink_rgb = _hex_to_rgb(preset.active_text_hex)
        h_shaped, hx, hy = card.handle_line
        if h_shaped.blob is not None:
            h_luma = 0.2126 * h_ink_rgb[0] + 0.7152 * h_ink_rgb[1] + 0.0722 * h_ink_rgb[2]
            if h_luma > 140.0:
                canvas.drawTextBlob(h_shaped.blob, hx, hy + 2.0, t_sh)
            canvas.drawTextBlob(
                h_shaped.blob,
                hx,
                hy,
                skia.Paint(AntiAlias=True, Color=skia.ColorSetARGB(a_full, *h_ink_rgb)),
            )
    canvas.restore()


def _active_chunk_idx(layouts: Sequence[_LaidOutChunk], t_ms: float) -> int | None:
    return next(
        (i for i, lay in enumerate(layouts) if lay.chunk.start_ms <= t_ms < lay.chunk.end_ms), None
    )


def _active_interrupt_indices(
    interrupts: Sequence[_VisualInterruptLayout], t_ms: float
) -> tuple[int, ...]:
    return tuple(i for i, it in enumerate(interrupts) if it.start_ms <= t_ms < it.end_ms)


def _frame_state_key(
    layouts: Sequence[_LaidOutChunk],
    hook: _HookTitleLayout | None,
    interrupts: Sequence[_VisualInterruptLayout],
    bio: _SpeakerBioLayout | None,
    end_card: _EndCardLayout | None,
    t_ms: float,
    preset: ClientStylePreset,
) -> tuple[object, ...]:
    hook_key: object = (
        ("anim", round(t_ms))
        if hook is not None
        and 0.0 <= t_ms < HOOK_DURATION_MS
        and (t_ms < 160.0 or t_ms > HOOK_DURATION_MS - 250.0)
        else (("hold",) if hook is not None and 0.0 <= t_ms < HOOK_DURATION_MS else None)
    )
    int_keys: list[object] = []
    for i_idx in _active_interrupt_indices(interrupts, t_ms):
        it = interrupts[i_idx]
        dt = t_ms - it.start_ms
        rem = it.end_ms - t_ms
        has_kinetic = bool(it.stat_hero_frames or it.stat_bar_rect or it.timeline_track_rect)
        if dt < VISUAL_INTERRUPT_SPRING_MS or rem < VISUAL_INTERRUPT_FADE_OUT_MS:
            int_keys.append((i_idx, "anim", round(dt)))
        elif has_kinetic and dt < 600.0:
            int_keys.append((i_idx, "kinetic", int(dt // 40.0)))
        else:
            int_keys.append((i_idx, "hold"))
    int_key: object = tuple(int_keys) if int_keys else None

    bio_key: object = None
    if bio is not None and bio.start_ms <= t_ms < bio.end_ms:
        b_dt = t_ms - bio.start_ms
        b_rem = bio.end_ms - t_ms
        bio_key = (
            ("anim", round(b_dt))
            if b_dt < SPEAKER_BIO_SPRING_MS or b_rem < SPEAKER_BIO_FADE_OUT_MS
            else ("hold",)
        )

    end_key: object = None
    if end_card is not None and end_card.start_ms <= t_ms < end_card.end_ms:
        e_dt = t_ms - end_card.start_ms
        end_key = ("anim", round(e_dt)) if e_dt < END_CARD_SPRING_MS else ("hold",)

    chunk_idx = _active_chunk_idx(layouts, t_ms)
    if chunk_idx is None:
        return (hook_key, int_key, bio_key, end_key, None)
    lay = layouts[chunk_idx]
    dt = t_ms - lay.chunk.start_ms
    active_w, _, _, _, _, _, _ = _active_word_state(lay, t_ms, preset)
    cur_lw = lay.words[active_w]
    active_span_ms = float(
        (
            lay.words[active_w + 1].word.start_ms
            if active_w + 1 < len(lay.words)
            else lay.chunk.end_ms
        )
        - cur_lw.word.start_ms
    )
    spoken_dur_ms = float(cur_lw.word.end_ms - cur_lw.word.start_ms)
    word_dur_ms = min(spoken_dur_ms, active_span_ms) if active_span_ms > 0.0 else spoken_dur_ms
    eff_glide_ms = _effective_pill_glide_ms(word_dur_ms)
    g_dt = t_ms - cur_lw.word.start_ms if active_w > 0 else eff_glide_ms
    w_dt = max(0.0, t_ms - cur_lw.word.start_ms)
    return (
        hook_key,
        int_key,
        bio_key,
        end_key,
        chunk_idx,
        round(dt) if dt < SPRING_BOUNCE_MS else -1,
        active_w,
        round(g_dt) if g_dt < eff_glide_ms else -1,
        round(w_dt) if w_dt < 80.0 else -1,
    )


def _render_single_surface(
    chunks: Sequence[ViralCaptionChunk],
    *,
    t_ms: int,
    font_path: Path,
    hook_title_ckb: str | None,
    visual_interrupts: Sequence[tuple[int, int, str, str]],
    style_preset: ClientStylePreset | str | None,
    speaker_bio: tuple[str, str | None] | None,
    end_card: tuple[str, str | None, str | None] | None,
    duration_ms: int | None,
    width: int,
    height: int,
    y_center_px: int,
    background_rgba: tuple[int, int, int, int],
    hook_y_top_px: float = 250.0,
    split_screen_windows_ms: Sequence[tuple[int, int]] = (),
    protected_boxes_ms: Sequence[tuple[int, int, int, int]] = (),
    face_boxes_ms: Sequence[tuple[int, int, int, int]] = (),
    extra_avoid_boxes_ms: Sequence[tuple[int, int, int, int]] = (),
    platform_profile: PlatformProfile = "reels",
    speaker_bio_window_ms: tuple[int, int] | None | _UnsetType = _UNSET,
) -> tuple[Any, Any]:
    if width <= 0 or height <= 0:
        raise ValueError(f"invalid frame dimensions {width}x{height}")
    if not 0 < y_center_px < height:
        raise ValueError(f"y_center_px={y_center_px} must lie inside 1..{height - 1}")
    preset = resolve_client_style_preset(style_preset)
    norm_interrupts = _normalize_visual_interrupts(visual_interrupts)
    norm_bio = _normalize_speaker_bio(speaker_bio)
    norm_end_card = _normalize_end_card(end_card)
    shaper = _SkiaHarfBuzzShaper(font_path)
    skia = shaper.skia

    hook = (
        shaper.layout_hook_title(hook_title_ckb, width=width, y_top_px=hook_y_top_px)
        if hook_title_ckb and hook_title_ckb.strip()
        else None
    )
    interrupt_layouts = [
        shaper.layout_visual_interrupt(
            s,
            e,
            txt,
            pos,
            width=width,
            height=height,
            y_center_px=y_center_px,
            preset=preset,
            platform_profile=platform_profile,
        )
        for s, e, txt, pos in norm_interrupts
    ]
    hook_pad = int(round(36 * (height / 1920.0)))
    hook_box: tuple[int, int, int, int] | None = None
    if hook is not None:
        h_end = min(HOOK_DURATION_MS, duration_ms) if duration_ms is not None else HOOK_DURATION_MS
        if h_end > 0:
            h_top = max(0, int(math.floor(hook.box_top)))
            h_bot = min(height, int(math.ceil(hook.box_bottom)) + hook_pad)
            hook_box = (0, h_end, h_top, h_bot)
    card_avoid_boxes: list[tuple[int, int, int, int]] = [
        (
            int(iv.start_ms),
            int(iv.end_ms),
            max(0, int(math.floor(iv.box_top)) - 12),
            min(height, int(math.ceil(iv.box_bottom)) + 12),
        )
        for iv in interrupt_layouts
        if iv.end_ms > iv.start_ms
    ]
    cap_half = int(round(115 * (height / 1920.0)))
    hook_collides_default = (
        hook_box is not None
        and min(y_center_px + cap_half, hook_box[3]) - max(y_center_px - cap_half, hook_box[2]) > 0
    )
    if protected_boxes_ms or hook_collides_default or card_avoid_boxes or extra_avoid_boxes_ms:
        from hawedit.visual_saliency import resolve_chunk_safe_y_centers

        eff_protected = (
            (*protected_boxes_ms, hook_box)
            if (hook_collides_default and hook_box is not None)
            else protected_boxes_ms
        )
        avoid_boxes: list[tuple[int, int, int, int]] = [
            *face_boxes_ms,
            *card_avoid_boxes,
            *extra_avoid_boxes_ms,
        ]
        if hook_box is not None and not hook_collides_default:
            avoid_boxes.append(hook_box)
        chunk_y_centers = resolve_chunk_safe_y_centers(
            chunks,
            y_center_px=y_center_px,
            height=height,
            duration_ms=duration_ms,
            has_end_card=norm_end_card is not None,
            split_screen_windows_ms=split_screen_windows_ms,
            protected_boxes_ms=eff_protected,
            avoid_boxes_ms=avoid_boxes,
            platform_profile=platform_profile,
        )
    else:
        chunk_y_centers = tuple(
            _resolve_chunk_y_center(
                c,
                y_center_px=y_center_px,
                height=height,
                duration_ms=duration_ms,
                has_end_card=norm_end_card is not None,
                split_screen_windows_ms=split_screen_windows_ms,
                face_boxes_ms=face_boxes_ms,
                platform_profile=platform_profile,
            )
            for c in chunks
        )

    layouts = [
        shaper.layout_chunk(c, width=width, y_center_px=chunk_y, platform_profile=platform_profile)
        for c, chunk_y in zip(chunks, chunk_y_centers, strict=True)
    ]
    bio_win = (
        _resolve_bio_window_arg(speaker_bio_window_ms, duration_ms=duration_ms)
        if norm_bio is not None
        else None
    )
    bio_layout = (
        shaper.layout_speaker_bio(
            norm_bio[0],
            norm_bio[1],
            width=width,
            height=height,
            y_center_px=y_center_px,
            start_ms=bio_win[0],
            end_ms=bio_win[1],
        )
        if (norm_bio is not None and bio_win is not None)
        else None
    )
    end_card_layout: _EndCardLayout | None = None
    if norm_end_card is not None:
        ec_start, ec_end = _resolve_end_card_window(duration_ms, chunks, t_ms=t_ms)
        end_card_layout = shaper.layout_end_card(
            norm_end_card[0],
            norm_end_card[1],
            norm_end_card[2],
            start_ms=ec_start,
            end_ms=ec_end,
            width=width,
            height=height,
            y_center_px=y_center_px,
        )
    info = skia.ImageInfo.Make(
        width, height, skia.ColorType.kRGBA_8888_ColorType, skia.AlphaType.kPremul_AlphaType
    )
    surface = skia.Surface.MakeRaster(info)
    if surface is None:
        raise TikTokSubtitleError(f"Skia failed to allocate {width}x{height} surface")
    canvas = surface.getCanvas()
    r, g, b, a = background_rgba
    canvas.clear(skia.ColorSetARGB(a, r, g, b))
    if hook is not None:
        _draw_hook_title(skia, canvas, hook, float(t_ms), preset)
    for i_idx in _active_interrupt_indices(interrupt_layouts, float(t_ms)):
        _draw_visual_interrupt(skia, canvas, interrupt_layouts[i_idx], float(t_ms), preset)
    if bio_layout is not None:
        _draw_speaker_bio(skia, canvas, bio_layout, float(t_ms), preset)
    if end_card_layout is not None:
        _draw_end_card(skia, canvas, end_card_layout, float(t_ms), preset)
    if (idx := _active_chunk_idx(layouts, float(t_ms))) is not None:
        _draw_caption_chunk(skia, canvas, layouts[idx], float(t_ms), preset)
    return skia, surface


def render_tiktok_frame_rgba(
    chunks: Sequence[ViralCaptionChunk],
    *,
    t_ms: int,
    font_path: Path,
    hook_title_ckb: str | None = None,
    visual_interrupts: Sequence[tuple[int, int, str, str]] = (),
    style_preset: ClientStylePreset | str | None = None,
    speaker_bio: tuple[str, str | None] | None = None,
    end_card: tuple[str, str | None, str | None] | None = None,
    duration_ms: int | None = None,
    width: int = 1080,
    height: int = 1920,
    y_center_px: int | None = None,
    background_rgba: tuple[int, int, int, int] = (0, 0, 0, 0),
    split_screen_windows_ms: Sequence[tuple[int, int]] = (),
    platform_profile: PlatformProfile = "reels",
    speaker_bio_window_ms: tuple[int, int] | None | _UnsetType = _UNSET,
) -> bytes:
    """Render one 1080×1920 straight-RGBA frame at ``t_ms``."""
    eff_y = (
        int(y_center_px)
        if y_center_px is not None
        else _platform_default_y_center_px(platform_profile, height)
    )
    skia, surface = _render_single_surface(
        chunks,
        t_ms=t_ms,
        font_path=font_path,
        hook_title_ckb=hook_title_ckb,
        visual_interrupts=visual_interrupts,
        style_preset=style_preset,
        speaker_bio=speaker_bio,
        end_card=end_card,
        duration_ms=duration_ms,
        width=width,
        height=height,
        y_center_px=eff_y,
        background_rgba=background_rgba,
        split_screen_windows_ms=split_screen_windows_ms,
        platform_profile=platform_profile,
        speaker_bio_window_ms=speaker_bio_window_ms,
    )
    out = bytearray(width * height * 4)
    unpremul = skia.ImageInfo.Make(
        width, height, skia.ColorType.kRGBA_8888_ColorType, skia.AlphaType.kUnpremul_AlphaType
    )
    if not surface.readPixels(unpremul, out, width * 4, 0, 0):
        raise TikTokSubtitleError("Skia Surface.readPixels failed")
    return bytes(out)


def render_tiktok_preview_png(
    chunks: Sequence[ViralCaptionChunk],
    *,
    t_ms: int,
    output_png: Path,
    font_path: Path,
    hook_title_ckb: str | None = None,
    visual_interrupts: Sequence[tuple[int, int, str, str]] = (),
    style_preset: ClientStylePreset | str | None = None,
    speaker_bio: tuple[str, str | None] | None = None,
    end_card: tuple[str, str | None, str | None] | None = None,
    duration_ms: int | None = None,
    width: int = 1080,
    height: int = 1920,
    y_center_px: int | None = None,
    background_rgba: tuple[int, int, int, int] = (18, 20, 28, 255),
    split_screen_windows_ms: Sequence[tuple[int, int]] = (),
    protected_boxes_ms: Sequence[tuple[int, int, int, int]] = (),
    face_boxes_ms: Sequence[tuple[int, int, int, int]] = (),
    platform_profile: PlatformProfile = "reels",
    speaker_bio_window_ms: tuple[int, int] | None | _UnsetType = _UNSET,
) -> Path:
    """Render one 1080×1920 PNG preview frame directly via Skia."""
    eff_y = (
        int(y_center_px)
        if y_center_px is not None
        else _platform_default_y_center_px(platform_profile, height)
    )
    skia, surface = _render_single_surface(
        chunks,
        t_ms=t_ms,
        font_path=font_path,
        hook_title_ckb=hook_title_ckb,
        visual_interrupts=visual_interrupts,
        style_preset=style_preset,
        speaker_bio=speaker_bio,
        end_card=end_card,
        duration_ms=duration_ms,
        width=width,
        height=height,
        y_center_px=eff_y,
        background_rgba=background_rgba,
        split_screen_windows_ms=split_screen_windows_ms,
        protected_boxes_ms=protected_boxes_ms,
        face_boxes_ms=face_boxes_ms,
        platform_profile=platform_profile,
        speaker_bio_window_ms=speaker_bio_window_ms,
    )
    encoded = surface.makeImageSnapshot().encodeToData(skia.kPNG, 100)
    if encoded is None:
        raise TikTokSubtitleError(f"Skia PNG encode failed for {output_png}")
    output_png.parent.mkdir(parents=True, exist_ok=True)
    output_png.write_bytes(bytes(encoded))
    return output_png


@dataclass(frozen=True, slots=True)
class OverlayBandMetadata:
    """Vertical active-band metadata for compositing cropped Skia overlays via ``overlay=0:y``."""

    canvas_width: int
    canvas_height: int
    band_y_offset_px: int
    band_height_px: int
    cropped: bool

    def __post_init__(self) -> None:
        for name, val, lo in (
            ("canvas_width", self.canvas_width, 1),
            ("canvas_height", self.canvas_height, 1),
            ("band_y_offset_px", self.band_y_offset_px, 0),
            ("band_height_px", self.band_height_px, 1),
        ):
            if isinstance(val, bool) or not isinstance(val, int) or val < lo:
                raise ValueError(f"{name} must be an int >= {lo}, got {val!r}")
        if self.band_y_offset_px + self.band_height_px > self.canvas_height:
            raise ValueError(
                f"band [{self.band_y_offset_px}, "
                f"{self.band_y_offset_px + self.band_height_px}) exceeds "
                f"canvas_height={self.canvas_height}"
            )

    @property
    def overlay_y_offset_px(self) -> int:
        return self.band_y_offset_px

    def to_dict(self) -> dict[str, Any]:
        return {
            "canvas_width": self.canvas_width,
            "canvas_height": self.canvas_height,
            "overlay_y_offset_px": self.band_y_offset_px,
            "band_y_offset_px": self.band_y_offset_px,
            "band_height_px": self.band_height_px,
            "cropped": self.cropped,
        }


def overlay_band_metadata_path(overlay_path: Path) -> Path:
    """Return the sibling JSON sidecar path storing active-band metadata for ``overlay_path``."""
    return overlay_path.with_name(f"{overlay_path.name}.band.json")


def read_overlay_band_metadata(overlay_path: Path) -> OverlayBandMetadata | None:
    """Read and validate the active-band sidecar metadata for ``overlay_path`` if present."""
    meta_path = overlay_band_metadata_path(overlay_path)
    if not meta_path.is_file():
        return None
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("sidecar root must be a JSON object")
        for key in ("canvas_width", "canvas_height", "overlay_y_offset_px", "band_height_px"):
            val = raw.get(key)
            if type(val) is not int:
                raise ValueError(f"{key} must be an integer, got {val!r}")
        raw_cropped = raw.get("cropped")
        if type(raw_cropped) is not bool:
            raise ValueError(f"cropped must be a boolean, got {raw_cropped!r}")
        return OverlayBandMetadata(
            canvas_width=raw["canvas_width"],
            canvas_height=raw["canvas_height"],
            band_y_offset_px=raw["overlay_y_offset_px"],
            band_height_px=raw["band_height_px"],
            cropped=raw_cropped,
        )
    except Exception as exc:
        raise TikTokSubtitleError(
            f"Invalid overlay band metadata sidecar {meta_path}: {exc}"
        ) from exc


def compute_active_overlay_y_band(
    bands: Sequence[tuple[int, int]],
    *,
    canvas_height: int,
    pad_px: int = 0,
    align_even: bool = True,
) -> tuple[int, int]:
    """Compute the clamped ``(y_top, y_bottom)`` active vertical pixel strip for Skia overlays.

    Returns ``(0, canvas_height)`` when ``bands`` has no non-empty intervals so FFmpeg always
    receives a valid frame height. When ``align_even=True`` (default), expands to even pixel
    boundaries so both ``y_top`` and strip height ``y_bottom - y_top`` are even.
    """
    if isinstance(canvas_height, bool) or not isinstance(canvas_height, int) or canvas_height <= 0:
        raise ValueError(f"canvas_height must be an int > 0, got {canvas_height!r}")
    if isinstance(pad_px, bool) or not isinstance(pad_px, int) or pad_px < 0:
        raise ValueError(f"pad_px must be an int >= 0, got {pad_px!r}")

    valid = [
        (max(0, min(canvas_height, int(y0))), max(0, min(canvas_height, int(y1))))
        for y0, y1 in bands
        if y1 > y0
    ]
    valid = [(y0, y1) for y0, y1 in valid if y1 > y0]
    if not valid:
        return (0, canvas_height)

    y0 = max(0, min(b0 for b0, _ in valid) - pad_px)
    y1 = min(canvas_height, max(b1 for _, b1 in valid) + pad_px)
    if align_even and canvas_height >= 2:
        max_even = canvas_height - (canvas_height % 2)
        y0 = min(y0 - (y0 % 2), max_even - 2)
        y1 = min(max_even, y1 + (y1 % 2))
        if (y1 - y0) < 2:
            if y0 + 2 <= max_even:
                y1 = y0 + 2
            else:
                y0 = max(0, max_even - 2)
                y1 = max_even
    return (y0, y1)


def render_tiktok_overlay_video(
    chunks: Sequence[ViralCaptionChunk],
    *,
    duration_ms: int,
    output_mov_or_mkv: Path,
    font_path: Path,
    hook_title_ckb: str | None = None,
    visual_interrupts: Sequence[tuple[int, int, str, str]] = (),
    style_preset: ClientStylePreset | str | None = None,
    speaker_bio: tuple[str, str | None] | None = None,
    end_card: tuple[str, str | None, str | None] | None = None,
    fps: float = 25.0,
    width: int = 1080,
    height: int = 1920,
    y_center_px: int | None = None,
    hook_y_top_px: float = 250.0,
    split_screen_windows_ms: Sequence[tuple[int, int]] = (),
    protected_boxes_ms: Sequence[tuple[int, int, int, int]] = (),
    face_boxes_ms: Sequence[tuple[int, int, int, int]] = (),
    extra_avoid_boxes_ms: Sequence[tuple[int, int, int, int]] = (),
    ffmpeg: Path | None = None,
    platform_profile: PlatformProfile = "reels",
    crop_to_active_band: bool = False,
    resolved_caption_bboxes_out: list[tuple[int, int, int, int]] | None = None,
    speaker_bio_window_ms: tuple[int, int] | None | _UnsetType = _UNSET,
) -> Path:
    """Pipe a 1080×1920 transparent-alpha Skia+HarfBuzz subtitle stream into FFmpeg."""
    if duration_ms <= 0 or fps <= 0.0 or not math.isfinite(fps) or width <= 0 or height <= 0:
        raise ValueError("duration_ms, fps, width, and height must be finite and > 0")
    eff_y_center = (
        int(y_center_px)
        if y_center_px is not None
        else _platform_default_y_center_px(platform_profile, height)
    )
    if not 0 < eff_y_center < height:
        raise ValueError(f"y_center_px={eff_y_center} must lie inside 1..{height - 1}")
    y_center_px = eff_y_center
    preset = resolve_client_style_preset(style_preset)
    norm_interrupts = _normalize_visual_interrupts(visual_interrupts)
    norm_bio = _normalize_speaker_bio(speaker_bio)
    norm_end_card = _normalize_end_card(end_card)
    codec_map = {
        ".mov": ["-c:v", "qtrle", "-pix_fmt", "argb"],
        ".mkv": ["-c:v", "png", "-pix_fmt", "rgba"],
    }
    codec_args = codec_map.get(output_mov_or_mkv.suffix.lower())
    if codec_args is None:
        raise ValueError(
            f"transparent overlay output must end in .mov or .mkv, got {output_mov_or_mkv}"
        )
    ffmpeg_bin = ffmpeg if ffmpeg is not None else find_ffmpeg()
    if ffmpeg_bin is None or not ffmpeg_bin.is_file():
        raise TikTokSubtitleError("ffmpeg binary not found for render_tiktok_overlay_video")

    shaper = _SkiaHarfBuzzShaper(font_path)
    skia = shaper.skia

    hook = (
        shaper.layout_hook_title(hook_title_ckb, width=width, y_top_px=hook_y_top_px)
        if hook_title_ckb and hook_title_ckb.strip()
        else None
    )
    interrupt_layouts = [
        shaper.layout_visual_interrupt(
            s,
            e,
            txt,
            pos,
            width=width,
            height=height,
            y_center_px=y_center_px,
            preset=preset,
            platform_profile=platform_profile,
        )
        for s, e, txt, pos in norm_interrupts
    ]
    hook_pad = int(round(36 * (height / 1920.0)))
    hook_box: tuple[int, int, int, int] | None = None
    if hook is not None:
        h_end = min(HOOK_DURATION_MS, duration_ms) if duration_ms is not None else HOOK_DURATION_MS
        if h_end > 0:
            h_top = max(0, int(math.floor(hook.box_top)))
            h_bot = min(height, int(math.ceil(hook.box_bottom)) + hook_pad)
            hook_box = (0, h_end, h_top, h_bot)
    card_avoid_boxes: list[tuple[int, int, int, int]] = [
        (
            int(iv.start_ms),
            int(iv.end_ms),
            max(0, int(math.floor(iv.box_top)) - 12),
            min(height, int(math.ceil(iv.box_bottom)) + 12),
        )
        for iv in interrupt_layouts
        if iv.end_ms > iv.start_ms
    ]
    cap_half = int(round(115 * (height / 1920.0)))
    hook_collides_default = (
        hook_box is not None
        and min(y_center_px + cap_half, hook_box[3]) - max(y_center_px - cap_half, hook_box[2]) > 0
    )
    if protected_boxes_ms or hook_collides_default or card_avoid_boxes or extra_avoid_boxes_ms:
        from hawedit.visual_saliency import resolve_chunk_safe_y_centers

        eff_protected = (
            (*protected_boxes_ms, hook_box)
            if (hook_collides_default and hook_box is not None)
            else protected_boxes_ms
        )
        avoid_boxes: list[tuple[int, int, int, int]] = [
            *face_boxes_ms,
            *card_avoid_boxes,
            *extra_avoid_boxes_ms,
        ]
        if hook_box is not None and not hook_collides_default:
            avoid_boxes.append(hook_box)
        chunk_y_centers = resolve_chunk_safe_y_centers(
            chunks,
            y_center_px=y_center_px,
            height=height,
            duration_ms=duration_ms,
            has_end_card=norm_end_card is not None,
            split_screen_windows_ms=split_screen_windows_ms,
            protected_boxes_ms=eff_protected,
            avoid_boxes_ms=avoid_boxes,
            platform_profile=platform_profile,
        )
    else:
        chunk_y_centers = tuple(
            _resolve_chunk_y_center(
                c,
                y_center_px=y_center_px,
                height=height,
                duration_ms=duration_ms,
                has_end_card=norm_end_card is not None,
                split_screen_windows_ms=split_screen_windows_ms,
                face_boxes_ms=face_boxes_ms,
                platform_profile=platform_profile,
            )
            for c in chunks
        )

    layouts = [
        shaper.layout_chunk(c, width=width, y_center_px=chunk_y, platform_profile=platform_profile)
        for c, chunk_y in zip(chunks, chunk_y_centers, strict=True)
    ]
    if resolved_caption_bboxes_out is not None:
        resolved_caption_bboxes_out.clear()
        cap_half_px = max(32, int(round(65.0 * (height / 1920.0))))
        for c, chunk_y in zip(chunks, chunk_y_centers, strict=True):
            if c.end_ms > c.start_ms:
                resolved_caption_bboxes_out.append(
                    (
                        int(c.start_ms),
                        int(c.end_ms),
                        max(0, int(chunk_y) - cap_half_px),
                        min(height, int(chunk_y) + cap_half_px),
                    )
                )
    bio_win = (
        _resolve_bio_window_arg(speaker_bio_window_ms, duration_ms=duration_ms)
        if norm_bio is not None
        else None
    )
    bio_layout = (
        shaper.layout_speaker_bio(
            norm_bio[0],
            norm_bio[1],
            width=width,
            height=height,
            y_center_px=y_center_px,
            start_ms=bio_win[0],
            end_ms=bio_win[1],
        )
        if (norm_bio is not None and bio_win is not None)
        else None
    )
    end_card_layout = (
        shaper.layout_end_card(
            norm_end_card[0],
            norm_end_card[1],
            norm_end_card[2],
            start_ms=max(0, duration_ms - END_CARD_DURATION_MS),
            end_ms=duration_ms,
            width=width,
            height=height,
            y_center_px=y_center_px,
        )
        if norm_end_card is not None
        else None
    )
    surface = skia.Surface.MakeRaster(
        skia.ImageInfo.Make(
            width, height, skia.ColorType.kRGBA_8888_ColorType, skia.AlphaType.kPremul_AlphaType
        )
    )
    if surface is None:
        raise TikTokSubtitleError(f"Skia failed to allocate {width}x{height} surface")
    canvas = surface.getCanvas()

    cap_band = (
        (
            max(0, math.floor(min(x.pill_top for x in layouts) - 80)),
            min(height, math.ceil(max(x.pill_bottom for x in layouts) + 80)),
        )
        if layouts
        else None
    )
    hook_band = (
        (max(0, math.floor(hook.box_top - 64)), min(height, math.ceil(hook.box_bottom + 64)))
        if hook is not None
        else None
    )
    if crop_to_active_band:
        static_bands: list[tuple[int, int]] = []
        if cap_band is not None:
            static_bands.append(cap_band)
        if hook_band is not None:
            static_bands.append(hook_band)
        for it_lay in interrupt_layouts:
            static_bands.append(it_lay.dirty_band)
        if bio_layout is not None:
            static_bands.append(bio_layout.dirty_band)
        if end_card_layout is not None:
            static_bands.append(end_card_layout.dirty_band)
        band_y0, band_y1 = compute_active_overlay_y_band(static_bands, canvas_height=height)
    else:
        band_y0, band_y1 = 0, height
    pipe_height = band_y1 - band_y0

    row_bytes, total_frames = width * 4, max(1, math.ceil((duration_ms / 1000.0) * fps))
    frame_buf = bytearray(row_bytes * pipe_height)
    frame_view, blank = memoryview(frame_buf), bytes(row_bytes * pipe_height)
    band_infos: dict[int, Any] = {}
    output_mov_or_mkv.parent.mkdir(parents=True, exist_ok=True)
    stage_stem = output_mov_or_mkv.stem[:24]
    tmp_output = output_mov_or_mkv.with_name(
        f"{stage_stem}.{uuid.uuid4().hex[:8]}.tmp{output_mov_or_mkv.suffix}"
    )
    tmp_output.unlink(missing_ok=True)
    cmd = [
        str(ffmpeg_bin),
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgba",
        "-s",
        f"{width}x{pipe_height}",
        "-r",
        f"{fps:g}",
        "-i",
        "pipe:0",
        *codec_args,
        str(tmp_output),
    ]
    last_key: tuple[object, ...] | None = None
    last_payload: bytes | bytearray = blank
    dirty: list[tuple[int, int]] = []
    committed = False
    try:
        with tempfile.TemporaryFile(mode="w+b") as stderr_file:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=stderr_file
            )
            assert proc.stdin is not None
            try:
                for f_idx in range(total_frames):
                    t_ms = (f_idx * 1000.0) / fps
                    key = _frame_state_key(
                        layouts, hook, interrupt_layouts, bio_layout, end_card_layout, t_ms, preset
                    )
                    if key != last_key:
                        if key == (None, None, None, None, None):
                            last_payload = blank
                        else:
                            for y0, y1 in dirty:
                                ry0 = y0 - band_y0
                                ry1 = y1 - band_y0
                                frame_buf[ry0 * row_bytes : ry1 * row_bytes] = blank[
                                    : (ry1 - ry0) * row_bytes
                                ]
                            canvas.clear(0)
                            bands: list[tuple[int, int]] = []
                            if hook is not None and 0.0 <= t_ms < HOOK_DURATION_MS:
                                _draw_hook_title(skia, canvas, hook, t_ms, preset)
                                if hook_band is not None and hook_band[1] > hook_band[0]:
                                    bands.append(hook_band)
                            for i_idx in _active_interrupt_indices(interrupt_layouts, t_ms):
                                it_lay = interrupt_layouts[i_idx]
                                _draw_visual_interrupt(skia, canvas, it_lay, t_ms, preset)
                                if it_lay.dirty_band[1] > it_lay.dirty_band[0]:
                                    bands.append(it_lay.dirty_band)
                            if (
                                bio_layout is not None
                                and bio_layout.start_ms <= t_ms < bio_layout.end_ms
                            ):
                                _draw_speaker_bio(skia, canvas, bio_layout, t_ms, preset)
                                if bio_layout.dirty_band[1] > bio_layout.dirty_band[0]:
                                    bands.append(bio_layout.dirty_band)
                            if (
                                end_card_layout is not None
                                and end_card_layout.start_ms <= t_ms < end_card_layout.end_ms
                            ):
                                _draw_end_card(skia, canvas, end_card_layout, t_ms, preset)
                                if end_card_layout.dirty_band[1] > end_card_layout.dirty_band[0]:
                                    bands.append(end_card_layout.dirty_band)
                            if (c_idx := _active_chunk_idx(layouts, t_ms)) is not None:
                                _draw_caption_chunk(skia, canvas, layouts[c_idx], t_ms, preset)
                                if cap_band is not None and cap_band[1] > cap_band[0]:
                                    bands.append(cap_band)
                            merged: list[tuple[int, int]] = []
                            for y0, y1 in sorted(bands):
                                if merged and y0 <= merged[-1][1]:
                                    merged[-1] = (merged[-1][0], max(merged[-1][1], y1))
                                else:
                                    merged.append((y0, y1))
                            clipped_merged: list[tuple[int, int]] = []
                            for y0, y1 in merged:
                                cy0 = max(band_y0, y0)
                                cy1 = min(band_y1, y1)
                                if cy1 <= cy0:
                                    continue
                                h = cy1 - cy0
                                ry0 = cy0 - band_y0
                                ry1 = cy1 - band_y0
                                info = band_infos.setdefault(
                                    h,
                                    skia.ImageInfo.Make(
                                        width,
                                        h,
                                        skia.ColorType.kRGBA_8888_ColorType,
                                        skia.AlphaType.kUnpremul_AlphaType,
                                    ),
                                )
                                if not surface.readPixels(
                                    info,
                                    frame_view[ry0 * row_bytes : ry1 * row_bytes],
                                    row_bytes,
                                    0,
                                    cy0,
                                ):
                                    raise TikTokSubtitleError(
                                        f"Skia readPixels failed at frame {f_idx}"
                                    )
                                clipped_merged.append((cy0, cy1))
                            dirty, last_payload = clipped_merged, frame_buf
                        last_key = key
                    try:
                        proc.stdin.write(last_payload)
                    except (BrokenPipeError, OSError) as exc:
                        try:
                            proc.wait(timeout=10.0)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=5.0)
                        stderr_file.seek(0)
                        err_text = stderr_file.read(8192).decode("utf-8", errors="replace").strip()
                        raise TikTokSubtitleError(
                            f"FFmpeg overlay pipe closed early: {err_text or exc}"
                        ) from exc
                proc.stdin.close()
                encode_timeout_s = max(120.0, (duration_ms / 1000.0) * 4.0)
                rc = proc.wait(timeout=encode_timeout_s)
                stderr_file.seek(0)
                stderr = stderr_file.read(8192).decode("utf-8", errors="replace").strip()
                if rc != 0:
                    raise TikTokSubtitleError(f"FFmpeg overlay encode failed: {stderr}")
            except BaseException:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=10.0)
                raise
        if not tmp_output.is_file() or tmp_output.stat().st_size == 0:
            raise TikTokSubtitleError(f"FFmpeg produced empty overlay: {output_mov_or_mkv}")
        meta_path = overlay_band_metadata_path(output_mov_or_mkv)
        tmp_meta: Path | None = None
        if crop_to_active_band:
            band_meta = OverlayBandMetadata(
                canvas_width=width,
                canvas_height=height,
                band_y_offset_px=band_y0,
                band_height_px=pipe_height,
                cropped=True,
            )
            tmp_meta = meta_path.with_name(f"{meta_path.name}.{uuid.uuid4().hex[:8]}.tmp")
            try:
                tmp_meta.write_text(
                    json.dumps(band_meta.to_dict(), indent=2) + "\n", encoding="utf-8"
                )
            except BaseException:
                tmp_meta.unlink(missing_ok=True)
                raise
        try:
            tmp_output.replace(output_mov_or_mkv)
            if tmp_meta is not None:
                tmp_meta.replace(meta_path)
            else:
                meta_path.unlink(missing_ok=True)
        except BaseException:
            if tmp_meta is not None:
                tmp_meta.unlink(missing_ok=True)
            raise
        committed = True
    finally:
        if not committed:
            tmp_output.unlink(missing_ok=True)
    return output_mov_or_mkv


def _ass_ts(ms: int) -> str:
    sec, cs = divmod(max(0, ms) // 10, 100)
    minutes, sec = divmod(sec, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{sec:02d}.{cs:02d}"


def _esc_ass(text: str) -> str:
    return _escape_ass_text(text)


def build_viral_tiktok_ass(
    chunks: Sequence[ViralCaptionChunk],
    *,
    clip_in_ms: int = 0,
    clip_duration_ms: int | None = None,
    font_name: str = DEFAULT_CAPTION_FONT,
    font_size: int = 114,
    play_res_x: int = 1080,
    play_res_y: int = 1920,
    margin_v: int | None = None,
    hook_title_ckb: str | None = None,
    hook_y_top_px: float = 210.0,
    split_screen_windows_ms: Sequence[tuple[int, int]] = (),
    protected_boxes_ms: Sequence[tuple[int, int, int, int]] = (),
    face_boxes_ms: Sequence[tuple[int, int, int, int]] = (),
    extra_avoid_boxes_ms: Sequence[tuple[int, int, int, int]] = (),
    visual_interrupts: Sequence[tuple[int, int, str, str]] = (),
    style_preset: ClientStylePreset | str | None = None,
    speaker_bio: tuple[str, str | None] | None = None,
    end_card: tuple[str, str | None, str | None] | None = None,
    platform_profile: PlatformProfile = "reels",
    resolved_caption_bboxes_out: list[tuple[int, int, int, int]] | None = None,
    speaker_bio_window_ms: tuple[int, int] | None | _UnsetType = _UNSET,
) -> str:
    """Zero-dependency ``libass`` viral TikTok subtitle fallback (0.00 px ghosting)."""
    if clip_in_ms < 0:
        raise ValueError(f"clip_in_ms must be >= 0, got {clip_in_ms}")
    if clip_duration_ms is not None and clip_duration_ms <= 0:
        raise ValueError(f"clip_duration_ms must be > 0, got {clip_duration_ms}")
    if not _is_valid_font_name(font_name):
        raise ValueError(f"Invalid ASS font_name: {font_name!r}")
    if isinstance(play_res_x, bool) or not isinstance(play_res_x, int) or play_res_x <= 0:
        raise ValueError(f"play_res_x must be > 0, got {play_res_x!r}")
    if isinstance(play_res_y, bool) or not isinstance(play_res_y, int) or play_res_y <= 0:
        raise ValueError(f"play_res_y must be > 0, got {play_res_y!r}")
    if font_size <= 0:
        raise ValueError(f"font_size must be > 0, got {font_size}")
    if not math.isfinite(hook_y_top_px) or not 0 <= hook_y_top_px < play_res_y:
        raise ValueError("Hook top must lie within the output frame")
    eff_margin_v = (
        int(margin_v)
        if margin_v is not None
        else _platform_default_ass_margin_v(platform_profile, play_res_y)
    )
    margin_v = eff_margin_v
    preset = resolve_client_style_preset(style_preset)
    norm_interrupts = _normalize_visual_interrupts(visual_interrupts)
    norm_bio = _normalize_speaker_bio(speaker_bio)
    norm_end_card = _normalize_end_card(end_card)

    active_bgr = _hex_to_ass_bgr(preset.accent_hex)
    power_bgr = _hex_to_ass_bgr(preset.power_pill_hex)
    white = _hex_to_ass_bgr(preset.inactive_text_hex)
    outline = _hex_to_ass_bgr(preset.inactive_outline_hex)
    hook_bgr = _hex_to_ass_bgr(preset.hook_border_hex)
    int_top_bgr = _hex_to_ass_bgr(preset.interrupt_top_border_hex)
    int_chest_bgr = _hex_to_ass_bgr(preset.interrupt_chest_border_hex)

    def clamp(ms: int) -> int:
        v = max(0, ms - clip_in_ms)
        return min(v, clip_duration_ms) if clip_duration_ms is not None else v

    ec_total: int | None = None
    ec_start: int | None = None
    if norm_end_card is not None:
        ec_total = (
            clip_duration_ms
            if clip_duration_ms is not None
            else max((clamp(c.end_ms) for c in chunks), default=END_CARD_DURATION_MS)
        )
        ec_start = max(0, ec_total - END_CARD_DURATION_MS)

    def _split_sub_spans_for(start_ms: int, end_ms: int) -> list[tuple[int, int]]:
        if not split_screen_windows_ms:
            return []
        mid = (start_ms + end_ms) // 2
        if ec_start is not None and mid >= ec_start:
            return []
        return _matching_split_sub_spans(start_ms, end_ms, split_screen_windows_ms)

    def _in_split(start_ms: int, end_ms: int) -> bool:
        return bool(_split_sub_spans_for(start_ms, end_ms))

    def _rtl_mark_for(text: str) -> str:
        return RTL_MARK if _has_rtl(text) else ""

    ass_scale_w = min(1.0, float(play_res_x) / 1080.0)
    ass_top_px_f, ass_right_px_f = _platform_card_ui_limits_px(
        platform_profile, width=play_res_x, height=play_res_y
    )
    ass_margin_l = max(16, int(round(64.0 * ass_scale_w)))
    ass_right_safe = min(
        float(play_res_x) - float(ass_margin_l),
        ass_right_px_f - 24.0 * ass_scale_w,
    )
    ass_margin_r = max(ass_margin_l, int(round(float(play_res_x) - ass_right_safe)))
    ass_center_x = int(round((float(ass_margin_l) + ass_right_safe) * 0.5))
    bio_win = (
        _resolve_bio_window_arg(speaker_bio_window_ms, duration_ms=clip_duration_ms)
        if norm_bio is not None
        else None
    )

    hook_end_for_pos = (
        min(HOOK_DURATION_MS, clip_duration_ms)
        if clip_duration_ms is not None
        else HOOK_DURATION_MS
    )
    effective_hook_margin = (
        min(round(hook_y_top_px), 56)
        if hook_end_for_pos > 0
        and _in_split(0, hook_end_for_pos)
        and hook_y_top_px < play_res_y * 0.45
        else round(hook_y_top_px)
    )
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {play_res_x}",
        f"PlayResY: {play_res_y}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,{font_name},{font_size},{white},{active_bgr},{outline},&H80000000,"
        f"-1,0,0,0,100,100,0,0,1,7.5,3.0,2,{ass_margin_l},{ass_margin_r},{margin_v},"
        f"{ASS_ENCODING_AUTO}",
        f"Style: HookTitle,{font_name},84,{hook_bgr},{hook_bgr},{outline},&HB40F0B0B,"
        f"-1,0,0,0,100,100,0,0,3,18.0,0.0,8,70,70,{effective_hook_margin},{ASS_ENCODING_AUTO}",
        f"Style: InterruptTop,{font_name},56,{white},{int_top_bgr},&H231C120F,&H231C120F,"
        f"-1,0,0,0,100,100,0,0,3,16.0,0.0,8,70,70,175,{ASS_ENCODING_AUTO}",
        f"Style: InterruptChest,{font_name},56,{white},{int_chest_bgr},&H231C120F,&H231C120F,"
        f"-1,0,0,0,100,100,0,0,3,16.0,0.0,2,70,70,750,{ASS_ENCODING_AUTO}",
    ]
    if norm_bio is not None and bio_win is not None:
        lines.append(
            f"Style: SpeakerBio,{font_name},64,{white},{active_bgr},&H2018120E,&H2018120E,"
            f"-1,0,0,0,100,100,0,0,3,16.0,0.0,3,90,136,240,{ASS_ENCODING_AUTO}"
        )
    if norm_end_card is not None:
        lines.append(
            f"Style: EndCard,{font_name},52,{white},{active_bgr},&H1418120E,&H1418120E,"
            f"-1,0,0,0,100,100,0,0,3,22.0,0.0,5,90,90,120,{ASS_ENCODING_AUTO}"
        )
    lines.extend(
        [
            "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        ]
    )
    if hook_title_ckb and hook_title_ckb.strip():
        h_end = (
            min(HOOK_DURATION_MS, clip_duration_ms)
            if clip_duration_ms is not None
            else HOOK_DURATION_MS
        )
        if h_end > 0:
            body = r"\N".join(
                f"{_rtl_mark_for(t)}{_esc_ass(t)}"
                for t in _balance_hook_lines(hook_title_ckb.strip().split())
            )
            anim = (
                r"{\fscx86\fscy86\t(0,75,\fscx105\fscy105)\t(75,150,\fscx100\fscy100)\fad(40,220)}"
            )
            lines.append(
                f"Dialogue: 1,{_ass_ts(0)},{_ass_ts(h_end)},HookTitle,,0,0,0,,{anim}{body}"
            )

    omit_bullet = font_name.strip().lower() == "noto naskh arabic"
    int_anim = r"{\fscx86\fscy86\t(0,70,\fscx104\fscy104)\t(70,140,\fscx100\fscy100)\fad(40,200)}"
    for i_start, i_end, i_text, i_pos in norm_interrupts:
        s_ms = max(VISUAL_INTERRUPT_MIN_START_MS, clamp(i_start))
        e_ms = clamp(i_end)
        if e_ms <= s_ms:
            continue
        style_name = (
            "InterruptTop" if i_pos in ("top", "upper_left", "upper_right") else "InterruptChest"
        )
        int_accent = int_top_bgr if i_pos in ("top", "upper_left", "upper_right") else int_chest_bgr
        card = _parse_visual_interrupt_card(i_text)
        body_lines = tuple(
            cleaned
            for line in card.body_lines
            if (cleaned := (line.removeprefix("• ").strip() if omit_bullet else line))
        )
        if card.hero is None and not body_lines:
            continue
        if card.hero is not None:
            ass_parts = [rf"{{\c{int_accent}&}}{_rtl_mark_for(card.hero)}{_esc_ass(card.hero)}"]
            ass_parts.extend(
                rf"{{\c{white}&}}{_rtl_mark_for(line)}{_esc_ass(line)}" for line in body_lines
            )
            i_body = r"\N".join(ass_parts)
        else:
            i_body = r"\N".join(f"{_rtl_mark_for(line)}{_esc_ass(line)}" for line in body_lines)
        lines.append(
            f"Dialogue: 2,{_ass_ts(s_ms)},{_ass_ts(e_ms)},{style_name},,0,0,0,,{int_anim}{i_body}"
        )

    if norm_bio is not None and bio_win is not None:
        bio_start, bio_end = bio_win
        if bio_end > bio_start:
            b_name, b_role = norm_bio
            bio_parts = [f"{_rtl_mark_for(b_name)}{_esc_ass(b_name)}"]
            if b_role is not None:
                bio_parts.append(
                    rf"{{\fs46\c{active_bgr}&}}{_rtl_mark_for(b_role)}{_esc_ass(b_role)}"
                )
            bio_anim = (
                r"{\fscx88\fscy88\t(0,80,\fscx103\fscy103)\t(80,160,\fscx100\fscy100)\fad(60,260)}"
            )
            lines.append(
                f"Dialogue: 3,{_ass_ts(bio_start)},{_ass_ts(bio_end)},SpeakerBio,,0,0,0,,"
                f"{bio_anim}" + r"\N".join(bio_parts)
            )

    if (
        norm_end_card is not None
        and ec_total is not None
        and ec_start is not None
        and ec_total > ec_start
    ):
        ec_title, ec_sub, ec_handle = norm_end_card
        ec_parts = [
            f"{_rtl_mark_for(t)}{_esc_ass(t)}"
            for t in _balance_hook_lines(ec_title.split(), max_single_line_chars=22)
        ]
        if ec_sub is not None:
            ec_parts.append(rf"{{\fs34}}{_rtl_mark_for(ec_sub)}{_esc_ass(ec_sub)}")
        if ec_handle is not None:
            ec_parts.append(rf"{{\fs38\c{active_bgr}&}}{_esc_ass(ec_handle)}")
        ec_anim = r"{\fscx88\fscy88\t(0,90,\fscx103\fscy103)\t(90,180,\fscx100\fscy100)\fad(140,0)}"
        lines.append(
            f"Dialogue: 4,{_ass_ts(ec_start)},{_ass_ts(ec_total)},EndCard,,0,0,0,,"
            f"{ec_anim}" + r"\N".join(ec_parts)
        )

    solo_anim = r"\fscx84\fscy84\t(0,65,\fscx108\fscy108)\t(65,130,\fscx100\fscy100)"
    multi_anim = r"\fscx88\fscy88\t(0,65,\fscx106\fscy106)\t(65,130,\fscx100\fscy100)"
    default_ass_y = max(1, play_res_y - margin_v)
    ass_top_px = int(round(ass_top_px_f))
    ass_bot_px = int(round(_platform_bottom_chrome_norm(platform_profile) * float(play_res_y)))

    @dataclass(frozen=True, slots=True)
    class _ClampedChunkSpan:
        start_ms: int
        end_ms: int

    active_chunks = [
        (chunk, c_start, c_end)
        for chunk in chunks
        if (c_end := clamp(chunk.end_ms)) > (c_start := clamp(chunk.start_ms))
    ]
    hook_box_ass: tuple[int, int, int, int] | None = None
    if hook_title_ckb and hook_title_ckb.strip():
        h_end_ass = (
            min(HOOK_DURATION_MS, clip_duration_ms)
            if clip_duration_ms is not None
            else HOOK_DURATION_MS
        )
        if h_end_ass > 0:
            h_top_ass = max(0, int(effective_hook_margin))
            h_bot_ass = min(play_res_y, h_top_ass + int(round(180 * (play_res_y / 1920.0))))
            hook_box_ass = (0, h_end_ass, h_top_ass, h_bot_ass)
    ass_cap_half = int(round(115 * (play_res_y / 1920.0)))
    hook_collides_ass = (
        hook_box_ass is not None
        and min(default_ass_y + ass_cap_half, hook_box_ass[3])
        - max(default_ass_y - ass_cap_half, hook_box_ass[2])
        > 0
    )
    chunk_safe_ys: tuple[int, ...] = ()
    if (protected_boxes_ms or hook_collides_ass or extra_avoid_boxes_ms) and active_chunks:
        from hawedit.visual_saliency import resolve_chunk_safe_y_centers

        clamped_spans = tuple(
            _ClampedChunkSpan(start_ms=c_start, end_ms=c_end) for _, c_start, c_end in active_chunks
        )
        eff_ass_protected = (
            (*protected_boxes_ms, hook_box_ass)
            if (hook_collides_ass and hook_box_ass is not None)
            else protected_boxes_ms
        )
        ass_avoid: list[tuple[int, int, int, int]] = [
            *face_boxes_ms,
            *extra_avoid_boxes_ms,
        ]
        if hook_box_ass is not None and not hook_collides_ass:
            ass_avoid.append(hook_box_ass)
        chunk_safe_ys = resolve_chunk_safe_y_centers(
            clamped_spans,
            y_center_px=default_ass_y,
            height=play_res_y,
            duration_ms=clip_duration_ms,
            has_end_card=norm_end_card is not None,
            split_screen_windows_ms=split_screen_windows_ms,
            protected_boxes_ms=eff_ass_protected,
            avoid_boxes_ms=ass_avoid,
            platform_profile=platform_profile,
        )

    if resolved_caption_bboxes_out is not None:
        resolved_caption_bboxes_out.clear()
    ass_half_h = max(32, int(round(65.0 * (play_res_y / 1920.0))))
    for c_idx, (chunk, c_start, c_end) in enumerate(active_chunks):
        split_sub_spans = _split_sub_spans_for(c_start, c_end)
        if split_sub_spans:
            if c_idx < len(chunk_safe_ys):
                split_y = chunk_safe_ys[c_idx]
            else:
                split_obs = [
                    (int(ft), int(fb))
                    for fs, fe, ft, fb in face_boxes_ms
                    if fb > ft
                    and any(fe > sub_s and fs < sub_e for sub_s, sub_e in split_sub_spans)
                ]
                if hook_box_ass is not None and any(
                    hook_box_ass[1] > sub_s and hook_box_ass[0] < sub_e
                    for sub_s, sub_e in split_sub_spans
                ):
                    split_obs.append((hook_box_ass[2], hook_box_ass[3]))
                split_y = resolve_split_screen_caption_y(
                    height=play_res_y,
                    obstacles=split_obs,
                    platform_top_px=ass_top_px,
                    platform_bot_px=ass_bot_px,
                )
            resolved_cy = split_y
            pos_tag = rf"\an5\pos({ass_center_x},{split_y})"
        elif c_idx < len(chunk_safe_ys) and chunk_safe_ys[c_idx] != default_ass_y:
            resolved_cy = chunk_safe_ys[c_idx]
            pos_tag = rf"\an5\pos({ass_center_x},{chunk_safe_ys[c_idx]})"
        else:
            resolved_cy = default_ass_y
            pos_tag = ""
        if resolved_caption_bboxes_out is not None and c_end > c_start:
            resolved_caption_bboxes_out.append(
                (
                    int(c_start),
                    int(c_end),
                    max(0, int(resolved_cy) - ass_half_h),
                    min(play_res_y, int(resolved_cy) + ass_half_h),
                )
            )
        if len(chunk.words) == 1:
            w = chunk.words[0]
            accent = (
                power_bgr
                if w.is_power_word
                else (_hex_to_ass_bgr(chunk.accent_color) if chunk.accent_color else active_bgr)
            )
            lines.append(
                f"Dialogue: 0,{_ass_ts(c_start)},{_ass_ts(c_end)},Default,,0,0,0,,"
                f"{{{pos_tag}{solo_anim}\\c{accent}&}}{_rtl_mark_for(w.text)}{_esc_ass(w.text)}"
            )
            continue
        chunk_rtl_mark = RTL_MARK if any(_has_rtl(w.text) for w in chunk.words) else ""
        prev_s = c_start
        for idx, aw in enumerate(chunk.words):
            raw_s = c_start if idx == 0 else clamp(aw.start_ms)
            s_start = max(prev_s, min(c_end, raw_s))
            s_end = (
                max(s_start, min(c_end, clamp(chunk.words[idx + 1].start_ms)))
                if idx + 1 < len(chunk.words)
                else c_end
            )
            prev_s = s_end
            if s_end <= s_start:
                continue
            accent = (
                power_bgr
                if aw.is_power_word
                else (_hex_to_ass_bgr(chunk.accent_color) if chunk.accent_color else active_bgr)
            )
            parts = [
                rf"{{\c{accent if j == idx else white}&}}{_esc_ass(w.text)}"
                for j, w in enumerate(chunk.words)
            ]
            lead_tags = f"{pos_tag}{multi_anim}" if idx == 0 else pos_tag
            prefix = f"{{{lead_tags}}}" if lead_tags else ""
            body = f"{prefix}{chunk_rtl_mark}" + " ".join(parts)
            lines.append(f"Dialogue: 0,{_ass_ts(s_start)},{_ass_ts(s_end)},Default,,0,0,0,,{body}")
    return "\n".join(lines) + "\n"
