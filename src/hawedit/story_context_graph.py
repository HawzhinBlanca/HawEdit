"""Source-grounded story context-dependency graph and bounded beam assembler (vNext §3A).

Models canonical speech sentences as immutable nodes (Invariant #1: speech text is never
mutated), infers deterministic discourse dependency edges across Sorani Kurdish (`ckb`),
English (`en`), Arabic (`ar`), and Persian (`fa`), verifies semantic context closure
(catching reversal-of-meaning cuts, missing conditional premises, dropped attributions,
unresolved referents, and unauthorized cross-episode splices), and runs bounded beam
search with explicit `include_context_edges=False` ablation support.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import deque
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Any, Final, Literal

from hawedit.v8.ckb_lexicon import (
    CKB_CLIMAX_MARKERS,
    CKB_SUBJECT_SKIP_FILLERS,
    CKB_WEAK_EDGE_WORDS,
    CKB_WEAK_START_WORDS,
)

__all__ = [
    "ContextClosureReport",
    "ContextClosureViolation",
    "ContextDependencyEdge",
    "ContextEdgeKind",
    "DiscourseCueAnalysis",
    "StoryBeamCandidate",
    "StoryContextGraph",
    "StoryContextGraphError",
    "StorySentenceNode",
    "TokenInterval",
    "ViolationKind",
    "assemble_story_beam",
    "detect_discourse_cues",
    "temporal_context_id",
    "verify_context_closure",
]

ContextEdgeKind = Literal[
    "negation_qualifier",
    "conditional_premise",
    "attribution",
    "referent_antecedent",
    "setup_premise",
    "callback_payoff",
]

ViolationKind = Literal[
    "missing_negation_qualifier",
    "missing_conditional_premise",
    "missing_attribution",
    "unresolved_referent",
    "missing_setup_premise",
    "missing_callback_payoff",
    "unauthorized_episode",
    "missing_cross_episode_rights",
    "missing_temporal_distinction",
]

VALID_EDGE_KINDS: Final[frozenset[str]] = frozenset(
    {
        "negation_qualifier",
        "conditional_premise",
        "attribution",
        "referent_antecedent",
        "setup_premise",
        "callback_payoff",
    }
)

_EDGE_KIND_TO_VIOLATION: Final[dict[ContextEdgeKind, ViolationKind]] = {
    "negation_qualifier": "missing_negation_qualifier",
    "conditional_premise": "missing_conditional_premise",
    "attribution": "missing_attribution",
    "referent_antecedent": "unresolved_referent",
    "setup_premise": "missing_setup_premise",
    "callback_payoff": "missing_callback_payoff",
}

_MEANING_REVERSAL_VIOLATIONS: Final[frozenset[ViolationKind]] = frozenset(
    {
        "missing_negation_qualifier",
        "missing_conditional_premise",
        "missing_attribution",
    }
)

_DIACRITICS_RE: Final[re.Pattern[str]] = re.compile(r"[\u064b-\u065f\u0670\u0640]")
_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"[^\W_]+(?:'[^\W_]+)?", re.UNICODE)

_TEMPORAL_PREFIXES: Final[tuple[str, ...]] = (
    "temporal_distinction:",
    "temporal:",
    "date_card:",
    "episode_context:",
)


class StoryContextGraphError(ValueError):
    """Strict fail-stop error for invalid story graph structures, IDs, or splicing policy."""


def _normalize_cue_text(text: str) -> str:
    """Return a temporary normalized copy for lexical cue matching (never mutates speech text)."""
    # Canonicalize Arabic/Kurdish/Persian orthographic variants so Sorani cues match regardless
    # of Arabic ي/ك or ه+ZWNJ input encodings.
    out = (
        text.replace("\u0647\u200c", "\u06d5")
        .replace("\u064a", "\u06cc")
        .replace("\u0649", "\u06cc")
        .replace("\u0643", "\u06a9")
        .replace("\u200c", " ")
        .replace("\u2019", "'")
    )
    out = _DIACRITICS_RE.sub("", out)
    return out.lower().strip()


def _tokenize_cue_text(text: str) -> tuple[str, ...]:
    """Extract normalized word tokens for deterministic cue matching."""
    return tuple(_TOKEN_RE.findall(_normalize_cue_text(text)))


def _norm_set(words: Collection[str]) -> frozenset[str]:
    return frozenset(_normalize_cue_text(w) for w in words)


def _norm_phrases(phrases: Collection[str]) -> tuple[tuple[str, ...], ...]:
    return tuple(_tokenize_cue_text(p) for p in phrases if _tokenize_cue_text(p))


# Reuse shared Sorani lexicons from `hawedit.v8.ckb_lexicon` (read-only) as anchored subsets.
_CKB_SKIP_FILLERS: Final[frozenset[str]] = _norm_set(
    {*CKB_SUBJECT_SKIP_FILLERS, "و", "کە", "ئاخر", "دەی"}
)
_CKB_CLIMAX_NORM: Final[frozenset[str]] = _norm_set(CKB_CLIMAX_MARKERS)
_CKB_WEAK_START_NORM: Final[frozenset[str]] = _norm_set(CKB_WEAK_START_WORDS)
_CKB_WEAK_EDGE_NORM: Final[frozenset[str]] = _norm_set(CKB_WEAK_EDGE_WORDS)

# --- Discourse cue lexicons (Sorani ckb, English en, Arabic ar, Persian fa) ---

_CONTRASTIVE_STARTERS: Final[frozenset[str]] = _norm_set(
    {
        # Sorani (anchored to CKB_WEAK_START_WORDS / CKB_WEAK_EDGE_WORDS)
        "بەڵام",
        "بەس",
        "بەڵکو",
        "بەڵکوو",
        "کەچی",
        "بەپێچەوانەوە",
        "پێچەوانە",
        # English
        "but",
        "however",
        "yet",
        "though",
        "although",
        "except",
        "instead",
        "rather",
        "whereas",
        "nonetheless",
        "nevertheless",
        "conversely",
        # Arabic
        "لكن",
        "ولكن",
        "بل",
        "إلا",
        "بالعكس",
        # Persian
        "اما",
        "ولی",
        "بلکه",
        "برعکس",
    }
)

_CONTRASTIVE_PHRASES: Final[tuple[tuple[str, ...], ...]] = _norm_phrases(
    (
        "لەگەڵ ئەوەشدا",
        "لەگەڵ ئەوەدا",
        "لە ڕاستیدا",
        "on the contrary",
        "in reality",
        "not only",
        "except that",
        "مع ذلك",
        "در حالی که",
    )
)

_NEGATION_TOKENS: Final[frozenset[str]] = _norm_set(
    {
        # Sorani (reusing CKB_WEAK_EDGE_WORDS / CKB_CLIMAX_MARKERS negation forms)
        "نەک",
        "نە",
        "نا",
        "نییە",
        "نیە",
        "نەبوو",
        "نەبێت",
        "نەبێ",
        "نابێت",
        "نابێ",
        "ناکات",
        "ناکا",
        "ناکەم",
        "ناکەین",
        "نەکەین",
        "نەکات",
        "نەکرێت",
        "نەکرێ",
        "ناتوانێت",
        "ناتوانێ",
        "ناتوانین",
        "ناتوانم",
        "نازانم",
        "نازانێت",
        "ناکرێت",
        "ناکرێ",
        "ناڵێم",
        "ناڵێت",
        "نەخێر",
        "هەرگیز",
        "قەت",
        "هیچ",
        "بێ",
        # English
        "not",
        "no",
        "never",
        "neither",
        "nor",
        "none",
        "nothing",
        "nowhere",
        "don't",
        "doesn't",
        "didn't",
        "won't",
        "wouldn't",
        "can't",
        "cannot",
        "couldn't",
        "shouldn't",
        "isn't",
        "aren't",
        "wasn't",
        "weren't",
        "haven't",
        "hasn't",
        "hadn't",
        # Arabic
        "لا",
        "لم",
        "لن",
        "ليس",
        "ليست",
        "غير",
        "أبدا",
        # Persian
        "نه",
        "نیست",
        "نباید",
        "ندارد",
        "ندارم",
        "نداریم",
        "نداشت",
        "نداشته",
        "نخواهد",
        "نکرد",
        "نکرده",
        "نمیشود",
        "نمیگیریم",
        "نمی",
        "هرگز",
    }
)

# Unambiguous Sorani/Persian verbal negation stems (avoids false positives on nouns like ناو/نان).
_VERBAL_NEGATION_PREFIXES: Final[tuple[str, ...]] = (
    # Sorani Kurdish
    "ناتوان",
    "ناکە",
    "ناکا",
    "نابێ",
    "نەبێ",
    "نەبوو",
    "نەکە",
    "نازان",
    "ناکر",
    "ناڵێ",
    "نەدە",
    "نامەو",
    # Persian
    "نمی",
    "ندار",
    "نداشت",
    "نخواه",
    "نباید",
    "نتوان",
)

_CONDITIONAL_TOKENS: Final[frozenset[str]] = _norm_set(
    {
        # Sorani
        "ئەگەر",
        "گەر",
        "مەگەر",
        "بەمەرجێک",
        "ئەگینا",
        "دەنا",
        "هەرکاتێک",
        "هەرکات",
        # English
        "if",
        "unless",
        "assuming",
        "provided",
        "suppose",
        "supposing",
        "otherwise",
        # Arabic
        "إذا",
        "اذا",
        "لو",
        "لولا",
        "بشرط",
        # Persian
        "اگر",
        "اگه",
        "مگر",
        "وگرنه",
    }
)

_POSTPOSED_CONDITIONAL_TOKENS: Final[frozenset[str]] = _norm_set(
    {
        "مەگەر",
        "بەمەرجێک",
        "ئەگینا",
        "دەنا",
        "unless",
        "otherwise",
        "provided",
        "لولا",
        "بشرط",
        "مگر",
        "وگرنه",
    }
)

_CONDITIONAL_PHRASES: Final[tuple[tuple[str, ...], ...]] = _norm_phrases(
    (
        "بە مەرجێک",
        "تەنها ئەگەر",
        "only if",
        "as long as",
        "in case",
        "provided that",
        "إلا إذا",
        "به شرط",
        "در صورتی که",
    )
)

_ATTRIBUTION_TOKENS: Final[frozenset[str]] = _norm_set(
    {
        # Sorani
        "وتی",
        "وتیان",
        "وتوویەتی",
        "دەڵێت",
        "دەڵێ",
        "دەڵێن",
        "ئەڵێ",
        "ئەڵێت",
        "ئەڵێن",
        "بەپێی",
        "بەگوێرەی",
        "گوایە",
        "بانگەشە",
        # English
        "said",
        "says",
        "claimed",
        "claims",
        "according",
        "quoted",
        "argued",
        "argues",
        "reported",
        "reports",
        "alleged",
        "alleges",
        # Arabic
        "قال",
        "قالت",
        "قالوا",
        "يقول",
        "تقول",
        "يقولون",
        "بحسب",
        "حسب",
        "يزعم",
        # Persian
        "گفت",
        "گفتند",
        "میگوید",
        "میگویند",
        "طبق",
        "ادعا",
    }
)

_ATTRIBUTION_PHRASES: Final[tuple[tuple[str, ...], ...]] = _norm_phrases(
    (
        "بە قسەی",
        "پێیان وایە",
        "خەڵک دەڵێن",
        "خەڵک پێیان وایە",
        "according to",
        "people say",
        "people think",
        "they say",
        "he said",
        "she said",
        "بر اساس",
        "به گفته",
        "می گوید",
        "می گویند",
        "می گویم",
        "می گوئیم",
        "می گوید که",
        "می گویند که",
    )
)

_REFERENT_STARTERS: Final[frozenset[str]] = _norm_set(
    {
        # Sorani (anchored to CKB_WEAK_EDGE_WORDS / CKB_WEAK_START_WORDS)
        "ئەو",
        "ئەم",
        "ئەوە",
        "ئەمە",
        "ئەوەی",
        "ئەمەی",
        "ئەوان",
        "ئەوانە",
        "ئەمانە",
        "ئەویش",
        "ئەمیش",
        "لەو",
        "لەم",
        "بەو",
        "بەم",
        "بۆیە",
        "کەواتە",
        "ئەوێ",
        "لەوێ",
        # English
        "it",
        "this",
        "that",
        "these",
        "those",
        "he",
        "she",
        "they",
        "him",
        "her",
        "them",
        "such",
        "therefore",
        "thus",
        "hence",
        # Arabic
        "هذا",
        "هذه",
        "ذلك",
        "تلك",
        "هؤلاء",
        "أولئك",
        "هو",
        "هي",
        "هم",
        "لذلك",
        "بالتالي",
        # Persian
        "این",
        "آن",
        "اون",
        "اینها",
        "آنها",
        "او",
        "ایشان",
        "بنابراین",
        "لذا",
    }
)

_REFERENT_PHRASES: Final[tuple[tuple[str, ...], ...]] = _norm_phrases(
    (
        "لەبەر ئەوە",
        "بەو هۆیەوە",
        "بەهۆی ئەوەوە",
        "بۆ ئەوە",
        "بۆ ئەمە",
        "هەر بۆیە",
        "that is why",
        "because of that",
        "for that reason",
        "this means",
        "that means",
        "بسبب ذلك",
        "به همین دلیل",
    )
)

_QUALIFIER_CLAIM_KINDS: Final[frozenset[str]] = frozenset(
    {"qualification", "qualifier", "counterpoint", "correction", "rebuttal", "negation"}
)
_SETUP_CLAIM_KINDS: Final[frozenset[str]] = frozenset({"setup", "premise", "question", "context"})
_PAYOFF_CLAIM_KINDS: Final[frozenset[str]] = frozenset(
    {"payoff", "punchline", "answer", "conclusion", "climax", "claim"}
)


def _contains_phrase(tokens: tuple[str, ...], phrases: tuple[tuple[str, ...], ...]) -> str | None:
    """Return the first matched phrase string if any phrase occurs contiguously in `tokens`."""
    n = len(tokens)
    for phrase in phrases:
        plen = len(phrase)
        if plen == 0 or plen > n:
            continue
        for i in range(n - plen + 1):
            if tokens[i : i + plen] == phrase:
                return " ".join(phrase)
    return None


def temporal_context_id(episode_id: str) -> str:
    """Return the canonical on-screen context ID marking visible temporal distinction for an
    episode in a cross-episode edit."""
    if not isinstance(episode_id, str) or not episode_id.strip():
        raise StoryContextGraphError("episode_id must be a non-empty string")
    return f"temporal_distinction:{episode_id.strip()}"


@dataclass(frozen=True, slots=True)
class DiscourseCueAnalysis:
    """Deterministic lexical cue analysis computed on a temporary normalized text copy."""

    tokens: tuple[str, ...]
    starts_with_contrastive: bool
    has_negation_cue: bool
    has_conditional_cue: bool
    starts_with_forward_conditional: bool
    is_postposed_conditional: bool
    has_attribution_cue: bool
    leading_referent: str | None
    matched_cues: tuple[str, ...]
    has_climax_cue: bool
    ends_with_open_comma: bool
    is_question: bool


def detect_discourse_cues(text: str, *, dialect: str = "ckb") -> DiscourseCueAnalysis:
    """Deterministically detect negation, conditional, attribution, and referent cues.

    Operates on a temporary normalized copy of `text`; never mutates canonical speech text.
    """
    if not isinstance(text, str) or not text.strip():
        raise StoryContextGraphError("text must be a non-empty string")
    if not isinstance(dialect, str) or not dialect.strip():
        raise StoryContextGraphError("dialect must be a non-empty string")

    tokens = _tokenize_cue_text(text)
    matched: list[str] = []

    # Find first substantive token after optional Sorani/English/Arabic/Persian leading fillers.
    leading_fillers = _CKB_SKIP_FILLERS | {"and", "so", "well"}
    first_idx = 0
    while first_idx < len(tokens) and tokens[first_idx] in leading_fillers:
        first_idx += 1
    first_tok = tokens[first_idx] if first_idx < len(tokens) else ""

    contrastive_phrase = _contains_phrase(tokens, _CONTRASTIVE_PHRASES)
    starts_with_contrastive = (
        first_tok in _CONTRASTIVE_STARTERS
        or (len(tokens) > first_idx + 1 and tokens[first_idx + 1] in _CONTRASTIVE_STARTERS)
        or (contrastive_phrase is not None and tokens[:2] == tuple(contrastive_phrase.split()[:2]))
    )
    if starts_with_contrastive:
        matched.append(f"contrastive:{first_tok or contrastive_phrase}")

    has_negation_cue = False
    for tok in tokens:
        if tok in _NEGATION_TOKENS or tok.startswith(_VERBAL_NEGATION_PREFIXES):
            has_negation_cue = True
            matched.append(f"negation:{tok}")
            break
    if not has_negation_cue and contrastive_phrase is not None:
        matched.append(f"contrastive_phrase:{contrastive_phrase}")

    cond_phrase = _contains_phrase(tokens, _CONDITIONAL_PHRASES)
    cond_tok = next((t for t in tokens if t in _CONDITIONAL_TOKENS), None)
    has_conditional_cue = cond_tok is not None or cond_phrase is not None
    if cond_tok is not None:
        matched.append(f"conditional:{cond_tok}")
    elif cond_phrase is not None:
        matched.append(f"conditional:{cond_phrase}")

    is_postposed_conditional = (
        first_tok in _POSTPOSED_CONDITIONAL_TOKENS
        or (
            cond_phrase
            in {"only if", "تەنها ئەگەر", "بە مەرجێک", "provided that", "إلا إذا", "به شرط"}
        )
        or (first_tok == "only" and len(tokens) > first_idx + 1 and tokens[first_idx + 1] == "if")
    )
    starts_with_forward_conditional = (
        first_tok in _CONDITIONAL_TOKENS
        and not is_postposed_conditional
        and not starts_with_contrastive
    )

    attr_phrase = _contains_phrase(tokens, _ATTRIBUTION_PHRASES)
    attr_tok = next((t for t in tokens if t in _ATTRIBUTION_TOKENS), None)
    has_attribution_cue = attr_tok is not None or attr_phrase is not None
    if attr_tok is not None:
        matched.append(f"attribution:{attr_tok}")
    elif attr_phrase is not None:
        matched.append(f"attribution:{attr_phrase}")

    # Check leading anaphoric referent (allowing one leading contrastive/conjunction token).
    ref_scan_idx = first_idx
    if ref_scan_idx < len(tokens) and tokens[ref_scan_idx] in (
        _CONTRASTIVE_STARTERS | {"and", "so", "or", "و"}
    ):
        ref_scan_idx += 1
    leading_referent: str | None = None
    if ref_scan_idx < len(tokens) and tokens[ref_scan_idx] in _REFERENT_STARTERS:
        tok = tokens[ref_scan_idx]
        # Sorani cataphoric relative NP ("ئەو کەسەی کە ...", "ئەو شتەی ..."): demonstrative
        # `ئەو`/`ئەم` + definite-relative head noun ending in `-ەی`/`-انەی` introduces its own
        # subject inside the clause rather than pointing to a dropped preceding turn.
        next_tok = tokens[ref_scan_idx + 1] if ref_scan_idx + 1 < len(tokens) else ""
        is_sorani_cataphoric_np = (
            tok in {"ئەو", "ئەم"}
            and len(next_tok) >= 4
            and next_tok.endswith(("ەی", "انەی"))
            and (
                (ref_scan_idx + 2 < len(tokens) and tokens[ref_scan_idx + 2] == "کە")
                or next_tok in {"کەسەی", "کەسانەی", "شتەی", "کاتەی", "ڕۆژەی", "جۆرەی"}
            )
        )
        if not is_sorani_cataphoric_np:
            leading_referent = tok
            matched.append(f"referent:{leading_referent}")
    else:
        ref_phrase = _contains_phrase(tokens[ref_scan_idx : ref_scan_idx + 5], _REFERENT_PHRASES)
        if ref_phrase is not None:
            leading_referent = ref_phrase
            matched.append(f"referent:{ref_phrase}")

    has_climax_cue = any(t in _CKB_CLIMAX_NORM for t in tokens)
    stripped = text.strip()
    ends_with_open_comma = stripped.endswith((",", "،", ";", "؛", ":"))
    is_question = stripped.endswith(("?", "؟"))

    return DiscourseCueAnalysis(
        tokens=tokens,
        starts_with_contrastive=starts_with_contrastive,
        has_negation_cue=has_negation_cue,
        has_conditional_cue=has_conditional_cue,
        starts_with_forward_conditional=starts_with_forward_conditional,
        is_postposed_conditional=is_postposed_conditional,
        has_attribution_cue=has_attribution_cue,
        leading_referent=leading_referent,
        matched_cues=tuple(matched),
        has_climax_cue=has_climax_cue,
        ends_with_open_comma=ends_with_open_comma,
        is_question=is_question,
    )


@dataclass(frozen=True, slots=True)
class StorySentenceNode:
    """One immutable, source-grounded canonical sentence node in the story context graph."""

    node_id: str
    episode_id: str
    token_ids: tuple[str, ...]
    start_ms: int
    end_ms: int
    speaker_id: str
    text: str
    claim_kind: str = "statement"
    salience_score: float = 0.5
    has_negation: bool = False
    has_conditional: bool = False
    has_attribution: bool = False
    unresolved_referents: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.node_id, str) or not self.node_id.strip():
            raise StoryContextGraphError("node_id must be a non-empty string")
        if not isinstance(self.episode_id, str) or not self.episode_id.strip():
            raise StoryContextGraphError("episode_id must be a non-empty string")
        if not isinstance(self.token_ids, tuple) or not self.token_ids:
            raise StoryContextGraphError("token_ids must be a non-empty tuple of token IDs")
        for tid in self.token_ids:
            if not isinstance(tid, str) or not tid.strip():
                raise StoryContextGraphError(f"invalid token_id: {tid!r}")
        if type(self.start_ms) is not int or type(self.end_ms) is not int:
            raise StoryContextGraphError("start_ms and end_ms must be exact integers")
        if self.start_ms < 0:
            raise StoryContextGraphError(f"start_ms must be >= 0, got {self.start_ms}")
        if self.end_ms <= self.start_ms:
            raise StoryContextGraphError(
                f"end_ms ({self.end_ms}) must be > start_ms ({self.start_ms})"
            )
        if not isinstance(self.speaker_id, str) or not self.speaker_id.strip():
            raise StoryContextGraphError("speaker_id must be a non-empty string")
        if not isinstance(self.text, str) or not self.text.strip():
            raise StoryContextGraphError("text must be a non-empty canonical speech string")
        if not isinstance(self.claim_kind, str) or not self.claim_kind.strip():
            raise StoryContextGraphError("claim_kind must be a non-empty string")
        if type(self.salience_score) not in (int, float) or not math.isfinite(self.salience_score):
            raise StoryContextGraphError("salience_score must be a finite float")
        if not 0.0 <= float(self.salience_score) <= 1.0:
            raise StoryContextGraphError(
                f"salience_score must be in [0.0, 1.0], got {self.salience_score}"
            )
        if not isinstance(self.has_negation, bool):
            raise StoryContextGraphError("has_negation must be a bool")
        if not isinstance(self.has_conditional, bool):
            raise StoryContextGraphError("has_conditional must be a bool")
        if not isinstance(self.has_attribution, bool):
            raise StoryContextGraphError("has_attribution must be a bool")
        if not isinstance(self.unresolved_referents, tuple):
            raise StoryContextGraphError("unresolved_referents must be a tuple of strings")
        for ref in self.unresolved_referents:
            if not isinstance(ref, str) or not ref.strip():
                raise StoryContextGraphError(f"invalid unresolved referent: {ref!r}")

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "episode_id": self.episode_id,
            "token_ids": list(self.token_ids),
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "duration_ms": self.duration_ms,
            "speaker_id": self.speaker_id,
            "text": self.text,
            "claim_kind": self.claim_kind,
            "salience_score": round(float(self.salience_score), 4),
            "has_negation": self.has_negation,
            "has_conditional": self.has_conditional,
            "has_attribution": self.has_attribution,
            "unresolved_referents": list(self.unresolved_referents),
        }


@dataclass(frozen=True, slots=True)
class ContextDependencyEdge:
    """Directed semantic dependency: selecting `dependent_node_id` requires `required_node_id`."""

    dependent_node_id: str
    required_node_id: str
    edge_kind: ContextEdgeKind
    rationale: str

    def __post_init__(self) -> None:
        if not isinstance(self.dependent_node_id, str) or not self.dependent_node_id.strip():
            raise StoryContextGraphError("dependent_node_id must be a non-empty string")
        if not isinstance(self.required_node_id, str) or not self.required_node_id.strip():
            raise StoryContextGraphError("required_node_id must be a non-empty string")
        if self.dependent_node_id == self.required_node_id:
            raise StoryContextGraphError(
                f"self-dependency edge is forbidden: {self.dependent_node_id!r}"
            )
        if self.edge_kind not in VALID_EDGE_KINDS:
            raise StoryContextGraphError(f"invalid edge_kind: {self.edge_kind!r}")
        if not isinstance(self.rationale, str) or not self.rationale.strip():
            raise StoryContextGraphError("rationale must be a non-empty string")

    def to_dict(self) -> dict[str, Any]:
        return {
            "dependent_node_id": self.dependent_node_id,
            "required_node_id": self.required_node_id,
            "edge_kind": self.edge_kind,
            "rationale": self.rationale,
        }


@dataclass(frozen=True, slots=True)
class ContextClosureViolation:
    """One semantic closure, referent, or cross-episode authorization defect."""

    kind: ViolationKind
    dependent_node_id: str
    required_node_id: str | None
    edge_kind: ContextEdgeKind | None
    severity: Literal["hard", "warning"]
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "dependent_node_id": self.dependent_node_id,
            "required_node_id": self.required_node_id,
            "edge_kind": self.edge_kind,
            "severity": self.severity,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class ContextClosureReport:
    """Complete verification verdict for a selected set of story sentence nodes."""

    selected_node_ids: tuple[str, ...]
    episode_ids: tuple[str, ...]
    is_closed: bool
    violations: tuple[ContextClosureViolation, ...]
    missing_node_ids: tuple[str, ...]
    has_meaning_reversal: bool
    unresolved_referents: tuple[str, ...]
    cross_episode_splice: bool
    cross_episode_authorized: bool
    has_temporal_distinction: bool
    satisfied_by_on_screen_context: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "selected_node_ids": list(self.selected_node_ids),
            "episode_ids": list(self.episode_ids),
            "is_closed": self.is_closed,
            "violations": [v.to_dict() for v in self.violations],
            "missing_node_ids": list(self.missing_node_ids),
            "has_meaning_reversal": self.has_meaning_reversal,
            "unresolved_referents": list(self.unresolved_referents),
            "cross_episode_splice": self.cross_episode_splice,
            "cross_episode_authorized": self.cross_episode_authorized,
            "has_temporal_distinction": self.has_temporal_distinction,
            "satisfied_by_on_screen_context": list(self.satisfied_by_on_screen_context),
        }


@dataclass(frozen=True, slots=True)
class TokenInterval:
    """Exact token-grounded source interval for one sentence in an assembled candidate."""

    node_id: str
    episode_id: str
    token_ids: tuple[str, ...]
    start_ms: int
    end_ms: int
    speaker_id: str
    text: str

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "episode_id": self.episode_id,
            "token_ids": list(self.token_ids),
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "duration_ms": self.duration_ms,
            "speaker_id": self.speaker_id,
            "text": self.text,
        }


@dataclass(frozen=True, slots=True)
class StoryBeamCandidate:
    """One ranked story candidate emitted by the bounded beam assembler."""

    candidate_id: str
    node_ids: tuple[str, ...]
    token_intervals: tuple[TokenInterval, ...]
    episode_ids: tuple[str, ...]
    duration_ms: int
    score: float
    salience_mean: float
    closure_report: ContextClosureReport
    repaired_node_ids: tuple[str, ...]
    permitted_alternatives: tuple[str, ...]
    rationale: str
    include_context_edges: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "node_ids": list(self.node_ids),
            "token_intervals": [ti.to_dict() for ti in self.token_intervals],
            "episode_ids": list(self.episode_ids),
            "duration_ms": self.duration_ms,
            "score": round(float(self.score), 4),
            "salience_mean": round(float(self.salience_mean), 4),
            "closure_report": self.closure_report.to_dict(),
            "repaired_node_ids": list(self.repaired_node_ids),
            "permitted_alternatives": list(self.permitted_alternatives),
            "rationale": self.rationale,
            "include_context_edges": self.include_context_edges,
        }


class StoryContextGraph:
    """Source-grounded narrative dependency graph built deterministically from sentence nodes
    and optional user/LLM-supplied typed dependency edges."""

    def __init__(
        self,
        nodes: Sequence[StorySentenceNode],
        explicit_edges: Sequence[ContextDependencyEdge] = (),
        *,
        dialect: str = "ckb",
        infer_discourse_edges: bool = True,
        max_adjacent_gap_ms: int = 12_000,
    ) -> None:
        if not nodes:
            raise StoryContextGraphError("StoryContextGraph requires at least one node")
        if type(max_adjacent_gap_ms) is not int or max_adjacent_gap_ms < 0:
            raise StoryContextGraphError("max_adjacent_gap_ms must be a non-negative integer")

        node_map: dict[str, StorySentenceNode] = {}
        for node in nodes:
            if not isinstance(node, StorySentenceNode):
                raise StoryContextGraphError(
                    f"expected StorySentenceNode, got {type(node).__name__}"
                )
            if node.node_id in node_map:
                raise StoryContextGraphError(f"duplicate node_id: {node.node_id!r}")
            node_map[node.node_id] = node

        self._dialect = dialect
        self._node_map: dict[str, StorySentenceNode] = node_map
        self._episodes_order: tuple[str, ...] = tuple(dict.fromkeys(n.episode_id for n in nodes))
        ep_rank = {ep: idx for idx, ep in enumerate(self._episodes_order)}

        # Canonical deterministic order: episode registration order, then chronological start/end.
        ordered_nodes = tuple(
            sorted(
                nodes,
                key=lambda n: (ep_rank[n.episode_id], n.start_ms, n.end_ms, n.node_id),
            )
        )
        self._nodes: tuple[StorySentenceNode, ...] = ordered_nodes
        self._node_order_index: dict[str, int] = {
            n.node_id: idx for idx, n in enumerate(ordered_nodes)
        }
        self._cues: dict[str, DiscourseCueAnalysis] = {
            n.node_id: detect_discourse_cues(n.text, dialect=dialect) for n in ordered_nodes
        }

        edges_by_key: dict[tuple[str, str, ContextEdgeKind], ContextDependencyEdge] = {}

        if infer_discourse_edges:
            for inferred in self._infer_edges(max_adjacent_gap_ms=max_adjacent_gap_ms):
                key = (inferred.dependent_node_id, inferred.required_node_id, inferred.edge_kind)
                edges_by_key.setdefault(key, inferred)

        for edge in explicit_edges:
            if not isinstance(edge, ContextDependencyEdge):
                raise StoryContextGraphError(
                    f"expected ContextDependencyEdge, got {type(edge).__name__}"
                )
            if edge.dependent_node_id not in node_map:
                raise StoryContextGraphError(
                    f"edge dependent_node_id not in graph: {edge.dependent_node_id!r}"
                )
            if edge.required_node_id not in node_map:
                raise StoryContextGraphError(
                    f"edge required_node_id not in graph: {edge.required_node_id!r}"
                )
            key = (edge.dependent_node_id, edge.required_node_id, edge.edge_kind)
            edges_by_key[key] = edge

        self._edges: tuple[ContextDependencyEdge, ...] = tuple(
            sorted(
                edges_by_key.values(),
                key=lambda e: (
                    self._node_order_index[e.dependent_node_id],
                    self._node_order_index[e.required_node_id],
                    e.edge_kind,
                ),
            )
        )

        outgoing: dict[str, list[ContextDependencyEdge]] = {n.node_id: [] for n in ordered_nodes}
        incoming: dict[str, list[ContextDependencyEdge]] = {n.node_id: [] for n in ordered_nodes}
        for edge in self._edges:
            outgoing[edge.dependent_node_id].append(edge)
            incoming[edge.required_node_id].append(edge)

        self._outgoing: dict[str, tuple[ContextDependencyEdge, ...]] = {
            nid: tuple(elist) for nid, elist in outgoing.items()
        }
        self._incoming: dict[str, tuple[ContextDependencyEdge, ...]] = {
            nid: tuple(elist) for nid, elist in incoming.items()
        }

    def _infer_edges(self, *, max_adjacent_gap_ms: int) -> list[ContextDependencyEdge]:
        """Deterministically infer intra-episode discourse dependency edges."""
        inferred: list[ContextDependencyEdge] = []
        by_episode: dict[str, list[StorySentenceNode]] = {}
        for node in self._nodes:
            by_episode.setdefault(node.episode_id, []).append(node)

        for ep_nodes in by_episode.values():
            setup_anchor: StorySentenceNode | None = None
            for idx, curr in enumerate(ep_nodes):
                curr_cue = self._cues[curr.node_id]
                curr_kind = curr.claim_kind.lower()
                if curr_kind in _SETUP_CLAIM_KINDS or curr_cue.is_question:
                    setup_anchor = curr

                if idx == 0:
                    continue

                prev = ep_nodes[idx - 1]
                prev_cue = self._cues[prev.node_id]
                prev_kind = prev.claim_kind.lower()
                gap_ms = max(0, curr.start_ms - prev.end_ms)
                within_gap = gap_ms <= max_adjacent_gap_ms
                same_speaker = curr.speaker_id == prev.speaker_id

                # 1. Negation / contrastive qualifier (reversal-of-meaning trap!).
                # A negation inside a new forward conditional ("و ئەگەر ... / If ... not ...")
                # negates its own protasis rather than reversing the preceding sentence.
                curr_is_qualifier = (
                    curr_cue.starts_with_contrastive
                    or curr_kind in _QUALIFIER_CLAIM_KINDS
                    or (
                        not curr_cue.starts_with_forward_conditional
                        and same_speaker
                        and within_gap
                        and (curr.has_negation or curr_cue.has_negation_cue)
                    )
                )
                if curr_is_qualifier and within_gap:
                    # Forward dependency: keeping `prev` without its qualifier/negation `curr`
                    # risks reversing the speaker's actual claim.
                    if (
                        curr_cue.starts_with_contrastive
                        or curr_kind in _QUALIFIER_CLAIM_KINDS
                        or (same_speaker and (curr.has_negation or curr_cue.has_negation_cue))
                    ):
                        inferred.append(
                            ContextDependencyEdge(
                                dependent_node_id=prev.node_id,
                                required_node_id=curr.node_id,
                                edge_kind="negation_qualifier",
                                rationale=(
                                    f"sentence {curr.node_id} qualifies or negates "
                                    f"{prev.node_id}; omitting it reverses meaning"
                                ),
                            )
                        )
                    # Backward dependency: opening on a contrastive qualifier without its target.
                    if curr_cue.starts_with_contrastive or curr_kind in _QUALIFIER_CLAIM_KINDS:
                        inferred.append(
                            ContextDependencyEdge(
                                dependent_node_id=curr.node_id,
                                required_node_id=prev.node_id,
                                edge_kind="negation_qualifier",
                                rationale=(
                                    f"contrastive qualifier {curr.node_id} requires the "
                                    f"preceding claim {prev.node_id}"
                                ),
                            )
                        )

                # 2. Conditional premise (protasis -> apodosis AND postposed condition).
                prev_is_conditional = (
                    prev.has_conditional
                    or prev_cue.has_conditional_cue
                    or prev_kind == "conditional_premise"
                )
                if prev_is_conditional and same_speaker and within_gap:
                    inferred.append(
                        ContextDependencyEdge(
                            dependent_node_id=curr.node_id,
                            required_node_id=prev.node_id,
                            edge_kind="conditional_premise",
                            rationale=(
                                f"consequent {curr.node_id} cannot be stated unconditionally "
                                f"without conditional premise {prev.node_id}"
                            ),
                        )
                    )
                    if prev_cue.ends_with_open_comma or prev_kind in {
                        "conditional_premise",
                        "premise",
                        "setup",
                    }:
                        inferred.append(
                            ContextDependencyEdge(
                                dependent_node_id=prev.node_id,
                                required_node_id=curr.node_id,
                                edge_kind="conditional_premise",
                                rationale=(
                                    f"open conditional premise {prev.node_id} requires its "
                                    f"consequent {curr.node_id}"
                                ),
                            )
                        )

                curr_is_conditional = curr.has_conditional or curr_cue.has_conditional_cue
                next_same_speaker_consequent = (
                    idx + 1 < len(ep_nodes)
                    and ep_nodes[idx + 1].speaker_id == curr.speaker_id
                    and max(0, ep_nodes[idx + 1].start_ms - curr.end_ms) <= max_adjacent_gap_ms
                )
                if (
                    curr_is_conditional
                    and same_speaker
                    and within_gap
                    and (curr_cue.is_postposed_conditional or not next_same_speaker_consequent)
                ):
                    inferred.append(
                        ContextDependencyEdge(
                            dependent_node_id=prev.node_id,
                            required_node_id=curr.node_id,
                            edge_kind="conditional_premise",
                            rationale=(
                                f"claim {prev.node_id} is restricted by trailing condition "
                                f"{curr.node_id}"
                            ),
                        )
                    )
                    inferred.append(
                        ContextDependencyEdge(
                            dependent_node_id=curr.node_id,
                            required_node_id=prev.node_id,
                            edge_kind="conditional_premise",
                            rationale=(
                                f"trailing condition {curr.node_id} modifies claim {prev.node_id}"
                            ),
                        )
                    )

                # 3. Attribution / reported speech.
                prev_is_attribution = (
                    prev.has_attribution
                    or prev_cue.has_attribution_cue
                    or prev_kind == "attribution"
                )
                if prev_is_attribution and same_speaker and within_gap:
                    inferred.append(
                        ContextDependencyEdge(
                            dependent_node_id=curr.node_id,
                            required_node_id=prev.node_id,
                            edge_kind="attribution",
                            rationale=(
                                f"reported claim {curr.node_id} requires attribution in "
                                f"{prev.node_id}"
                            ),
                        )
                    )

                # 4. Anaphoric / unresolved referent antecedent.
                if curr.unresolved_referents or (curr_cue.leading_referent is not None):
                    ref_label = (
                        ", ".join(curr.unresolved_referents)
                        if curr.unresolved_referents
                        else str(curr_cue.leading_referent)
                    )
                    inferred.append(
                        ContextDependencyEdge(
                            dependent_node_id=curr.node_id,
                            required_node_id=prev.node_id,
                            edge_kind="referent_antecedent",
                            rationale=(
                                f"referent ({ref_label}) in {curr.node_id} depends on "
                                f"antecedent {prev.node_id}"
                            ),
                        )
                    )

                # 5. Setup/question -> payoff/answer & callback -> setup.
                if (
                    (prev_kind in _SETUP_CLAIM_KINDS or prev_cue.is_question)
                    and curr_kind in _PAYOFF_CLAIM_KINDS
                    and within_gap
                ):
                    inferred.append(
                        ContextDependencyEdge(
                            dependent_node_id=curr.node_id,
                            required_node_id=prev.node_id,
                            edge_kind="setup_premise",
                            rationale=(
                                f"{curr.claim_kind} {curr.node_id} relies on setup {prev.node_id}"
                            ),
                        )
                    )

                if (
                    curr_kind == "callback"
                    and setup_anchor is not None
                    and setup_anchor.node_id != curr.node_id
                ):
                    inferred.append(
                        ContextDependencyEdge(
                            dependent_node_id=curr.node_id,
                            required_node_id=setup_anchor.node_id,
                            edge_kind="callback_payoff",
                            rationale=(
                                f"callback {curr.node_id} pays off earlier setup "
                                f"{setup_anchor.node_id}"
                            ),
                        )
                    )

        return inferred

    @property
    def dialect(self) -> str:
        return self._dialect

    @property
    def nodes(self) -> tuple[StorySentenceNode, ...]:
        return self._nodes

    @property
    def edges(self) -> tuple[ContextDependencyEdge, ...]:
        return self._edges

    @property
    def episode_ids(self) -> tuple[str, ...]:
        return self._episodes_order

    def get_node(self, node_id: str) -> StorySentenceNode:
        try:
            return self._node_map[node_id]
        except KeyError as exc:
            raise StoryContextGraphError(f"unknown node_id: {node_id!r}") from exc

    def cue_analysis(self, node_id: str) -> DiscourseCueAnalysis:
        self.get_node(node_id)
        return self._cues[node_id]

    def outgoing_edges(self, node_id: str) -> tuple[ContextDependencyEdge, ...]:
        self.get_node(node_id)
        return self._outgoing[node_id]

    def incoming_edges(self, node_id: str) -> tuple[ContextDependencyEdge, ...]:
        self.get_node(node_id)
        return self._incoming[node_id]

    def order_node_ids(self, node_ids: Collection[str]) -> tuple[str, ...]:
        """Return unique `node_ids` in canonical episode + chronological order."""
        unique = set(node_ids)
        for nid in unique:
            self.get_node(nid)
        return tuple(sorted(unique, key=lambda nid: self._node_order_index[nid]))

    def transitive_closure(
        self,
        seed_node_ids: Collection[str],
        *,
        on_screen_context_ids: Collection[str] = (),
    ) -> tuple[str, ...]:
        """Expand `seed_node_ids` to include every transitively required dependency not already
        covered by `on_screen_context_ids`."""
        on_screen = frozenset(on_screen_context_ids)
        visited: set[str] = set()
        queue: deque[str] = deque()
        for nid in seed_node_ids:
            self.get_node(nid)
            if nid not in visited:
                visited.add(nid)
                queue.append(nid)

        while queue:
            curr = queue.popleft()
            for edge in self._outgoing[curr]:
                req = edge.required_node_id
                if req in visited or req in on_screen:
                    continue
                visited.add(req)
                queue.append(req)

        return self.order_node_ids(visited)


def _has_temporal_marker(
    episode_id: str,
    on_screen_set: frozenset[str],
    temporal_distinction_set: frozenset[str],
) -> bool:
    if episode_id in temporal_distinction_set:
        return True
    return any(f"{prefix}{episode_id}" in on_screen_set for prefix in _TEMPORAL_PREFIXES)


def verify_context_closure(
    selected_node_ids: Sequence[str],
    graph: StoryContextGraph,
    *,
    on_screen_context_ids: Collection[str] = (),
    allowed_episode_ids: Collection[str] | None = None,
    temporal_distinction_episode_ids: Collection[str] = (),
) -> ContextClosureReport:
    """Verify that `selected_node_ids` is semantically self-contained and rights-compliant.

    Flags every missing premise, broken negation/qualifier (reversal-of-meaning trap),
    dropped attribution, unresolved referent, and cross-episode splice lacking both
    explicit episode rights and visible temporal distinction.
    """
    if not isinstance(graph, StoryContextGraph):
        raise StoryContextGraphError("graph must be a StoryContextGraph")
    if not selected_node_ids:
        raise StoryContextGraphError("selected_node_ids must not be empty")

    ordered_ids = graph.order_node_ids(selected_node_ids)
    selected_set = frozenset(ordered_ids)
    on_screen_set = frozenset(on_screen_context_ids)
    temporal_set = frozenset(temporal_distinction_episode_ids)
    allowed_set = frozenset(allowed_episode_ids) if allowed_episode_ids is not None else None

    violations: list[ContextClosureViolation] = []
    missing_nodes: list[str] = []
    missing_seen: set[str] = set()
    unresolved_refs: list[str] = []
    satisfied_on_screen: list[str] = []
    satisfied_seen: set[str] = set()

    for nid in ordered_ids:
        node = graph.get_node(nid)
        outgoing = graph.outgoing_edges(nid)

        has_referent_edge = False
        for edge in outgoing:
            if edge.edge_kind == "referent_antecedent":
                has_referent_edge = True
            req = edge.required_node_id
            if req in selected_set:
                continue
            if req in on_screen_set:
                if req not in satisfied_seen:
                    satisfied_seen.add(req)
                    satisfied_on_screen.append(req)
                continue
            v_kind = _EDGE_KIND_TO_VIOLATION[edge.edge_kind]
            violations.append(
                ContextClosureViolation(
                    kind=v_kind,
                    dependent_node_id=nid,
                    required_node_id=req,
                    edge_kind=edge.edge_kind,
                    severity="hard",
                    detail=f"{edge.edge_kind}: {edge.rationale}",
                )
            )
            if req not in missing_seen:
                missing_seen.add(req)
                missing_nodes.append(req)
            if edge.edge_kind == "referent_antecedent":
                unresolved_refs.append(f"{nid}->{req}")

        # Catch dangling referents on episode-initial nodes that have no antecedent in the graph,
        # whether declared in `unresolved_referents` or detected lexically via `leading_referent`.
        if not has_referent_edge:
            cue = graph.cue_analysis(nid)
            dangling_refs: tuple[str, ...] = (
                node.unresolved_referents
                if node.unresolved_referents
                else ((cue.leading_referent,) if cue.leading_referent is not None else ())
            )
            for ref in dangling_refs:
                if ref in on_screen_set or f"referent:{ref}" in on_screen_set:
                    marker = f"referent:{ref}"
                    if marker not in satisfied_seen:
                        satisfied_seen.add(marker)
                        satisfied_on_screen.append(marker)
                    continue
                violations.append(
                    ContextClosureViolation(
                        kind="unresolved_referent",
                        dependent_node_id=nid,
                        required_node_id=None,
                        edge_kind="referent_antecedent",
                        severity="hard",
                        detail=f"unresolved referent {ref!r} in {nid} has no antecedent",
                    )
                )
                unresolved_refs.append(f"{nid}:{ref}")

    episodes = tuple(dict.fromkeys(graph.get_node(nid).episode_id for nid in ordered_ids))
    cross_episode = len(episodes) > 1

    # Single-episode allowlist check.
    if not cross_episode:
        ep = episodes[0]
        if allowed_set is not None and ep not in allowed_set:
            violations.append(
                ContextClosureViolation(
                    kind="unauthorized_episode",
                    dependent_node_id=ordered_ids[0],
                    required_node_id=None,
                    edge_kind=None,
                    severity="hard",
                    detail=f"episode {ep!r} is not in allowed_episode_ids",
                )
            )
            cross_episode_authorized = False
        else:
            cross_episode_authorized = True
        has_temporal_distinction = True
    else:
        # Cross-episode footage requires BOTH explicit episode rights AND visible temporal
        # distinction for every spliced episode.
        if allowed_set is None:
            cross_episode_authorized = False
            violations.append(
                ContextClosureViolation(
                    kind="missing_cross_episode_rights",
                    dependent_node_id=ordered_ids[0],
                    required_node_id=None,
                    edge_kind=None,
                    severity="hard",
                    detail=(
                        f"cross-episode splice across {episodes} lacks explicit "
                        "allowed_episode_ids rights authorization"
                    ),
                )
            )
        else:
            unauthorized = tuple(ep for ep in episodes if ep not in allowed_set)
            cross_episode_authorized = len(unauthorized) == 0
            for ep in unauthorized:
                first_node = next(
                    nid for nid in ordered_ids if graph.get_node(nid).episode_id == ep
                )
                violations.append(
                    ContextClosureViolation(
                        kind="missing_cross_episode_rights",
                        dependent_node_id=first_node,
                        required_node_id=None,
                        edge_kind=None,
                        severity="hard",
                        detail=(
                            f"cross-episode splice includes unauthorized episode {ep!r} "
                            "(not in allowed_episode_ids)"
                        ),
                    )
                )

        missing_temporal = tuple(
            ep for ep in episodes if not _has_temporal_marker(ep, on_screen_set, temporal_set)
        )
        has_temporal_distinction = len(missing_temporal) == 0
        for ep in missing_temporal:
            first_node = next(nid for nid in ordered_ids if graph.get_node(nid).episode_id == ep)
            violations.append(
                ContextClosureViolation(
                    kind="missing_temporal_distinction",
                    dependent_node_id=first_node,
                    required_node_id=None,
                    edge_kind=None,
                    severity="hard",
                    detail=(
                        f"cross-episode splice for episode {ep!r} lacks visible temporal "
                        f"distinction (expected {temporal_context_id(ep)!r} in "
                        "on_screen_context_ids or temporal_distinction_episode_ids)"
                    ),
                )
            )

    has_meaning_reversal = any(v.kind in _MEANING_REVERSAL_VIOLATIONS for v in violations)

    return ContextClosureReport(
        selected_node_ids=ordered_ids,
        episode_ids=episodes,
        is_closed=len(violations) == 0,
        violations=tuple(violations),
        missing_node_ids=tuple(missing_nodes),
        has_meaning_reversal=has_meaning_reversal,
        unresolved_referents=tuple(unresolved_refs),
        cross_episode_splice=cross_episode,
        cross_episode_authorized=cross_episode_authorized,
        has_temporal_distinction=has_temporal_distinction,
        satisfied_by_on_screen_context=tuple(satisfied_on_screen),
    )


def _score_node_bundle(
    ordered_ids: tuple[str, ...],
    graph: StoryContextGraph,
    *,
    min_duration_ms: int,
    max_duration_ms: int,
    repaired_count: int,
    include_context_edges: bool,
) -> tuple[float, int, float]:
    """Deterministic narrative utility score for a bundle of chronologically ordered nodes."""
    nodes = [graph.get_node(nid) for nid in ordered_ids]
    duration_ms = sum(n.duration_ms for n in nodes)
    salience_mean = sum(float(n.salience_score) for n in nodes) / len(nodes)
    salience_weighted = (
        sum(float(n.salience_score) * n.duration_ms for n in nodes) / duration_ms
        if duration_ms > 0
        else 0.0
    )

    # Reward strong opening hook, climax/payoff arc, and smooth temporal continuity.
    first_node = nodes[0]
    first_cue = graph.cue_analysis(first_node.node_id)
    hook_bonus = 0.25 if first_node.claim_kind.lower() in {"hook", "claim", "question"} else 0.0
    if first_cue.tokens and first_cue.tokens[0] in _CKB_WEAK_START_NORM:
        hook_bonus -= 0.15

    arc_bonus = 0.0
    if any(
        n.claim_kind.lower() in _PAYOFF_CLAIM_KINDS or graph.cue_analysis(n.node_id).has_climax_cue
        for n in nodes
    ):
        arc_bonus += 0.30

    # Penalize choppy jumps between non-adjacent sentences.
    jump_penalty = 0.0
    for prev, curr in pairwise(nodes):
        if prev.episode_id != curr.episode_id:
            jump_penalty += 0.20
        elif curr.start_ms - prev.end_ms > 4_000:
            jump_penalty += 0.12

    # Gentle preference for hitting the sweet spot of the target duration window.
    target_ms = 0.5 * (min_duration_ms + max_duration_ms)
    half_span = max(1.0, 0.5 * (max_duration_ms - min_duration_ms))
    if min_duration_ms <= duration_ms <= max_duration_ms:
        dur_fit = 0.35 * (1.0 - 0.5 * abs(duration_ms - target_ms) / half_span)
    else:
        dur_fit = -0.25 * (abs(duration_ms - target_ms) / half_span)

    # Reward explicit dependency-closure coverage when context edges are active.
    closure_bonus = 0.40 + min(0.25, 0.08 * repaired_count) if include_context_edges else 0.0

    total = (
        2.4 * salience_weighted
        + 0.8 * salience_mean
        + hook_bonus
        + arc_bonus
        + dur_fit
        + closure_bonus
        - jump_penalty
    )
    return (total, duration_ms, salience_mean)


def _candidate_digest(node_ids: tuple[str, ...]) -> str:
    raw = "|".join(node_ids).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


@dataclass(frozen=True, slots=True)
class _BeamState:
    node_ids: tuple[str, ...]
    repaired_ids: frozenset[str]
    duration_ms: int
    score: float


def assemble_story_beam(
    graph: StoryContextGraph,
    *,
    min_duration_ms: int = 25_000,
    max_duration_ms: int = 75_000,
    beam_width: int = 8,
    max_candidates: int = 4,
    include_context_edges: bool = True,
    allow_cross_episode: bool = False,
    allowed_episode_ids: Collection[str] | None = None,
    on_screen_context_ids: Collection[str] = (),
    temporal_distinction_episode_ids: Collection[str] = (),
    dialect: str = "ckb",
) -> tuple[StoryBeamCandidate, ...]:
    """Run bounded beam search over `graph` returning ranked `[min_duration_ms, max_duration_ms]`
    story candidates with exact token intervals and full context-closure verification.

    When `include_context_edges=True`, every beam transition transitively repairs required
    premises/qualifiers/attributions/antecedents and refuses unclosed candidates.
    When `include_context_edges=False` (ablation mode), beam expansion optimizes salience/pacing
    without dependency repair while still attaching the honest ground-truth `closure_report`.
    """
    if not isinstance(graph, StoryContextGraph):
        raise StoryContextGraphError("graph must be a StoryContextGraph")
    if type(min_duration_ms) is not int or type(max_duration_ms) is not int:
        raise StoryContextGraphError("min_duration_ms and max_duration_ms must be integers")
    if min_duration_ms <= 0 or max_duration_ms < min_duration_ms:
        raise StoryContextGraphError(
            f"invalid duration bounds: [{min_duration_ms}, {max_duration_ms}]"
        )
    if type(beam_width) is not int or beam_width <= 0:
        raise StoryContextGraphError(f"beam_width must be > 0, got {beam_width!r}")
    if type(max_candidates) is not int or max_candidates <= 0:
        raise StoryContextGraphError(f"max_candidates must be > 0, got {max_candidates!r}")
    if not isinstance(dialect, str) or not dialect.strip():
        raise StoryContextGraphError("dialect must be a non-empty string")

    on_screen_set = frozenset(on_screen_context_ids)
    temporal_set = frozenset(temporal_distinction_episode_ids)
    allowed_set = frozenset(allowed_episode_ids) if allowed_episode_ids is not None else None

    # Strict fail-stop cross-episode authorization guard.
    if allow_cross_episode:
        if allowed_set is None or len(allowed_set) < 2:
            raise StoryContextGraphError(
                "allow_cross_episode=True requires allowed_episode_ids with >= 2 authorized "
                "episodes"
            )
        missing_temporal = tuple(
            sorted(
                ep
                for ep in allowed_set
                if not _has_temporal_marker(ep, on_screen_set, temporal_set)
            )
        )
        if missing_temporal:
            raise StoryContextGraphError(
                "allow_cross_episode=True requires visible temporal distinction for every "
                f"authorized episode; missing: {missing_temporal}"
            )

    # Filter eligible pool of nodes by episode authorization.
    eligible_nodes = tuple(
        n for n in graph.nodes if allowed_set is None or n.episode_id in allowed_set
    )
    if not eligible_nodes:
        return ()

    # Group eligible pools: per-episode pools when cross-episode is forbidden, or one joint pool
    # when authorized cross-episode splicing is explicitly enabled.
    episode_pools: list[tuple[StorySentenceNode, ...]] = []
    if allow_cross_episode:
        episode_pools.append(eligible_nodes)
    else:
        by_ep: dict[str, list[StorySentenceNode]] = {}
        for node in eligible_nodes:
            by_ep.setdefault(node.episode_id, []).append(node)
        for ep in graph.episode_ids:
            if ep in by_ep:
                episode_pools.append(tuple(by_ep[ep]))

    completed: dict[tuple[str, ...], tuple[float, float, int, frozenset[str]]] = {}

    def _materialize_bundle(
        seed_ids: Collection[str],
        prev_repaired: frozenset[str],
        pool_episodes: frozenset[str],
    ) -> _BeamState | None:
        base_set = frozenset(seed_ids)
        if include_context_edges:
            closed_ids = graph.transitive_closure(
                base_set,
                on_screen_context_ids=on_screen_set,
            )
            added_by_repair = frozenset(closed_ids) - base_set
            repaired = prev_repaired | added_by_repair
        else:
            closed_ids = graph.order_node_ids(base_set)
            repaired = prev_repaired

        # Enforce episode pool boundary (single-episode unless cross-episode authorized).
        for nid in closed_ids:
            if graph.get_node(nid).episode_id not in pool_episodes:
                return None

        score, dur_ms, _ = _score_node_bundle(
            closed_ids,
            graph,
            min_duration_ms=min_duration_ms,
            max_duration_ms=max_duration_ms,
            repaired_count=len(repaired),
            include_context_edges=include_context_edges,
        )
        if dur_ms > max_duration_ms:
            return None
        return _BeamState(
            node_ids=closed_ids,
            repaired_ids=repaired,
            duration_ms=dur_ms,
            score=score,
        )

    for pool in episode_pools:
        pool_episodes = frozenset(n.episode_id for n in pool)
        pool_ids = tuple(n.node_id for n in pool)

        # Seed the beam with highest-salience anchors and natural opening nodes.
        ranked_seeds = sorted(
            pool,
            key=lambda n: (-float(n.salience_score), n.start_ms, n.node_id),
        )
        seed_states: dict[tuple[str, ...], _BeamState] = {}
        for seed in ranked_seeds[: max(beam_width * 2, len(pool))]:
            st = _materialize_bundle((seed.node_id,), frozenset(), pool_episodes)
            if st is None:
                continue
            existing = seed_states.get(st.node_ids)
            if existing is None or st.score > existing.score:
                seed_states[st.node_ids] = st

        beam = sorted(
            seed_states.values(),
            key=lambda s: (-s.score, s.node_ids),
        )[:beam_width]

        max_steps = len(pool_ids)
        for _step in range(max_steps):
            if not beam:
                break

            for st in beam:
                if min_duration_ms <= st.duration_ms <= max_duration_ms:
                    score, dur_ms, sal_mean = _score_node_bundle(
                        st.node_ids,
                        graph,
                        min_duration_ms=min_duration_ms,
                        max_duration_ms=max_duration_ms,
                        repaired_count=len(st.repaired_ids),
                        include_context_edges=include_context_edges,
                    )
                    prev_entry = completed.get(st.node_ids)
                    if prev_entry is None or score > prev_entry[0]:
                        completed[st.node_ids] = (score, sal_mean, dur_ms, st.repaired_ids)

            next_states: dict[tuple[str, ...], _BeamState] = {}
            for st in beam:
                st_set = frozenset(st.node_ids)
                for cand_nid in pool_ids:
                    if cand_nid in st_set:
                        continue
                    if st.duration_ms + graph.get_node(cand_nid).duration_ms > max_duration_ms:
                        continue
                    expanded = _materialize_bundle(
                        (*st.node_ids, cand_nid),
                        st.repaired_ids,
                        pool_episodes,
                    )
                    if expanded is None:
                        continue
                    prev_st = next_states.get(expanded.node_ids)
                    if prev_st is None or expanded.score > prev_st.score:
                        next_states[expanded.node_ids] = expanded

            if not next_states:
                break
            beam = sorted(
                next_states.values(),
                key=lambda s: (-s.score, s.node_ids),
            )[:beam_width]

        for st in beam:
            if min_duration_ms <= st.duration_ms <= max_duration_ms:
                score, dur_ms, sal_mean = _score_node_bundle(
                    st.node_ids,
                    graph,
                    min_duration_ms=min_duration_ms,
                    max_duration_ms=max_duration_ms,
                    repaired_count=len(st.repaired_ids),
                    include_context_edges=include_context_edges,
                )
                prev_entry = completed.get(st.node_ids)
                if prev_entry is None or score > prev_entry[0]:
                    completed[st.node_ids] = (score, sal_mean, dur_ms, st.repaired_ids)

    # Verify every completed candidate against the full context graph.
    scored_verified: list[
        tuple[float, float, int, tuple[str, ...], frozenset[str], ContextClosureReport]
    ] = []
    for node_ids, (score, sal_mean, dur_ms, repaired_ids) in completed.items():
        report = verify_context_closure(
            node_ids,
            graph,
            on_screen_context_ids=on_screen_set,
            allowed_episode_ids=allowed_set,
            temporal_distinction_episode_ids=temporal_set,
        )
        if include_context_edges and not report.is_closed:
            # Strict fail-stop: context-closed mode never emits an unclosed/meaning-reversed edit.
            continue
        scored_verified.append((score, sal_mean, dur_ms, node_ids, repaired_ids, report))

    scored_verified.sort(key=lambda item: (-item[0], item[3]))
    top_items = scored_verified[:max_candidates]
    all_candidate_ids = tuple(f"cand_{_candidate_digest(item[3])}" for item in scored_verified)

    results: list[StoryBeamCandidate] = []
    for idx, (score, sal_mean, dur_ms, node_ids, repaired_ids, report) in enumerate(top_items):
        cand_id = f"cand_{_candidate_digest(node_ids)}"
        intervals = tuple(
            TokenInterval(
                node_id=n.node_id,
                episode_id=n.episode_id,
                token_ids=n.token_ids,
                start_ms=n.start_ms,
                end_ms=n.end_ms,
                speaker_id=n.speaker_id,
                text=n.text,
            )
            for n in (graph.get_node(nid) for nid in node_ids)
        )
        repaired_ordered = graph.order_node_ids(repaired_ids) if repaired_ids else ()
        alternatives = tuple(cid for cid in all_candidate_ids if cid != cand_id)[:max_candidates]
        mode_tag = "context-closed" if include_context_edges else "ablated-no-context-edges"
        rationale = (
            f"rank={idx + 1} ({mode_tag}, dialect={dialect}): {len(node_ids)} sentences, "
            f"{dur_ms}ms, salience={salience_str(sal_mean)}, "
            f"repaired={len(repaired_ordered)}, violations={len(report.violations)}"
        )
        results.append(
            StoryBeamCandidate(
                candidate_id=cand_id,
                node_ids=node_ids,
                token_intervals=intervals,
                episode_ids=report.episode_ids,
                duration_ms=dur_ms,
                score=round(score, 6),
                salience_mean=round(sal_mean, 6),
                closure_report=report,
                repaired_node_ids=repaired_ordered,
                permitted_alternatives=alternatives,
                rationale=rationale,
                include_context_edges=include_context_edges,
            )
        )

    return tuple(results)


def salience_str(value: float) -> str:
    return f"{value:.3f}"
