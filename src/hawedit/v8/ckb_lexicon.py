"""Single source of truth for topic-agnostic Sorani Kurdish (ckb) discourse lexicons.

Centralizes shared Kurdish discourse markers, meta-podcast indicators, emphasis/climax cues,
and weak phrase-edge function words used across story planning, cold-open selection, and
editorial insight extraction so fixes never drift across modules.
"""

from __future__ import annotations

from typing import Final

__all__ = [
    "CKB_BARE_VERB_PREFIXES",
    "CKB_CLIMAX_MARKERS",
    "CKB_ECHO_CONVERSATIONAL_PREFIXES",
    "CKB_INSIGHT_ANCHORS",
    "CKB_LAUGHTER_TOKENS",
    "CKB_META_PODCAST_MARKERS",
    "CKB_PRECEDING_DEMONSTRATIVE_PREPS",
    "CKB_PREPOSITION_INTROS",
    "CKB_STAT_MARKERS",
    "CKB_SUBJECT_SKIP_FILLERS",
    "CKB_TRAILING_DISCOURSE_RESTARTS",
    "CKB_WEAK_EDGE_WORDS",
    "CKB_WEAK_START_WORDS",
]

CKB_STAT_MARKERS: Final[frozenset[str]] = frozenset({"سەتا", "سەدا", "لەسەدا", "لەسەتا"})

CKB_META_PODCAST_MARKERS: Final[frozenset[str]] = frozenset(
    {"پۆدکاست", "پۆدکاستەکە", "پۆدکاستەکەش", "پۆدکاستە", "بەخێربێیت", "پرسیارم", "ئەڵقەی"}
)

# General Sorani Kurdish emphasis, stakes, thesis, and conclusion markers (topic-agnostic).
CKB_CLIMAX_MARKERS: Final[frozenset[str]] = frozenset(
    {
        "سەتا",
        "سەدا",
        "کارەساتە",
        "مەترسیدارە",
        "دەمارگیری",
        "خراپە",
        "هەڵەیە",
        "ڕاستی",
        "ڕاستە",
        "خیانەت",
        "خیانەتی",
        "غەدری",
        "قبووڵی",
        "قبوڵیشی",
        "نەکەین",
        "ناتوانێت",
        "نازانم",
        "گرینگە",
        "گرنگە",
        "پێویستە",
        "زەروور",
        "زەڕوور",
        "سەرەکی",
        "شوێنی",
        "بگرێتەوە",
        "گەورەترین",
        "باشترین",
        "خراپترین",
        "کێشەیە",
        "چارەسەر",
        "ئەنجام",
        "گۆڕانکاری",
        "فێرە",
        "فێر",
    }
)

# General Sorani Kurdish editorial insight-callout anchors (topic-agnostic across domains).
CKB_INSIGHT_ANCHORS: Final[frozenset[str]] = frozenset(
    {
        "گرینگە",
        "گرنگە",
        "پێویستییەکی",
        "پێویستیەکی",
        "پێویستە",
        "زەروور",
        "زەڕوور",
        "سەرەکی",
        "کێشەیە",
        "زانستی",
        "باشترین",
        "گەورەترین",
        "داهاتوو",
        "ئاگادار",
        "سەرکەوتن",
        "نهێنی",
        "ڕاستی",
        "پێشخستنی",
        "گۆڕانکاری",
        "چارەسەر",
        "هۆکار",
        "ئەنجام",
        "بڕیار",
        "مەترسیدارە",
        "کارەساتە",
        "جیاوازی",
        "ئەزموون",
        "پێوانە",
        "ستراتیژی",
        "ئامانج",
    }
)

# Function words / particles that should not begin or end a standalone Kurdish highlight phrase.
CKB_WEAK_EDGE_WORDS: Final[frozenset[str]] = frozenset(
    {
        "و",
        "کە",
        "لە",
        "بە",
        "بۆ",
        "یا",
        "یان",
        "ئەو",
        "ئەم",
        "ئەوەی",
        "ئەمە",
        "ئەوە",
        "ی",
        "هەم",
        "هەمیش",
        "وەکو",
        "وەک",
        "نەک",
        "دەبێ",
        "ئەبێ",
        "بڵێم",
        "ڕەنگە",
        "ئەگەر",
        "زۆر",
        "بەڵام",
        "چونکە",
        "لەناو",
        "لەسەر",
        "بەسەر",
        "ناو",
        "سەر",
        "هیچ",
        "دەتوانم",
        "ئەتوانێ",
        "دەتوانێت",
        "ئێستا",
        "دوای",
        "پێش",
        "لەگەڵ",
        "بێ",
    }
)

CKB_PREPOSITION_INTROS: Final[frozenset[str]] = frozenset(
    {"ناو", "لەناو", "لەسەر", "بەسەر", "بۆ", "بە", "لە", "بەهۆی"}
)

# Preceding demonstratives/prepositions that bind to the following token, so a cold open
# starting right after them slices a prepositional or demonstrative phrase mid-constituent.
CKB_PRECEDING_DEMONSTRATIVE_PREPS: Final[frozenset[str]] = frozenset(
    {
        "ئەم",
        "ئەو",
        "ئەوە",
        "بەهۆی",
        "بۆ",
        "لە",
        "بە",
        "لەم",
        "لەو",
        "بەم",
        "بەو",
        *CKB_PREPOSITION_INTROS,
    }
)

# Conversational clarification prefixes that make flat/echo hook banners.
CKB_ECHO_CONVERSATIONAL_PREFIXES: Final[tuple[str, ...]] = (
    "من مەبەستم",
    "مەبەستم",
    "واتە",
    "یانی",
    "یەعنی",
    "ئێ",
    "وەڵا",
    "وەڵڵا",
    "پێش ئەوەی",
)

CKB_LAUGHTER_TOKENS: Final[frozenset[str]] = frozenset(
    {"هاها", "هاهاها", "هاهاهاها", "هەهە", "هەهەهە", "هههه", "ههههه"}
)

# Weak discourse starters that should not open a standalone cold-open hook.
CKB_WEAK_START_WORDS: Final[frozenset[str]] = frozenset(
    {
        "ئەما",
        "ئەها",
        "ئێ",
        "ئا",
        "ئەم",
        "یانی",
        "یەعنی",
        "بۆیە",
        "چونکە",
        "کە",
        "و",
        "یان",
        "یا",
        "ئەوە",
        "ئەوەی",
        "ئەمە",
        "بەڵێ",
        "ئێستا",
        "ئینجا",
        "دوای",
        "پاشان",
        "کەواتە",
        "بەڵام",
        "بەس",
        "یاخود",
        "ئەگەر",
        "تا",
        "تاکو",
        "تاکوو",
        "هەتا",
        "هێشتا",
        "بەڕێ",
        "بەڕێی",
        "بۆنمە",
        "نموونە",
        "وەڵای",
        "وەڵڵای",
        "وەڵا",
        "بێ",
        "بێت",
        "بزانی",
        "بزانێ",
        "بکات",
        "بکا",
        "بکە",
        "بکەی",
        "لەوانەیە",
        "مەبەستم",
        *CKB_PREPOSITION_INTROS,
    }
)

# Bare Sorani verbal/auxiliary prefixes that cannot open a cold-open hook without a subject (D-399).
CKB_BARE_VERB_PREFIXES: Final[tuple[str, ...]] = ("دە", "ئە", "دابەش", "بەسەر", "نا")

# Discourse fillers ignored when checking whether a cold-open verb was detached from its subject.
CKB_SUBJECT_SKIP_FILLERS: Final[frozenset[str]] = frozenset(
    {"یانی", "یانى", "یەعنی", "یەعنى", "ئێ", "ئا", "ئە"}
)

# Discourse restarts and bound preverbs that never close a complete Sorani clause (D-399).
CKB_TRAILING_DISCOURSE_RESTARTS: Final[frozenset[str]] = frozenset({"جارێ", "لێ", "پێ", "تێ"})
