"""Language profiles and script-based auto-detection for multi-language editorial pipelines.

Centralizes Kurdish (Sorani/ckb), English (en), and Arabic (ar) editorial lexicons,
directionality flags, and curiosity-gap hook prompt directives so story planning, pruning,
editorial polish, and director critique can switch cleanly via ``language="ckb"|"en"|"ar"|"auto"``
while keeping Sorani Kurdish 100% aligned with ``hawedit.v8.ckb_lexicon``.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Literal

from hawedit.sentences import DANGLING_CONJUNCTIONS_CKB
from hawedit.silence import KURDISH_FILLER_TOKENS
from hawedit.transcripts import Word
from hawedit.v8.ckb_lexicon import (
    CKB_ECHO_CONVERSATIONAL_PREFIXES,
    CKB_SUBJECT_SKIP_FILLERS,
    CKB_WEAK_START_WORDS,
)

__all__ = [
    "LanguageProfile",
    "ResolvedLanguage",
    "SupportedLanguage",
    "default_social_hashtags",
    "detect_transcript_language",
    "get_language_profile",
]

SupportedLanguage = Literal["ckb", "en", "ar", "auto"]
ResolvedLanguage = Literal["ckb", "en", "ar"]

_LATIN_LETTER_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z]")
_ARABIC_SCRIPT_LETTER_RE: Final[re.Pattern[str]] = re.compile(
    r"[\u0621-\u064A\u0671-\u06D5\u0750-\u077F\u08A0-\u08FF]"
)
_SORANI_EXCLUSIVE_CHARS: Final[frozenset[str]] = frozenset("ەێۆڵڕگچپژڤک")
_ARABIC_DISTINCTIVE_CHARS: Final[frozenset[str]] = frozenset("ةثذضظكيىأإآ")
_TOKEN_STRIP_CHARS: Final[str] = " \t\n\r.,!?:;،؛؟۔…\"'«»()[]-–—"

_SORANI_MARKER_WORDS: Final[frozenset[str]] = frozenset(
    {
        "لە",
        "بە",
        "بۆ",
        "کە",
        "ئەم",
        "ئەو",
        "ئەوە",
        "بەڵام",
        "چونکە",
        "یانی",
        "یەعنی",
        "هەیە",
        "دەکات",
        "دەکەن",
        "ئێستا",
        "زۆر",
        "بۆچی",
        "چۆن",
    }
)
_ARABIC_MARKER_WORDS: Final[frozenset[str]] = frozenset(
    {
        "في",
        "من",
        "على",
        "إلى",
        "هذا",
        "هذه",
        "ذلك",
        "التي",
        "الذي",
        "أن",
        "إن",
        "كان",
        "لكن",
        "ولكن",
        "لأن",
        "يعني",
        "لماذا",
        "كيف",
    }
)


@dataclass(frozen=True, slots=True)
class LanguageProfile:
    """Immutable editorial language profile governing direction, lexicons, and hook prompts."""

    code: ResolvedLanguage
    is_rtl: bool
    requires_arabic_script: bool
    filler_tokens: frozenset[str]
    weak_start_tokens: frozenset[str]
    dangling_conjunctions: frozenset[str]
    echo_conversational_prefixes: tuple[str, ...]
    hook_instruction_block: str


_CKB_PROFILE: Final[LanguageProfile] = LanguageProfile(
    code="ckb",
    is_rtl=True,
    requires_arabic_script=True,
    filler_tokens=KURDISH_FILLER_TOKENS | CKB_SUBJECT_SKIP_FILLERS,
    weak_start_tokens=CKB_WEAK_START_WORDS,
    dangling_conjunctions=DANGLING_CONJUNCTIONS_CKB,
    echo_conversational_prefixes=CKB_ECHO_CONVERSATIONAL_PREFIXES,
    hook_instruction_block=(
        "Write a scroll-stopping, bold, GRAMMATICALLY COMPLETE 3 to 6 word Central Kurdish "
        "(Sorani, Arabic script) curiosity-gap title (<= 46 chars) capturing THIS clip's "
        "specific conflict, question, or core claim. Use authentic Sorani spelling and ezafe "
        "(ڕ، ڵ، ڤ، ێ، ۆ). NEVER echo the clip's opening words verbatim, NEVER start with "
        "conversational filler (`من مەبەستم`, `واتە`, `یانی`), and NEVER end on a dangling "
        "preposition or unclosed ezafe."
    ),
)

_EN_PROFILE: Final[LanguageProfile] = LanguageProfile(
    code="en",
    is_rtl=False,
    requires_arabic_script=False,
    filler_tokens=frozenset(
        {
            "um",
            "uh",
            "erm",
            "like",
            "you know",
            "basically",
            "actually",
            "literally",
            "i mean",
            "sort of",
            "kind of",
            "well",
            "right",
        }
    ),
    weak_start_tokens=frozenset(
        {
            "and",
            "but",
            "so",
            "or",
            "because",
            "that",
            "which",
            "who",
            "then",
            "also",
            "well",
            "um",
            "uh",
            "erm",
            "like",
            "basically",
            "actually",
            "yeah",
            "yes",
            "no",
            "in",
            "on",
            "of",
            "for",
            "to",
            "with",
            "from",
            "by",
            "about",
        }
    ),
    dangling_conjunctions=frozenset(
        {
            "and",
            "but",
            "or",
            "because",
            "so",
            "if",
            "that",
            "which",
            "when",
            "while",
            "although",
            "though",
            "unless",
            "until",
            "before",
            "after",
            "with",
            "for",
            "to",
            "in",
            "on",
            "of",
            "from",
            "by",
            "about",
        }
    ),
    echo_conversational_prefixes=(
        "i mean",
        "so basically",
        "basically",
        "you know",
        "well actually",
        "to be honest",
        "in other words",
        "what i mean is",
        "look",
    ),
    hook_instruction_block=(
        "Write a scroll-stopping, punchy, GRAMMATICALLY COMPLETE 3 to 7 word English "
        "curiosity-gap title (<= 52 chars) capturing THIS clip's core conflict, surprising "
        "claim, or high-stakes question. NEVER echo the opening spoken words verbatim, NEVER "
        "start with conversational filler (`I mean`, `So basically`, `You know`), and NEVER "
        "end on a dangling preposition or conjunction."
    ),
)

_AR_PROFILE: Final[LanguageProfile] = LanguageProfile(
    code="ar",
    is_rtl=True,
    requires_arabic_script=True,
    filler_tokens=frozenset(
        {
            "يعني",
            "يعنى",
            "آه",
            "أه",
            "إيه",
            "والله",
            "طيب",
            "بصراحة",
            "المهم",
            "حرفياً",
            "فعلياً",
            "أصلاً",
            "شوف",
            "اسمع",
        }
    ),
    weak_start_tokens=frozenset(
        {
            "و",
            "أو",
            "لكن",
            "ولكن",
            "لأن",
            "لأنه",
            "لأنها",
            "أن",
            "إن",
            "الذي",
            "التي",
            "هذا",
            "هذه",
            "ذلك",
            "تلك",
            "في",
            "من",
            "على",
            "إلى",
            "عن",
            "مع",
            "يعني",
            "طيب",
            "آه",
            "والله",
            "ثم",
            "بسبب",
        }
    ),
    dangling_conjunctions=frozenset(
        {
            "و",
            "أو",
            "لكن",
            "ولكن",
            "لأن",
            "أن",
            "إن",
            "الذي",
            "التي",
            "إذا",
            "لو",
            "في",
            "من",
            "على",
            "إلى",
            "عن",
            "مع",
            "حتى",
            "بينما",
            "عندما",
            "بسبب",
        }
    ),
    echo_conversational_prefixes=(
        "أنا قصدي",
        "قصدي",
        "يعني",
        "بصراحة",
        "طيب",
        "شوف",
        "المهم",
        "قبل ما",
    ),
    hook_instruction_block=(
        "Write a scroll-stopping, bold, GRAMMATICALLY COMPLETE 3 to 6 word Arabic (Arabic "
        "script) curiosity-gap title (<= 48 chars) capturing THIS clip's specific conflict, "
        "question, or core claim. NEVER echo the opening spoken words verbatim, NEVER start "
        "with conversational filler (`يعني`, `أنا قصدي`, `بصراحة`), and NEVER end on a "
        "dangling preposition or conjunction."
    ),
)

_PROFILES: Final[dict[str, LanguageProfile]] = {
    "ckb": _CKB_PROFILE,
    "ku": _CKB_PROFILE,
    "sorani": _CKB_PROFILE,
    "en": _EN_PROFILE,
    "eng": _EN_PROFILE,
    "english": _EN_PROFILE,
    "ar": _AR_PROFILE,
    "ara": _AR_PROFILE,
    "arabic": _AR_PROFILE,
    "auto": _CKB_PROFILE,
}


def get_language_profile(lang: str = "ckb") -> LanguageProfile:
    """Return the immutable ``LanguageProfile`` for ``lang`` (default ``'ckb'``).

    ``'auto'`` resolves to ``'ckb'`` when no transcript is provided; callers with a transcript
    should resolve ``'auto'`` first via ``detect_transcript_language(words)``.
    """
    if not isinstance(lang, str):
        raise ValueError(f"Unsupported language profile: {lang!r}")
    key = lang.strip().lower()
    profile = _PROFILES.get(key)
    if profile is None:
        raise ValueError(
            f"Unsupported language profile {lang!r}; expected one of 'ckb', 'en', 'ar', 'auto'"
        )
    return profile


def detect_transcript_language(words: Sequence[Word | str]) -> ResolvedLanguage:
    """Detect transcript language (``ckb``, ``en``, or ``ar``) via Unicode script & markers."""
    if not words:
        return "ckb"

    latin_chars = 0
    arabic_script_chars = 0
    sorani_chars = 0
    arabic_chars = 0
    sorani_word_hits = 0
    arabic_word_hits = 0

    for item in words:
        raw = item.w if isinstance(item, Word) else str(item)
        if not raw:
            continue
        # Fold Sorani Arabic-keyboard 'ه' + ZWNJ to U+06D5 ('ە') before scoring so unnormalized
        # Kurdish transcripts typed on Arabic keyboards are not misclassified as Arabic.
        folded = raw.replace("\u0647\u200c", "ە")
        latin_chars += len(_LATIN_LETTER_RE.findall(folded))
        arabic_script_chars += len(_ARABIC_SCRIPT_LETTER_RE.findall(folded))
        for ch in folded:
            if ch in _SORANI_EXCLUSIVE_CHARS:
                sorani_chars += 1
            elif ch in _ARABIC_DISTINCTIVE_CHARS:
                arabic_chars += 1
        for piece in folded.split():
            tok = piece.strip(_TOKEN_STRIP_CHARS)
            if not tok:
                continue
            if tok in _SORANI_MARKER_WORDS:
                sorani_word_hits += 1
            if tok in _ARABIC_MARKER_WORDS:
                arabic_word_hits += 1

    if latin_chars == 0 and arabic_script_chars == 0:
        return "ckb"
    if latin_chars > arabic_script_chars:
        return "en"

    # Arabic-script text: Sorani-exclusive letters (ە ێ ۆ ڵ ڕ گ چ پ ژ ڤ ک) decisively separate
    # Sorani Kurdish from Arabic even when Kurdish speech borrows occasional Arabic words.
    sorani_score = sorani_chars * 2 + sorani_word_hits * 3
    arabic_score = arabic_chars * 2 + arabic_word_hits * 3
    if arabic_score > sorani_score and sorani_chars == 0:
        return "ar"
    if arabic_score > sorani_score * 2 and sorani_word_hits == 0:
        return "ar"
    return "ckb"


def default_social_hashtags(language: str = "ckb") -> str:
    """Return default social post hashtags matching the clip's resolved language."""
    key = language.strip().lower() if isinstance(language, str) else "ckb"
    if key == "en":
        return "#podcast #reels #shorts"
    if key == "ar":
        return "#بودكاست #ريلز"
    return "#کوردی #پۆدکاست #ڕیلز"
