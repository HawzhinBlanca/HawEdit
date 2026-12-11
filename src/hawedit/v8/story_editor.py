"""HawEdit V10.2 Component 1: True Semantic Multi-Cut Story Architect & Meaning-Preserving Pruner.

Replaces single-span acoustic slicing with:
1. Whole-episode multi-cut story planning (``plan_episode_multicut_stories``) via
   ``gemini-4-neon`` (primary) or local OpenAI-compatible LLM (``local-omni``), assembling
   2-6 non-contiguous story beats (Hook -> Setup -> Escalation -> Payoff) + surgical word/clause
   filler/stumble drop ranges + Kurdified curiosity hooks + content-aware visual cues.
2. Independent meaning-preservation verification (``verify_story_meaning_preservation``) via
   ``gemini-4-carbon`` (or ``local-omni``) that surgically restores any ``DropRange`` risking
   negation flips, grammar breaks, or distorted speaker intent.
3. 16 kHz acoustic prosody boundary snapping (``compile_story_to_assembly_spans``) placing every
   cut edge in the local RMS energy valley (within +-40 ms) so consonants are never clipped.

Strict fail-stop policy (AGENTS.md / D-394): zero silent fallbacks between cloud and local
backends, bounded HTTP reads, no redirects, and strict JSON schema validation.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import wave
from array import array
from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final, Literal

from hawedit.assembly import AssemblySpan
from hawedit.audio_craft import AudioCraftError, CutPickerMode, snap_cut_guarded
from hawedit.audio_signals import ProsodyHighlightPeak
from hawedit.credentials import GEMINI_API_KEY, read_credential
from hawedit.gemini import API_ROOT, extract_response_text
from hawedit.http_transport import (
    TRANSIENT_HTTP_STATUSES,
    call_with_transient_retry,
    validate_local_endpoint_url,
)
from hawedit.sentences import DANGLING_CONJUNCTIONS_CKB, Sentence
from hawedit.transcripts import Word
from hawedit.v8.ckb_lexicon import (
    CKB_BARE_VERB_PREFIXES,
    CKB_CLIMAX_MARKERS,
    CKB_LAUGHTER_TOKENS,
    CKB_META_PODCAST_MARKERS,
    CKB_PRECEDING_DEMONSTRATIVE_PREPS,
    CKB_PREPOSITION_INTROS,
    CKB_STAT_MARKERS,
    CKB_SUBJECT_SKIP_FILLERS,
    CKB_TRAILING_DISCOURSE_RESTARTS,
    CKB_WEAK_START_WORDS,
)
from hawedit.v8.director import (
    DEFAULT_GEMINI_DIRECTOR_MODEL,
    DEFAULT_GEMINI_FAST_MODEL,
    DEFAULT_GEMINI_TEXT_TIMEOUT_S,
    DEFAULT_GEMINI_THINKING_BUDGET,
    DEFAULT_GEMINI_TIMEOUT_S,
    DEFAULT_OMNI_TIMEOUT_S,
    DEFAULT_OMNI_URL,
    OMNI_MODEL_ENV,
    OMNI_URL_ENV,
    _gemini_thinking_config,
    _openai_strict_schema,
    _strip_json_wrappers,
    select_local_chat_model,
)
from hawedit.v8.lang_profile import (
    LanguageProfile,
    detect_transcript_language,
    get_language_profile,
)

__all__ = [
    "DEFAULT_STORY_ARCHITECT_MODEL",
    "DEFAULT_STORY_VERIFIER_MODEL",
    "MAX_STORY_RESPONSE_BYTES",
    "MEANING_CHECK_SCHEMA",
    "MULTICUT_EPISODE_SCHEMA",
    "STORY_REFINER_SCHEMA",
    "CompiledStoryTimeline",
    "DropKind",
    "DropRange",
    "MeaningVerificationResult",
    "MultiCutStoryRecipe",
    "StoryBeatRole",
    "StoryEditorError",
    "TranscriptBlock",
    "VisualCue",
    "VisualCueLayout",
    "WordSpan",
    "compile_story_to_assembly_spans",
    "compute_block_visual_motion",
    "format_episode_transcript_dom",
    "plan_episode_multicut_stories",
    "plan_local_block_multicut_stories",
    "refine_story_pruning",
    "snap_cut_to_rms_valley",
    "snap_story_bookends_with_llm",
    "synthesize_cold_open_span",
    "trim_recipe_to_max_duration",
    "verify_story_meaning_preservation",
]

StoryBeatRole = Literal["cold_open", "hook", "setup", "escalation", "payoff"]
DropKind = Literal["filler", "stumble", "redundant_clause", "tangent"]
VisualCueLayout = Literal["broll_fullscreen", "broll_pip", "stat_card", "quote_card"]
StoryBackend = Literal["gemini", "local-omni"]
Transport = Callable[[str, bytes | None, Mapping[str, str]], tuple[int, str]]

DEFAULT_STORY_ARCHITECT_MODEL: Final[str] = DEFAULT_GEMINI_DIRECTOR_MODEL  # "gemini-4-carbon"
DEFAULT_STORY_VERIFIER_MODEL: Final[str] = DEFAULT_GEMINI_FAST_MODEL  # "gemini-4-hydrogen"
DEFAULT_GEMINI_STORY_THINKING_BUDGET: Final[int] = 2048
DEFAULT_GEMINI_VERIFY_THINKING_BUDGET: Final[int] = DEFAULT_GEMINI_THINKING_BUDGET
GEMINI_MAX_WINDOW_WORDS: Final[int] = 12_000
GEMINI_WINDOW_OVERLAP_WORDS: Final[int] = 2_000
LOCAL_OMNI_MAX_WINDOW_WORDS: Final[int] = 1_200
LOCAL_OMNI_WINDOW_OVERLAP_WORDS: Final[int] = 200
MAX_STORY_RESPONSE_BYTES: Final[int] = 4 * 1024 * 1024
_MAX_ERROR_CHARS: Final[int] = 512

_VALID_ROLES: Final[frozenset[str]] = frozenset(
    {"cold_open", "hook", "setup", "escalation", "payoff"}
)
_VALID_DROP_KINDS: Final[frozenset[str]] = frozenset(
    {"filler", "stumble", "redundant_clause", "tangent"}
)
_VALID_CUE_LAYOUTS: Final[frozenset[str]] = frozenset(
    {"broll_fullscreen", "broll_pip", "stat_card", "quote_card"}
)


class StoryEditorError(RuntimeError):
    """Strict fail-stop error raised when semantic multi-cut planning or verification fails."""


def _req_nonneg_int(val: object, name: str) -> int:
    if type(val) is not int or val < 0:
        raise StoryEditorError(f"{name} must be a non-negative int, got {val!r}")
    return val


@dataclass(frozen=True, slots=True)
class WordSpan:
    """One inclusive contiguous range of source transcript word indices forming a story beat."""

    start_word_idx: int
    end_word_idx: int
    role: StoryBeatRole

    def __post_init__(self) -> None:
        s = _req_nonneg_int(self.start_word_idx, "start_word_idx")
        e = _req_nonneg_int(self.end_word_idx, "end_word_idx")
        if e < s:
            raise StoryEditorError(f"WordSpan end_word_idx ({e}) < start_word_idx ({s})")
        if self.role not in _VALID_ROLES:
            raise StoryEditorError(f"Invalid WordSpan.role: {self.role!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "start_word_idx": self.start_word_idx,
            "end_word_idx": self.end_word_idx,
            "role": self.role,
        }


@dataclass(frozen=True, slots=True)
class TranscriptBlock:
    """One natural pause/clause-bounded spoken block in the Transcript-as-DOM view (D-396/398)."""

    block_id: int
    start_word_idx: int
    end_word_idx: int
    start_ms: int
    end_ms: int
    text: str
    high_energy: bool = False
    has_stat: bool = False
    burst_count: int = 0
    speech_rate_wps: float = 0.0
    pause_before_ms: int = 0
    excitement_score: float = 0.0
    has_question: bool = False
    has_contrast: bool = False
    visual_motion_score: float = 0.0
    has_laugh: bool = False

    @property
    def duration_ms(self) -> int:
        return max(0, self.end_ms - self.start_ms)


@dataclass(frozen=True, slots=True)
class DropRange:
    """One inclusive range of word indices to prune inside a kept beat without changing meaning."""

    start_word_idx: int
    end_word_idx: int
    kind: DropKind
    reason: str

    def __post_init__(self) -> None:
        s = _req_nonneg_int(self.start_word_idx, "start_word_idx")
        e = _req_nonneg_int(self.end_word_idx, "end_word_idx")
        if e < s:
            raise StoryEditorError(f"DropRange end_word_idx ({e}) < start_word_idx ({s})")
        if self.kind not in _VALID_DROP_KINDS:
            raise StoryEditorError(f"Invalid DropRange.kind: {self.kind!r}")
        if not isinstance(self.reason, str):
            raise StoryEditorError("DropRange.reason must be a string")

    def to_dict(self) -> dict[str, Any]:
        return {
            "start_word_idx": self.start_word_idx,
            "end_word_idx": self.end_word_idx,
            "kind": self.kind,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class VisualCue:
    """Content-aware visual insert anchored to a specific source transcript word index."""

    anchor_word_idx: int
    duration_ms: int
    layout: VisualCueLayout
    query_en: str
    stat_hero: str = ""
    label_ckb: str = ""

    def __post_init__(self) -> None:
        _req_nonneg_int(self.anchor_word_idx, "anchor_word_idx")
        if type(self.duration_ms) is not int or not (1_000 <= self.duration_ms <= 6_000):
            raise StoryEditorError(
                f"VisualCue.duration_ms must be in [1000, 6000], got {self.duration_ms!r}"
            )
        if self.layout not in _VALID_CUE_LAYOUTS:
            raise StoryEditorError(f"Invalid VisualCue.layout: {self.layout!r}")
        if not isinstance(self.query_en, str) or not self.query_en.strip():
            raise StoryEditorError("VisualCue.query_en must be a non-empty English visual query")

    def to_dict(self) -> dict[str, Any]:
        return {
            "anchor_word_idx": self.anchor_word_idx,
            "duration_ms": self.duration_ms,
            "layout": self.layout,
            "query_en": self.query_en,
            "stat_hero": self.stat_hero,
            "label_ckb": self.label_ckb,
        }


@dataclass(frozen=True, slots=True)
class MultiCutStoryRecipe:
    """Complete non-contiguous multi-cut viral reel recipe anchored to exact source word indices."""

    story_id: str
    hook_title_ckb: str
    keep_spans: tuple[WordSpan, ...]
    drop_ranges: tuple[DropRange, ...]
    visual_cues: tuple[VisualCue, ...]
    rationale_ckb: str
    viral_score: float
    cold_open_span: WordSpan | None = None
    retention_rubric: tuple[tuple[str, float], ...] = ()
    calibration_features: tuple[tuple[str, float], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.story_id, str) or not self.story_id.strip():
            raise StoryEditorError("story_id must be non-empty")
        if not isinstance(self.hook_title_ckb, str) or not self.hook_title_ckb.strip():
            raise StoryEditorError("hook_title_ckb must be non-empty")
        if not self.keep_spans:
            raise StoryEditorError("MultiCutStoryRecipe must contain at least one keep_span")
        if (
            isinstance(self.viral_score, bool)
            or not isinstance(self.viral_score, int | float)
            or not math.isfinite(float(self.viral_score))
        ):
            raise StoryEditorError(f"viral_score must be finite, got {self.viral_score!r}")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "story_id": self.story_id,
            "hook_title_ckb": self.hook_title_ckb,
            "keep_spans": [sp.to_dict() for sp in self.keep_spans],
            "drop_ranges": [dr.to_dict() for dr in self.drop_ranges],
            "visual_cues": [vc.to_dict() for vc in self.visual_cues],
            "rationale_ckb": self.rationale_ckb,
            "viral_score": round(float(self.viral_score), 4),
        }
        if self.cold_open_span is not None:
            out["cold_open_span"] = self.cold_open_span.to_dict()
        if self.retention_rubric:
            out["retention_rubric"] = {k: round(float(v), 4) for k, v in self.retention_rubric}
        if self.calibration_features:
            out["calibration_features"] = {
                k: round(float(v), 4) for k, v in self.calibration_features
            }
        return out


@dataclass(frozen=True, slots=True)
class MeaningVerificationResult:
    """Audit outcome of the independent meaning-preservation gate (gemini-4-carbon)."""

    approved: bool
    restored_drop_indices: tuple[int, ...]
    reason_ckb: str
    model_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "approved": self.approved,
            "restored_drop_indices": list(self.restored_drop_indices),
            "reason_ckb": self.reason_ckb,
            "model_id": self.model_id,
        }


@dataclass(frozen=True, slots=True)
class CompiledStoryTimeline:
    """Exact FFmpeg-ready non-contiguous multi-cut timeline compiled from a verified recipe."""

    recipe: MultiCutStoryRecipe
    assembly_spans: tuple[AssemblySpan, ...]
    remapped_words: tuple[Word, ...]
    semantic_cut_times_ms: tuple[tuple[int, int], ...]
    total_duration_ms: int
    original_to_output_word_idx: Mapping[int, int]
    word_idx_to_output_ms: Mapping[int, int]
    dropped_word_count: int
    cold_open_end_ms: int | None = None


STORY_ARCHITECT_SYSTEM_PROMPT: Final[str] = (
    "You are the Lead Viral Story Architect & Senior Kurdish (Sorani, Central Kurdish) Short-Form "
    "Video Editor for HawEdit V11.\n"
    "You receive the ENTIRE word-indexed Sorani podcast transcript (`idx:word`), annotated with "
    "Stage 0 acoustic vocal peaks (`[ENERGY:HIGH]`) and natural pauses (`[PAUSE:1.2s]`).\n"
    "Your job is to craft the MOST FUN, GRIPPING, SELF-CONTAINED viral vertical reels (sized "
    "adaptively within the target duration window in the prompt based on the subject's natural "
    "narrative depth) by assembling TRUE MULTI-CUT stories and ruthlessly pruning dead verbal "
    "crutches WITHOUT changing the speaker's true meaning.\n\n"
    "MANDATORY EDITORIAL RULES:\n"
    "1. COMPLETE, SELF-CONTAINED MULTI-CUT STORIES (NEVER MID-THOUGHT):\n"
    "   - Every story MUST open with an irresistible hook (startling claim, sharp question, bold "
    "contrast, or dramatic peak — NEVER podcast small-talk intros like 'بۆ من ئەم پۆدکاستە "
    "ئەڵقەکانی پێشووتریشم', 'ئەوە', 'یانی', 'وەڵا', or mid-sentence words missing their subject) "
    "and END cleanly on a resolved punchline or finished Kurdish verb.\n"
    "   - Assemble 2 or more genuinely non-contiguous `keep_spans` (`hook`, `setup`, `escalation`, "
    "`payoff`) matching the prompt's beat budget that skip >= 10 words of boring tangents between "
    "beats (NEVER fake multiple beats by splitting one continuous paragraph into touching "
    "1-word-gap chunks). Each beat MUST start with a full subject and end at a complete clause "
    "boundary.\n"
    "   - Stories MUST cover distinct non-overlapping parts of the episode.\n\n"
    "2. SURGICAL MEANING-PRESERVING PRUNING (`drop_ranges`):\n"
    "   - Mark Kurdish verbal crutches (`یانی`, `یەعنی`, `ئێ`, `ئا`, `وەڵا`, `وەڵڵا`, `ئەها`, "
    "`نازانم چی`, `و نازانم چی`, `بە هەر حاڵ`, `ئیتر`, `ئەوجا`), false starts/stumbles "
    "(e.g. speaker restarts a word or number -> drop the stumble and keep the clean phrase!), "
    "and redundant hedging phrases that add zero information.\n"
    "   - NEVER drop negations (`نە`, `نا`, `نییە`, `نەبوو`, `قەت`, `هیچ`), core subjects, verbs, "
    "or qualifiers that change what the speaker meant.\n\n"
    "3. PUNCHY KURDISH HOOK TITLE (`hook_title_ckb`):\n"
    "   - Write a scroll-stopping 4-6 word Central Kurdish (Sorani, Arabic script ONLY — NEVER "
    "English or Latin) title creating curiosity or tension.\n\n"
    "4. CONTENT-AWARE VISUAL CUES (`visual_cues`):\n"
    "   - Emit 2-4 visual cues per story anchored to exact `anchor_word_idx` values inside your "
    "`keep_spans`:\n"
    "     * `broll_fullscreen` (2200-3200 ms) or `broll_pip` (2200-3000 ms) with a specific "
    "English visual query matching the EXACT topic/object the speaker mentions at that word. "
    "Prefer placing B-roll over a major `drop_ranges` cut to hide jump-cuts cleanly!\n"
    "     * `stat_card` (2600-3200 ms) whenever the speaker states a vivid number, year, or "
    "percentage: fill `stat_hero` and a short 2-4 word Sorani `label_ckb`.\n\n"
    "Return ONLY valid JSON matching the exact schema."
)

STORY_REFINER_SYSTEM_PROMPT: Final[str] = (
    "You are the Line-by-Line Kurdish (Sorani) Master Short-Form Editor for HawEdit V11 (Pass 2).\n"
    "You receive ONE candidate multi-cut viral story with exact original word "
    "indices (`idx:word`). Your laser-focused job is surgical word-level polish WITHOUT changing "
    "the speaker's true meaning or breaking Sorani grammar:\n"
    "1. STUMBLES & FALSE STARTS (`kind: 'stumble'`): Catch verbal restarts, partial-word slips, "
    "or repeated phrases (e.g. `ئەم پۆست پۆدکاستە` -> drop `پۆست`; `لەسەر سەر` -> drop `سەر`; "
    "`پێ پێشکەشی` -> drop `پێ`; `بە دوو بە تایبەتی` -> drop `بە دوو`; "
    "`زۆر زۆر شتی بینیوە زۆر زۆر کەم شتی بینیوە` -> drop the false start, keep the correction).\n"
    "2. KURDISH FILLER CRUTCHES (`kind: 'filler'`): Catch every `یانی`, `یەعنی`, `ئێ`, `ئا`, "
    "`ئام`, `ئێم`, `م`, `ها`, `عەفو`, `وەڵا`, `وەڵڵا`, `ئەها`, `مەسەلەن`, `نازانم چی`, "
    "`و نازانم چی`, `بە هەر حاڵ`, `وەکو وتم`, `وەکو چۆن دەڵێی`, `ئەگەر سەیرکەی`.\n"
    "3. DILUTING HEDGES (`kind: 'redundant_clause'`): Drop brief rambling filler clauses or "
    "duplicated restatements that repeat what was just said and add zero factual/emotional value.\n"
    "4. STRICT MEANING GUARD: NEVER drop negations (`نە`, `نا`, `نییە`, `نەبوو`, `قەت`, `هیچ`), "
    "numbers, names, grammatical connectors needed for fluent Sorani speech, or words anchoring "
    "a nominated `stat_card` / `visual_cues` highlight and its immediate spoken clause.\n"
    "5. COLD-OPEN CLIMAX TEASER (`cold_open_start_word_idx`, `cold_open_end_word_idx`): For "
    "`shortlist-*` clips always return `-1` for both. Otherwise, if a complete dramatic 2.0-3.8 s "
    "punchline appears later in the story, return its exact indices; else return `-1` for both.\n"
    "6. VISUAL CUES (`visual_cues`): Keep or upgrade 2-4 concrete visual cues (`broll_fullscreen` "
    "aligned near major cuts, `broll_pip` on vivid objects, `stat_card` on numbers/years).\n"
    "7. SPLICE RESTRAINT (D-415): NEVER prune single words from the middle of a clause; never "
    "drop a clause-closing verb or leave a dangling `کە`, `لە`, `بە`, `بۆ`, `چونکە`, `ئەگەر` "
    "before a cut. Prefer whole hesitations or whole digressions; keep at most ~1 cut per 7 s "
    "and >= 5 kept words between cuts.\n"
    "8. COLD-OPEN RELEVANCE: a cold open MUST set up the hook title and Beat 0's topic; return "
    "`-1` rather than an unrelated aside.\n"
    "Return ONLY valid JSON matching the schema."
)

MEANING_VERIFIER_SYSTEM_PROMPT: Final[str] = (
    "You are the Strict Kurdish (Sorani) Editorial Integrity Verifier for HawEdit V10.2.\n"
    "You compare the ORIGINAL spoken Sorani passage against the PRUNED passage after removing "
    "numbered `drop_ranges`.\n"
    "Your ONLY job is to flag any `drop_range` index whose removal:\n"
    "- flips or weakens a negation (`نە`, `نییە`, `نەبوو`, `هیچ`, `بەڵام`),\n"
    "- changes a number, attribution, or factual claim,\n"
    "- breaks Sorani grammar so the spliced sentence sounds nonsensical or choppy.\n"
    "Legitimate removals of fillers (`یانی`, `ئێ`, `وەڵا`, `ئەها`, `نازانم چی`), stumbles, "
    "and truly redundant hedging MUST be APPROVED (do NOT restore pure fillers).\n"
    "Return ONLY valid JSON matching the schema: `approved` (true if zero drops need restoring), "
    "`restore_drop_indices` (0-based indices into `drop_ranges` that must be kept/restored), and "
    "`reason_ckb` (short Sorani explanation)."
)

MULTICUT_EPISODE_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "stories": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "story_id": {"type": "string"},
                    "hook_title_ckb": {"type": "string"},
                    "viral_score": {"type": "number"},
                    "rationale_ckb": {"type": "string"},
                    "keep_spans": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "start_word_idx": {"type": "integer"},
                                "end_word_idx": {"type": "integer"},
                                "role": {
                                    "type": "string",
                                    "enum": ["hook", "setup", "escalation", "payoff"],
                                },
                            },
                            "required": ["start_word_idx", "end_word_idx", "role"],
                        },
                    },
                    "drop_ranges": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "start_word_idx": {"type": "integer"},
                                "end_word_idx": {"type": "integer"},
                                "kind": {
                                    "type": "string",
                                    "enum": [
                                        "filler",
                                        "stumble",
                                        "redundant_clause",
                                        "tangent",
                                    ],
                                },
                                "reason": {"type": "string"},
                            },
                            "required": ["start_word_idx", "end_word_idx", "kind", "reason"],
                        },
                    },
                    "visual_cues": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "anchor_word_idx": {"type": "integer"},
                                "duration_ms": {"type": "integer"},
                                "layout": {
                                    "type": "string",
                                    "enum": [
                                        "broll_fullscreen",
                                        "broll_pip",
                                        "stat_card",
                                        "quote_card",
                                    ],
                                },
                                "query_en": {"type": "string"},
                                "stat_hero": {"type": "string"},
                                "label_ckb": {"type": "string"},
                            },
                            "required": ["anchor_word_idx", "duration_ms", "layout", "query_en"],
                        },
                    },
                },
                "required": [
                    "story_id",
                    "hook_title_ckb",
                    "viral_score",
                    "rationale_ckb",
                    "keep_spans",
                    "drop_ranges",
                    "visual_cues",
                ],
            },
        }
    },
    "required": ["stories"],
}

_NOMINATION_FIELDS = ("story_id", "hook_title_ckb", "viral_score", "rationale_ckb", "keep_spans")
_NOMINATION_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "required": ["stories"],
    "properties": {
        "stories": {
            "type": "array",
            "maxItems": 1,
            "items": {
                "type": "object",
                "required": list(_NOMINATION_FIELDS),
                "properties": {
                    key: MULTICUT_EPISODE_SCHEMA["properties"]["stories"]["items"]["properties"][
                        key
                    ]
                    for key in _NOMINATION_FIELDS
                },
            },
        }
    },
}
_NOMINATION_PROMPT = (
    "You edit Sorani podcasts. Nominate the single strongest standalone reel in this excerpt. "
    "Choose 2 or more source spans in spoken order matching the target duration with a hook, "
    "enough context and a resolved payoff. "
    "Preserve names, numbers, negation, attribution and speaker intent. Avoid mid-sentence starts, "
    "greetings, repeats and incomplete endings. Use inclusive word indices. Write a short Sorani "
    "headline and one sentence explaining the choice. Score editorial strength from 0 to 1. "
    "If there is no complete story of the target duration, return an empty stories array."
)


MEANING_CHECK_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "approved": {"type": "boolean"},
        "restore_drop_indices": {"type": "array", "items": {"type": "integer"}},
        "reason_ckb": {"type": "string"},
    },
    "required": ["approved", "restore_drop_indices", "reason_ckb"],
}

STORY_REFINER_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "hook_title_ckb": {"type": "string"},
        "cold_open_start_word_idx": {"type": "integer"},
        "cold_open_end_word_idx": {"type": "integer"},
        "drop_ranges": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "start_word_idx": {"type": "integer"},
                    "end_word_idx": {"type": "integer"},
                    "kind": {
                        "type": "string",
                        "enum": ["filler", "stumble", "redundant_clause", "tangent"],
                    },
                    "reason": {"type": "string"},
                },
                "required": ["start_word_idx", "end_word_idx", "kind", "reason"],
            },
        },
        "visual_cues": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "anchor_word_idx": {"type": "integer"},
                    "duration_ms": {"type": "integer"},
                    "layout": {
                        "type": "string",
                        "enum": ["broll_fullscreen", "broll_pip", "stat_card", "quote_card"],
                    },
                    "query_en": {"type": "string"},
                    "stat_hero": {"type": "string"},
                    "label_ckb": {"type": "string"},
                },
                "required": ["anchor_word_idx", "duration_ms", "layout", "query_en"],
            },
        },
    },
    "required": [
        "hook_title_ckb",
        "cold_open_start_word_idx",
        "cold_open_end_word_idx",
        "drop_ranges",
        "visual_cues",
    ],
}


def _make_story_transport(timeout_s: float) -> Transport:
    from hawedit.v8._llm_http import make_text_http_transport

    return make_text_http_transport(
        timeout_s,
        max_response_bytes=MAX_STORY_RESPONSE_BYTES,
        error_cls=StoryEditorError,
        label="Story editor",
        max_error_bytes=_MAX_ERROR_CHARS * 4,
    )


def _resolve_gemini_key(explicit: str | None) -> str:
    try:
        key = explicit.strip() if explicit and explicit.strip() else read_credential(GEMINI_API_KEY)
    except (OSError, UnicodeError) as exc:
        raise StoryEditorError(f"Failed to read {GEMINI_API_KEY} credential: {exc}") from exc
    if not key:
        raise StoryEditorError(
            f"Missing {GEMINI_API_KEY} for Gemini 4 Story Architect. "
            "Store it via `python -m hawedit.credentials` or set the env var."
        )
    return key


_LOCAL_MODEL_CACHE_LOCK: Final[threading.Lock] = threading.Lock()
_RETRYABLE_GEMINI_STATUSES: Final[frozenset[int]] = TRANSIENT_HTTP_STATUSES | {0}
_LOCAL_MODEL_CACHE_TTL_S: Final[float] = 60.0
_LOCAL_MODEL_CACHE: dict[str, tuple[str, float]] = {}


def _resolve_local_model(
    base_url: str,
    explicit_model: str | None,
    transport: Transport,
    *,
    use_cache: bool = False,
) -> str:
    if explicit_model and explicit_model.strip():
        return explicit_model.strip()
    env_m = os.environ.get(OMNI_MODEL_ENV, "").strip()
    if env_m:
        return env_m
    norm_base = base_url.rstrip("/")
    if use_cache:
        now = time.monotonic()
        with _LOCAL_MODEL_CACHE_LOCK:
            cached = _LOCAL_MODEL_CACHE.get(norm_base)
            if cached is not None and (now - cached[1]) < _LOCAL_MODEL_CACHE_TTL_S:
                return cached[0]
            if cached is not None:
                _LOCAL_MODEL_CACHE.pop(norm_base, None)
    endpoint = f"{norm_base}/models"
    status, body = transport(endpoint, None, {})
    if status != 200:
        raise StoryEditorError(
            f"Local LLM server at {base_url} unavailable for Story Architect (HTTP {status}): "
            f"{body[:_MAX_ERROR_CHARS]}"
        )
    try:
        data = json.loads(body)
        models = data.get("data") if isinstance(data, Mapping) else None
        selected = select_local_chat_model(models, endpoint=endpoint)
    except ValueError as exc:
        raise StoryEditorError(str(exc)) from exc
    if use_cache:
        with _LOCAL_MODEL_CACHE_LOCK:
            _LOCAL_MODEL_CACHE[norm_base] = (selected, time.monotonic())
    return selected


def _call_structured_llm(
    *,
    backend: StoryBackend,
    system_prompt: str,
    user_prompt: str,
    schema: Mapping[str, Any],
    schema_name: str,
    model_id: str | None,
    default_gemini_model: str,
    api_key: str | None,
    base_url: str | None,
    transport: Transport | None,
    local_reasoning_effort: str = "none",
    local_max_tokens: int = 4096,
    gemini_thinking_budget: int = DEFAULT_GEMINI_STORY_THINKING_BUDGET,
    gemini_timeout_s: float = DEFAULT_GEMINI_TIMEOUT_S,
) -> tuple[dict[str, Any], str]:
    if backend == "gemini":
        key = _resolve_gemini_key(api_key)
        resolved_model = model_id.strip() if model_id and model_id.strip() else default_gemini_model
        tx = transport or _make_story_transport(gemini_timeout_s)
        gen_cfg: dict[str, Any] = {
            "responseMimeType": "application/json",
            "responseSchema": schema,
            "temperature": 0.2,
        }
        thinking_cfg = _gemini_thinking_config(resolved_model, gemini_thinking_budget)
        if thinking_cfg is not None:
            gen_cfg["thinkingConfig"] = thinking_cfg
        payload = json.dumps(
            {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": gen_cfg,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        url = f"{API_ROOT}/models/{resolved_model}:generateContent"
        try:
            status, body = call_with_transient_retry(
                lambda: tx(url, payload, {"x-goog-api-key": key}),
                is_retryable_result=lambda res: res[0] in _RETRYABLE_GEMINI_STATUSES,
                sleep_fn=(lambda _s: None) if transport is not None else time.sleep,
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise StoryEditorError(
                f"Gemini {resolved_model} request failed (HTTP 0): {str(exc)[:_MAX_ERROR_CHARS]}"
            ) from exc
        if status != 200:
            raise StoryEditorError(
                f"Gemini {resolved_model} request failed (HTTP {status}): {body[:_MAX_ERROR_CHARS]}"
            )
        try:
            raw_text = extract_response_text(body)
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise StoryEditorError(f"Gemini {resolved_model} returned no content: {exc}") from exc
    elif backend == "local-omni":
        raw_url = (
            base_url.strip()
            if base_url and base_url.strip()
            else os.environ.get(OMNI_URL_ENV, DEFAULT_OMNI_URL).strip() or DEFAULT_OMNI_URL
        )
        try:
            resolved_url = validate_local_endpoint_url(
                raw_url, label="story_editor.local_omni_url"
            ).rstrip("/")
        except ValueError as exc:
            raise StoryEditorError(str(exc)) from exc
        tx = transport or _make_story_transport(DEFAULT_OMNI_TIMEOUT_S)
        resolved_model = _resolve_local_model(
            resolved_url, model_id, tx, use_cache=transport is None
        )
        capped_local_tokens = (
            min(max(1, local_max_tokens), 1536)
            if local_reasoning_effort == "none"
            else min(max(1, local_max_tokens), 3072)
        )
        req_obj: dict[str, Any] = {
            "model": resolved_model,
            "temperature": 0.0 if local_reasoning_effort == "none" else 0.2,
            "max_tokens": capped_local_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        from hawedit.v8._llm_http import MODEL_PARAM_CACHE, is_unsupported_param_response

        if not MODEL_PARAM_CACHE.is_unsupported(resolved_url, resolved_model, "reasoning_effort"):
            req_obj["reasoning_effort"] = local_reasoning_effort
        # llama.cpp/LM Studio deadlocks when combining `<think>` reasoning with strict
        # `json_schema` grammar constraints; omit `response_format` when reasoning is enabled.
        # Passing `schema={}` in non-reasoning mode uses a minimal `{type: "object"}` anchor that
        # forces JSON on token #1 without nested GBNF logit distortion.
        if local_reasoning_effort == "none":
            req_obj["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "strict": True,
                    "schema": _openai_strict_schema(schema),
                },
            }
        payload = json.dumps(req_obj, ensure_ascii=False).encode("utf-8")
        status, body = tx(f"{resolved_url}/chat/completions", payload, {})
        if "reasoning_effort" in req_obj and is_unsupported_param_response(
            status, body, "reasoning_effort"
        ):
            MODEL_PARAM_CACHE.mark_unsupported(resolved_url, resolved_model, "reasoning_effort")
            req_obj.pop("reasoning_effort", None)
            payload = json.dumps(req_obj, ensure_ascii=False).encode("utf-8")
            status, body = tx(f"{resolved_url}/chat/completions", payload, {})
        if status in (408, 504) or (status == 0 and "timed out" in body.lower()):
            raise _LocalTimeout(f"Local model {resolved_model} timed out on the request")
        if status == 400 and any(
            marker in body.lower()
            for marker in (
                "exceed_context_size_error",
                "exceeds the available context size",
                "context size has been exceeded",
                "context_length_exceeded",
            )
        ):
            raise _ContextLimit(f"Local model {resolved_model} cannot fit this transcript section")
        if status != 200:
            raise StoryEditorError(
                f"Local LLM {resolved_model} request failed (HTTP {status}): "
                f"{body[:_MAX_ERROR_CHARS]}"
            )
        try:
            parsed_resp = json.loads(body)
            raw_text = str(parsed_resp["choices"][0]["message"]["content"])
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise StoryEditorError(f"Local LLM returned malformed envelope: {exc}") from exc
    else:
        raise StoryEditorError(f"Unsupported story editor backend: {backend!r}")

    cleaned = _strip_json_wrappers(raw_text)
    try:
        parsed_json: object = json.loads(cleaned)
    except ValueError as exc:
        raise StoryEditorError(
            f"{resolved_model} returned malformed JSON: {exc} (snippet={cleaned[:240]!r})"
        ) from exc
    if not isinstance(parsed_json, dict):
        raise StoryEditorError(
            f"{resolved_model} returned {type(parsed_json).__name__}, expected JSON object"
        )
    return parsed_json, resolved_model


def _line_rms(samples: Sequence[int], sr: int, start_ms: int, end_ms: int) -> float:
    i0 = max(0, min(len(samples), int((start_ms * sr) // 1000)))
    i1 = max(i0, min(len(samples), int((end_ms * sr) // 1000)))
    if i1 <= i0:
        return 0.0
    step = max(1, (i1 - i0) // 400)
    sq = 0.0
    cnt = 0
    for i in range(i0, i1, step):
        v = samples[i]
        sq += v * v
        cnt += 1
    return math.sqrt(sq / max(1, cnt))


def _resolve_story_language_profile(language: str, words: Sequence[Word]) -> LanguageProfile:
    """Resolve ``language`` (including ``'auto'``) to a concrete ``LanguageProfile``."""
    if not isinstance(language, str):
        raise ValueError(f"Unsupported language: {language!r}")
    key = language.strip().lower()
    if key == "auto":
        return get_language_profile(detect_transcript_language(words))
    return get_language_profile(key)


def _language_display_name(profile: LanguageProfile) -> str:
    if profile.code == "en":
        return "English"
    if profile.code == "ar":
        return "Arabic"
    return "Sorani"


def _story_architect_system_prompt(profile: LanguageProfile, *, compact: bool) -> str:
    if profile.code == "ckb":
        return _NOMINATION_PROMPT if compact else STORY_ARCHITECT_SYSTEM_PROMPT
    lang_name = _language_display_name(profile)
    fillers_sample = ", ".join(f"`{t}`" for t in sorted(profile.filler_tokens)[:8])
    if compact:
        return (
            f"You edit {lang_name} podcasts. Nominate the single strongest standalone reel in "
            "this excerpt. Choose 2 or more source spans in spoken order matching the target "
            "duration with a hook, enough context, and a resolved payoff. Preserve names, "
            "numbers, negation, attribution, and speaker intent. Avoid mid-sentence starts, "
            f"greetings, repeats, and incomplete endings. Use inclusive word indices. "
            f"{profile.hook_instruction_block} Score editorial strength from 0 to 1. "
            "If there is no complete story of the target duration, return an empty stories array."
        )
    return (
        f"You are the Lead Viral Story Architect & Senior {lang_name} Short-Form Video Editor.\n"
        f"You receive the word-indexed {lang_name} transcript (`idx:word`), annotated with "
        "acoustic peaks (`[ENERGY:HIGH]`, `[PEAK: ...]`) and pauses (`[PAUSE:1.2s]`).\n"
        "Craft complete, self-contained viral vertical reels sized adaptively within the target "
        "duration window by assembling multi-cut stories and pruning verbal crutches WITHOUT "
        "changing speaker meaning.\n\n"
        "MANDATORY EDITORIAL RULES:\n"
        "1. COMPLETE, SELF-CONTAINED MULTI-CUT STORIES: Open on a clear, high-stakes hook "
        "(never greetings or mid-sentence fragments) and end on a resolved punchline.\n"
        f"2. SURGICAL PRUNING (`drop_ranges`): Prune {lang_name} verbal crutches "
        f"({fillers_sample}), false starts, and redundant hedges without dropping negations, "
        "numbers, or core subjects.\n"
        f"3. HOOK TITLE (`hook_title_ckb`): {profile.hook_instruction_block}\n"
        "4. CONTENT-AWARE VISUAL CUES (`visual_cues`): Emit 2-4 concrete visual cues anchored "
        "to exact `anchor_word_idx` values inside `keep_spans`.\n"
        "Return ONLY valid JSON matching the exact schema."
    )


def _story_refiner_system_prompt(profile: LanguageProfile) -> str:
    if profile.code == "ckb":
        return STORY_REFINER_SYSTEM_PROMPT
    lang_name = _language_display_name(profile)
    fillers_sample = ", ".join(f"`{t}`" for t in sorted(profile.filler_tokens)[:8])
    return (
        f"You are the Line-by-Line {lang_name} Master Short-Form Editor (Pass 2).\n"
        "You receive ONE candidate multi-cut story with exact original word indices (`idx:word`). "
        "Perform surgical word-level polish WITHOUT altering speaker meaning or grammar:\n"
        "1. STUMBLES & FALSE STARTS (`kind: 'stumble'`): Drop verbal restarts and duplicated "
        "slips.\n"
        f"2. {lang_name.upper()} FILLER CRUTCHES (`kind: 'filler'`): Catch crutches like "
        f"{fillers_sample}.\n"
        "3. DILUTING HEDGES (`kind: 'redundant_clause'`): Drop rambling filler clauses.\n"
        "4. STRICT MEANING GUARD: NEVER drop negations, numbers, names, grammatical connectors, "
        "or words anchoring a nominated visual cue.\n"
        "5. HOOK TITLE (`hook_title_ckb`): " + profile.hook_instruction_block + "\n"
        "6. COLD-OPEN CLIMAX TEASER (`cold_open_start_word_idx`, `cold_open_end_word_idx`): "
        "For `shortlist-*` clips return `-1` for both. Otherwise return a complete 2.0-3.8s "
        "self-contained punchline from later in the story, or `-1` for both.\n"
        "7. VISUAL CUES (`visual_cues`): Keep or upgrade 2-4 concrete visual cues.\n"
        "Return ONLY valid JSON matching the schema."
    )


def _block_multicut_system_prompt(profile: LanguageProfile) -> str:
    if profile.code == "ckb":
        return _BLOCK_MULTICUT_SYSTEM_PROMPT
    lang_name = _language_display_name(profile)
    return (
        f"You are the Lead {lang_name} Short-Form Video Editor (Multimodal Transcript DOM).\n"
        "You receive a podcast chapter packed into numbered spoken blocks "
        "`[B00 | mm:ss-mm:ss | Xs]` annotated with acoustic delivery cues (`[ENERGY:HIGH]`, "
        "`[BURST]`, `[PEAK: ...]`, `[FAST]`, `[RESET]`) and narrative cues.\n"
        "Craft complete, self-contained viral multi-cut reels sized adaptively within the "
        "prompt's target duration window.\n"
        "MANDATORY RULES:\n"
        "1. Fill `edit_plan_en` (2 short sentences) explaining why this story wins.\n"
        "2. Skip podcast greetings, host small-talk, and trailing host questions.\n"
        "3. Start on a clear, self-contained opening block and end on a resolved punchline.\n"
        "4. Set `cold_open_block_id` to a punchy 1.8-4.0s complete-sentence climax block inside "
        "`keep_block_ids` (not the first block), or -1 if none.\n"
        f"5. Hook title (`hook_title_ckb`): {profile.hook_instruction_block} "
        "MUST be a punchy 4-7 word headline, NEVER a full sentence > 8 words.\n"
        "6. Respond with ONLY valid JSON matching:\n"
        '{"stories":[{"edit_plan_en":"...","story_id":"s1","hook_title_ckb":"...",'
        '"keep_block_ids":[10,12,15,16],"cold_open_block_id":16,'
        '"stat_cues":[{"block_id":12,"stat_hero":"20%","label_ckb":"..."}],'
        '"viral_score":0.95,"rationale_ckb":"..."}]}'
    )


def _format_prosody_peak_tag(
    s_ms: int, e_ms: int, prosody_peaks: Sequence[ProsodyHighlightPeak]
) -> str:
    """Return concise ``[PEAK: ...]`` tag for the strongest peak overlapping ``[s_ms, e_ms)``."""
    if not prosody_peaks:
        return ""
    hi_ms = max(e_ms, s_ms + 1)
    best: ProsodyHighlightPeak | None = None
    for peak in prosody_peaks:
        if peak.end_ms <= s_ms or peak.start_ms >= hi_ms:
            continue
        if best is None or peak.composite_score > best.composite_score:
            best = peak
    if best is None:
        return ""
    lbl = ",".join(best.tags[:2]) if best.tags else "prosody"
    return f"[PEAK: {lbl} {best.composite_score:.2f}]"


def _format_indexed_episode_transcript(
    words: Sequence[Word],
    *,
    audio_wav: Path | None = None,
    pulse_annotations: Sequence[tuple[int, int, str]] = (),
    prosody_peaks: Sequence[ProsodyHighlightPeak] = (),
) -> str:
    """Format episode words with indices, pauses, Stage 0 WAV peaks, and visual/audio pulse tags."""
    chunks: list[tuple[int, int, list[str], int]] = []
    buf: list[str] = []
    line_start_ms = words[0].start_ms if words else 0
    line_end_ms = words[0].end_ms if words else 0
    for idx, w in enumerate(words):
        gap_ms = (w.start_ms - words[idx - 1].end_ms) if idx > 0 else 0
        if idx > 0 and gap_ms >= 600 and buf:
            chunks.append((line_start_ms, line_end_ms, buf, gap_ms))
            buf = []
            line_start_ms = w.start_ms
        buf.append(f"{idx}:{w.w}")
        line_end_ms = w.end_ms
        if len(buf) >= 22:
            next_gap = (words[idx + 1].start_ms - w.end_ms) if idx + 1 < len(words) else 0
            chunks.append((line_start_ms, line_end_ms, buf, next_gap))
            buf = []
            if idx + 1 < len(words):
                line_start_ms = words[idx + 1].start_ms
    if buf:
        chunks.append((line_start_ms, line_end_ms, buf, 0))

    high_energy_lines: set[int] = set()
    if audio_wav is not None and chunks:
        win_start_ms = min(s_ms for s_ms, _, _, _ in chunks)
        win_end_ms = max(e_ms for _, e_ms, _, _ in chunks)
        pcm_slice = _load_pcm16_mono_slice(audio_wav, win_start_ms, win_end_ms)
        if pcm_slice is not None:
            samples, sr, offset_ms = pcm_slice
            energies = [
                _line_rms(samples, sr, s_ms - offset_ms, e_ms - offset_ms)
                for s_ms, e_ms, _, _ in chunks
            ]
            nonzero = sorted(e for e in energies if e > 0.0)
            if nonzero:
                median_e = nonzero[len(nonzero) // 2]
                p80_e = nonzero[min(len(nonzero) - 1, int(len(nonzero) * 0.80))]
                thresh = max(p80_e, median_e * 1.30)
                high_energy_lines = {i for i, e in enumerate(energies) if e >= thresh}

    lines: list[str] = []
    last_scene_tag: str = ""
    for c_idx, (s_ms, e_ms, toks, gap_after) in enumerate(chunks):
        mm, ss = divmod(s_ms // 1000, 60)
        tags: list[str] = []
        if c_idx in high_energy_lines:
            tags.append("[ENERGY:HIGH]")
        if prosody_peaks:
            peak_tag = _format_prosody_peak_tag(s_ms, e_ms, prosody_peaks)
            if peak_tag:
                tags.append(peak_tag)
        if pulse_annotations:
            chunk_pulse_labels: list[str] = []
            scene_label = ""
            for p_s, p_e, p_lbl in pulse_annotations:
                if p_e <= s_ms or p_s >= max(e_ms, s_ms + 1):
                    continue
                clean_lbl = " ".join(p_lbl.split()).strip()
                if not clean_lbl:
                    continue
                if clean_lbl.startswith("SCENE:"):
                    if not scene_label:
                        scene_label = clean_lbl
                elif clean_lbl not in chunk_pulse_labels:
                    chunk_pulse_labels.append(clean_lbl)
            for lbl in chunk_pulse_labels[:2]:
                tags.append(f"[{lbl}]")
            if scene_label and scene_label != last_scene_tag:
                tags.append(f"[{scene_label}]")
                last_scene_tag = scene_label
        tag_str = (" " + " ".join(tags)) if tags else ""
        pause = f" [PAUSE:{gap_after / 1000.0:.1f}s]" if gap_after >= 900 else ""
        lines.append(f"({mm:02d}:{ss:02d}){tag_str} " + " ".join(toks) + pause)
    return "\n".join(lines)


def _validate_recipe_word_bounds(words: Sequence[Word], recipe: MultiCutStoryRecipe) -> None:
    """Fail-stop with StoryEditorError if any keep_span, drop_range, or cold_open is OOB."""
    n_words = len(words)
    for idx, sp in enumerate(recipe.keep_spans):
        if sp.start_word_idx < 0 or sp.end_word_idx >= n_words:
            raise StoryEditorError(
                f"keep_spans[{idx}] ({sp.start_word_idx}..{sp.end_word_idx}) "
                f"out of bounds for {n_words} words"
            )
    for idx, dr in enumerate(recipe.drop_ranges):
        if dr.start_word_idx < 0 or dr.end_word_idx >= n_words:
            raise StoryEditorError(
                f"drop_ranges[{idx}] ({dr.start_word_idx}..{dr.end_word_idx}) "
                f"out of bounds for {n_words} words"
            )
    if recipe.cold_open_span is not None:
        co = recipe.cold_open_span
        if co.start_word_idx < 0 or co.end_word_idx >= n_words:
            raise StoryEditorError(
                f"cold_open_span ({co.start_word_idx}..{co.end_word_idx}) "
                f"out of bounds for {n_words} words"
            )


def trim_recipe_to_max_duration(
    words: Sequence[Word],
    recipe: MultiCutStoryRecipe,
    max_duration_ms: int,
    *,
    min_duration_ms: int = 22_000,
    reserve_ms: int = 0,
    language: str = "ckb",
) -> MultiCutStoryRecipe:
    """Trim an oversized story recipe backwards to a clean clause boundary (D-425).

    Preserves the opening hook and narrative spine while clipping trailing beats/clauses so
    the assembled reel (including any cold-open reserve) stays within ``max_duration_ms``
    without cutting mid-clause or breaking an ezafe modifier.
    """
    if not words or not recipe.keep_spans or max_duration_ms <= 0:
        return recipe
    _validate_recipe_word_bounds(words, recipe)
    lang_profile = _resolve_story_language_profile(language, words)
    is_ckb = lang_profile.code == "ckb"
    avail_ms = max(1, max_duration_ms - max(0, reserve_ms))
    eff_min = min(max(0, min_duration_ms), avail_ms)
    budget_ms = avail_ms
    cur_dur = _estimate_kept_duration_ms(words, recipe.keep_spans, recipe.drop_ranges)
    if cur_dur <= budget_ms:
        return recipe

    n_words = len(words)
    dropped: set[int] = set()
    for dr in recipe.drop_ranges:
        dropped.update(range(dr.start_word_idx, dr.end_word_idx + 1))

    surviving: list[tuple[int, int]] = []
    for sp_idx, sp in enumerate(recipe.keep_spans):
        for wi in range(sp.start_word_idx, min(sp.end_word_idx + 1, n_words)):
            if wi not in dropped:
                surviving.append((sp_idx, wi))
    if len(surviving) < 6:
        return recipe

    raw_floor = eff_min + 1_500 if eff_min >= 28_000 else int(eff_min * 0.78)
    floor_ms = min(budget_ms, max(16_000, raw_floor) if eff_min >= 20_000 else raw_floor)

    def _build_prefix(
        sp_idx: int, end_wi: int
    ) -> tuple[tuple[WordSpan, ...], tuple[DropRange, ...]]:
        prefix_spans = (
            *recipe.keep_spans[:sp_idx],
            WordSpan(
                recipe.keep_spans[sp_idx].start_word_idx,
                end_wi,
                recipe.keep_spans[sp_idx].role,
            ),
        )
        kept_set: set[int] = set()
        for sp in prefix_spans:
            kept_set.update(range(sp.start_word_idx, sp.end_word_idx + 1))
        prefix_drops = tuple(
            dr
            for dr in recipe.drop_ranges
            if all(wi in kept_set for wi in range(dr.start_word_idx, dr.end_word_idx + 1))
        )
        return prefix_spans, prefix_drops

    def _finalize(
        spans_out: tuple[WordSpan, ...], drops_out: tuple[DropRange, ...]
    ) -> MultiCutStoryRecipe:
        kept_set: set[int] = set()
        for sp in spans_out:
            kept_set.update(range(sp.start_word_idx, sp.end_word_idx + 1))
        dropped_out: set[int] = set()
        for dr in drops_out:
            dropped_out.update(range(dr.start_word_idx, dr.end_word_idx + 1))
        cues_out = tuple(
            vc
            for vc in recipe.visual_cues
            if vc.anchor_word_idx in kept_set and vc.anchor_word_idx not in dropped_out
        )
        co_out = recipe.cold_open_span
        if co_out is not None and not all(
            wi in kept_set for wi in range(co_out.start_word_idx, co_out.end_word_idx + 1)
        ):
            co_out = None
        return replace(
            recipe,
            keep_spans=spans_out,
            drop_ranges=drops_out,
            visual_cues=cues_out,
            cold_open_span=co_out,
        )

    best_pause_cand: tuple[tuple[WordSpan, ...], tuple[DropRange, ...]] | None = None
    best_clean_cand: tuple[tuple[WordSpan, ...], tuple[DropRange, ...]] | None = None
    for pos in range(len(surviving) - 2, 3, -1):
        sp_idx, wi = surviving[pos]
        sp = recipe.keep_spans[sp_idx]
        spans_c, drops_c = _build_prefix(sp_idx, wi)
        est_c = _estimate_kept_duration_ms(words, spans_c, drops_c)
        if est_c > budget_ms:
            continue
        if est_c < floor_ms:
            break
        tok = words[wi].w.strip(_HOOK_EDGE)
        if is_ckb:
            if tok in _TRAILING_CATAPHORIC_VERBS:
                continue
            if (
                _ends_on_unclosed_conditional(words, sp.start_word_idx, wi, dropped=dropped)
                is not None
            ):
                continue
            if _is_clean_clause_end(words, wi, sp.start_word_idx, language="ckb"):
                return _finalize(spans_c, drops_c)
            if best_pause_cand is None and tok not in _DANGLING_ENDING_TAILS:
                next_wi = surviving[pos + 1][1]
                gap_ms = max(0, words[next_wi].start_ms - words[wi].end_ms)
                if gap_ms >= 280 or words[wi].w.rstrip().endswith((".", "!", "؟", "?", "؛", "،")):
                    best_pause_cand = (spans_c, drops_c)
        else:
            if not _is_clean_clause_end(words, wi, sp.start_word_idx, language=lang_profile.code):
                continue
            if words[wi].w.rstrip("""'"»”’)]""").endswith(tuple(_HOOK_TERMINAL)):
                return _finalize(spans_c, drops_c)
            if best_pause_cand is None:
                next_wi = surviving[pos + 1][1]
                gap_ms = max(0, words[next_wi].start_ms - words[wi].end_ms)
                if gap_ms >= 280 or words[wi].w.rstrip().endswith((";", ",", "؛", "،")):
                    best_pause_cand = (spans_c, drops_c)
            if best_clean_cand is None:
                best_clean_cand = (spans_c, drops_c)

    if best_pause_cand is not None:
        return _finalize(best_pause_cand[0], best_pause_cand[1])
    if best_clean_cand is not None:
        return _finalize(best_clean_cand[0], best_clean_cand[1])
    return recipe


def _estimate_kept_duration_ms(
    words: Sequence[Word],
    keep_spans: Sequence[WordSpan],
    drop_ranges: Sequence[DropRange],
) -> int:
    n_words = len(words)
    for idx, sp in enumerate(keep_spans):
        if sp.start_word_idx < 0 or sp.end_word_idx >= n_words:
            raise StoryEditorError(
                f"keep_spans[{idx}] ({sp.start_word_idx}..{sp.end_word_idx}) "
                f"out of bounds for {n_words} words"
            )
    dropped: set[int] = set()
    for dr in drop_ranges:
        dropped.update(range(dr.start_word_idx, dr.end_word_idx + 1))
    total = 0
    for sp in keep_spans:
        kept_indices = [
            i for i in range(sp.start_word_idx, sp.end_word_idx + 1) if i not in dropped
        ]
        if not kept_indices:
            continue
        # Estimate surviving run durations cleanly.
        run_s = kept_indices[0]
        prev = kept_indices[0]
        for idx in kept_indices[1:]:
            if idx == prev + 1:
                prev = idx
            else:
                total += max(120, words[prev].end_ms - words[run_s].start_ms)
                run_s = prev = idx
        total += max(120, words[prev].end_ms - words[run_s].start_ms)
    return total


def _parse_and_validate_recipes(
    payload: Mapping[str, Any],
    words: Sequence[Word],
    *,
    max_stories: int,
    min_duration_ms: int,
    max_duration_ms: int,
    language: str = "ckb",
) -> tuple[MultiCutStoryRecipe, ...]:
    raw_stories = payload.get("stories")
    if not isinstance(raw_stories, list):
        raise StoryEditorError("Story Architect returned invalid stories")
    if not raw_stories:
        raise _NoStory("Story Architect returned zero stories")

    n_words = len(words)
    parsed: list[MultiCutStoryRecipe] = []
    for s_idx, item in enumerate(raw_stories):
        if not isinstance(item, Mapping):
            continue
        story_id = str(item.get("story_id") or f"story-{s_idx + 1:02d}").strip()
        hook_title = str(item.get("hook_title_ckb") or "").strip()
        rationale = str(item.get("rationale_ckb") or "").strip()
        try:
            viral_score = float(item.get("viral_score", 0.8))
        except (TypeError, ValueError):
            viral_score = 0.8
        if not hook_title:
            continue

        raw_keeps = item.get("keep_spans")
        if not isinstance(raw_keeps, list) or not raw_keeps:
            continue
        keeps: list[WordSpan] = []
        used_words: set[int] = set()
        for ks in raw_keeps:
            if not isinstance(ks, Mapping):
                continue
            s_w = ks.get("start_word_idx")
            e_w = ks.get("end_word_idx")
            role_raw = str(ks.get("role", "setup")).strip()
            if type(s_w) is not int or type(e_w) is not int:
                continue
            s_clamped = max(0, min(n_words - 1, s_w))
            e_clamped = max(s_clamped, min(n_words - 1, e_w))
            role: StoryBeatRole = role_raw if role_raw in _VALID_ROLES else "setup"  # type: ignore[assignment]
            # Prevent duplicate word indices across beats in the same story.
            if any(wi in used_words for wi in range(s_clamped, e_clamped + 1)):
                continue
            used_words.update(range(s_clamped, e_clamped + 1))
            keeps.append(WordSpan(start_word_idx=s_clamped, end_word_idx=e_clamped, role=role))
        if not keeps:
            continue
        # Merge touching spans separated by <= 2 words so `beats` reports genuine multi-cut jumps.
        merged_keeps: list[WordSpan] = [keeps[0]]
        gap_drops: list[DropRange] = []
        for sp in keeps[1:]:
            prev_sp = merged_keeps[-1]
            gap_n = sp.start_word_idx - prev_sp.end_word_idx - 1
            if 0 <= gap_n <= 2:
                if gap_n > 0:
                    for gi in range(prev_sp.end_word_idx + 1, sp.start_word_idx):
                        used_words.add(gi)
                    gap_drops.append(
                        DropRange(
                            start_word_idx=prev_sp.end_word_idx + 1,
                            end_word_idx=sp.start_word_idx - 1,
                            kind="filler",
                            reason="absorbed touching span gap",
                        )
                    )
                merged_keeps[-1] = WordSpan(
                    start_word_idx=prev_sp.start_word_idx,
                    end_word_idx=sp.end_word_idx,
                    role=prev_sp.role,
                )
            else:
                merged_keeps.append(sp)
        keeps = merged_keeps

        drops: list[DropRange] = list(gap_drops)
        raw_drops = item.get("drop_ranges")
        if isinstance(raw_drops, list):
            for dr in raw_drops:
                if not isinstance(dr, Mapping):
                    continue
                ds = dr.get("start_word_idx")
                de = dr.get("end_word_idx")
                kind_raw = str(dr.get("kind", "filler")).strip()
                reason = str(dr.get("reason", "")).strip()
                if type(ds) is not int or type(de) is not int or de < ds:
                    continue
                if not (0 <= ds <= de < n_words):
                    continue
                # Only keep drop ranges that lie inside the selected keep_spans.
                if not all(wi in used_words for wi in range(ds, de + 1)):
                    continue
                kind: DropKind = kind_raw if kind_raw in _VALID_DROP_KINDS else "filler"  # type: ignore[assignment]
                drops.append(
                    DropRange(start_word_idx=ds, end_word_idx=de, kind=kind, reason=reason)
                )

        # Guard: never drop > 45% of words in a story (protects against runaway pruning).
        dropped_set: set[int] = set()
        for dr in drops:
            dropped_set.update(range(dr.start_word_idx, dr.end_word_idx + 1))
        if len(used_words) - len(dropped_set) < 12:
            drops = []
            dropped_set = set()

        est_dur = _estimate_kept_duration_ms(words, keeps, drops)
        if est_dur < max(18_000, int(min_duration_ms * 0.78)) or est_dur > int(
            max_duration_ms * 1.45
        ):
            continue
        if est_dur > max_duration_ms:
            trimmed_probe = trim_recipe_to_max_duration(
                words,
                MultiCutStoryRecipe(
                    story_id=story_id,
                    hook_title_ckb=hook_title,
                    viral_score=max(0.0, min(1.0, viral_score)),
                    rationale_ckb=rationale,
                    keep_spans=tuple(keeps),
                    drop_ranges=tuple(drops),
                    visual_cues=(),
                ),
                max_duration_ms,
                min_duration_ms=min_duration_ms,
                language=language,
            )
            keeps = list(trimmed_probe.keep_spans)
            drops = list(trimmed_probe.drop_ranges)
            used_words = {
                wi for sp in keeps for wi in range(sp.start_word_idx, sp.end_word_idx + 1)
            }
            dropped_set = {
                wi for dr in drops for wi in range(dr.start_word_idx, dr.end_word_idx + 1)
            }
            est_dur = _estimate_kept_duration_ms(words, keeps, drops)
            if est_dur < max(18_000, int(min_duration_ms * 0.78)) or est_dur > int(
                max_duration_ms * 1.35
            ):
                continue

        cues: list[VisualCue] = []
        raw_cues = item.get("visual_cues")
        if isinstance(raw_cues, list):
            for vc in raw_cues:
                if not isinstance(vc, Mapping):
                    continue
                anchor = vc.get("anchor_word_idx")
                dur = vc.get("duration_ms", 2600)
                layout_raw = str(vc.get("layout", "broll_pip")).strip()
                query_en = str(vc.get("query_en", "")).strip()
                stat_hero = str(vc.get("stat_hero", "")).strip()
                label_ckb = str(vc.get("label_ckb", "")).strip()
                if type(anchor) is not int or anchor not in used_words or anchor in dropped_set:
                    continue
                if not query_en:
                    continue
                dur_int = max(1_500, min(5_000, int(dur) if type(dur) is int else 2_600))
                layout: VisualCueLayout = (
                    layout_raw if layout_raw in _VALID_CUE_LAYOUTS else "broll_pip"  # type: ignore[assignment]
                )
                cues.append(
                    VisualCue(
                        anchor_word_idx=anchor,
                        duration_ms=dur_int,
                        layout=layout,
                        query_en=query_en,
                        stat_hero=stat_hero,
                        label_ckb=label_ckb,
                    )
                )

        cold_open_span: WordSpan | None = None
        raw_co = item.get("cold_open_span")
        if isinstance(raw_co, Mapping):
            co_s = raw_co.get("start_word_idx")
            co_e = raw_co.get("end_word_idx")
            if type(co_s) is int and type(co_e) is int and 0 <= co_s <= co_e < n_words:
                co_dur = words[co_e].end_ms - words[co_s].start_ms
                # Accept punchy 1.4-4.5 s climax teasers that don't trivially repeat beat 0.
                if (
                    1_400 <= co_dur <= 4_500
                    and (co_e - co_s + 1) >= 3
                    and co_s != keeps[0].start_word_idx
                ):
                    cold_open_span = WordSpan(
                        start_word_idx=co_s, end_word_idx=co_e, role="cold_open"
                    )

        max_cues = max(5, min(10, max_duration_ms // 25_000))
        parsed.append(
            MultiCutStoryRecipe(
                story_id=story_id,
                hook_title_ckb=hook_title,
                keep_spans=tuple(keeps),
                drop_ranges=tuple(drops),
                visual_cues=tuple(cues[:max_cues]),
                rationale_ckb=rationale,
                viral_score=viral_score,
                cold_open_span=cold_open_span,
            )
        )

    if not parsed:
        raise _NoStory(
            "Story Architect returned no valid stories within duration & word-index bounds"
        )

    return _distinct_recipes(parsed, max_stories)


def _distinct_recipes(
    parsed: list[MultiCutStoryRecipe], max_stories: int
) -> tuple[MultiCutStoryRecipe, ...]:
    parsed.sort(key=lambda r: -r.viral_score)
    selected: list[MultiCutStoryRecipe] = []
    chosen_word_sets: list[set[int]] = []
    for rec in parsed:
        rec_words: set[int] = set()
        for sp in rec.keep_spans:
            rec_words.update(range(sp.start_word_idx, sp.end_word_idx + 1))
        if any(
            len(rec_words & prev) / max(1, min(len(rec_words), len(prev))) > 0.40
            for prev in chosen_word_sets
        ):
            continue
        selected.append(rec)
        chosen_word_sets.append(rec_words)
        if len(selected) >= max_stories:
            break

    return tuple(selected)


class _LocalTimeout(StoryEditorError):
    """A transient local model timeout."""


class _ContextLimit(StoryEditorError):
    """The local provider explicitly rejected the prompt length."""


class _NoStory(StoryEditorError):
    """A window contained no valid nomination."""


def _episode_recipe(recipe: MultiCutStoryRecipe, offset: int) -> MultiCutStoryRecipe:
    def move(span: WordSpan) -> WordSpan:
        return replace(
            span,
            start_word_idx=offset + span.start_word_idx,
            end_word_idx=offset + span.end_word_idx,
        )

    return replace(
        recipe,
        story_id=f"w{offset}-{recipe.story_id}",
        keep_spans=tuple(move(span) for span in recipe.keep_spans),
        cold_open_span=move(recipe.cold_open_span) if recipe.cold_open_span else None,
        drop_ranges=tuple(
            replace(
                r, start_word_idx=offset + r.start_word_idx, end_word_idx=offset + r.end_word_idx
            )
            for r in recipe.drop_ranges
        ),
        visual_cues=tuple(
            replace(c, anchor_word_idx=offset + c.anchor_word_idx) for c in recipe.visual_cues
        ),
    )


def _adaptive_story_budget_guidance(min_duration_ms: int, max_duration_ms: int) -> str:
    """Compute adaptive word-count and beat-count prompt guidance from duration bounds."""
    min_s = min_duration_ms / 1000.0
    max_s = max_duration_ms / 1000.0
    min_words = max(45, int(round(min_s * 2.5)))
    max_words = max(min_words + 40, int(round(max_s * 3.0)))
    max_beats = max(4, min(10, int(round(max_s / 15.0))))
    depth_note = (
        f"Size each video adaptively to the subject's natural depth: keep tight punchy subjects "
        f"concise (30-55s), and let rich multi-beat narratives breathe up to {max_s:.0f}s when "
        "the arc earns it; NEVER pad with filler and NEVER cut off a rich story early."
        if max_duration_ms > 65_000
        else "Size each video adaptively to the subject's natural depth; NEVER pad with filler "
        "and NEVER cut off a rich story early."
    )
    return (
        f"Target edited duration per story (AFTER subtracting drop_ranges): "
        f"{min_s:.0f}s to {max_s:.0f}s "
        f"(aim for {min_words}-{max_words} kept words across 2-{max_beats} beats per story). "
        f"{depth_note}"
    )


def plan_episode_multicut_stories(
    words: Sequence[Word],
    *,
    backend: StoryBackend,
    max_stories: int = 3,
    min_duration_ms: int = 26_000,
    max_duration_ms: int = 55_000,
    audio_wav: Path | None = None,
    pulse_annotations: Sequence[tuple[int, int, str]] = (),
    prosody_peaks: Sequence[ProsodyHighlightPeak] = (),
    language: str = "ckb",
    model_id: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    transport: Transport | None = None,
    checkpoint_dir: Path | None = None,
) -> tuple[MultiCutStoryRecipe, ...]:
    """Plan non-contiguous semantic multi-cut stories across an entire episode transcript."""
    if not words:
        raise StoryEditorError("Cannot plan multi-cut stories from an empty transcript")
    if max_stories < 1:
        raise StoryEditorError(f"max_stories must be >= 1, got {max_stories}")
    lang_profile = _resolve_story_language_profile(language, words)
    lang_header = _language_display_name(lang_profile).upper()

    cache_endpoint: str | None = None
    cache_model: str | None = None
    if checkpoint_dir is not None:
        checkpoint_dir.mkdir(parents=True, exist_ok=True)
        if backend == "local-omni":
            base_url = (
                (base_url or os.environ.get(OMNI_URL_ENV) or DEFAULT_OMNI_URL).strip().rstrip("/")
            )
            model_id = _resolve_local_model(
                base_url, model_id, transport or _make_story_transport(DEFAULT_OMNI_TIMEOUT_S)
            )
            cache_endpoint = base_url
            cache_model = model_id
        else:
            cache_endpoint = API_ROOT
            cache_model = (
                model_id.strip() if model_id and model_id.strip() else DEFAULT_STORY_ARCHITECT_MODEL
            )

    total_episode_words = len(words)
    duration_guidance = _adaptive_story_budget_guidance(min_duration_ms, max_duration_ms)

    def nominate(
        win_words: Sequence[Word],
        win_max_stories: int,
        compact: bool,
        *,
        window_start: int,
        window_end: int,
    ) -> tuple[MultiCutStoryRecipe, ...]:
        ep_dur_s = (win_words[-1].end_ms - win_words[0].start_ms) / 1000.0
        indexed_text = _format_indexed_episode_transcript(
            win_words,
            audio_wav=audio_wav,
            pulse_annotations=pulse_annotations,
            prosody_peaks=prosody_peaks,
        )
        user_prompt = (
            f"Source section duration: {ep_dur_s:.1f} s "
            f"({len(win_words)} total words, indices 0..{len(win_words) - 1}).\n"
            f"Return {win_max_stories} distinct non-overlapping viral multi-cut stories in "
            "`stories` (spread across early, middle, and late sections of the transcript).\n"
            f"{duration_guidance}\n\n"
            f"INDEXED {lang_header} TRANSCRIPT:\n{indexed_text}\n"
        )

        system = _story_architect_system_prompt(lang_profile, compact=compact)
        schema = _NOMINATION_SCHEMA if compact else MULTICUT_EPISODE_SCHEMA
        cache_file = None
        if checkpoint_dir is not None:
            signature = json.dumps(
                [
                    backend,
                    cache_endpoint,
                    cache_model,
                    window_start,
                    window_end,
                    total_episode_words,
                    min_duration_ms,
                    max_duration_ms,
                    win_max_stories,
                    schema,
                    system,
                    user_prompt,
                    [(w.w, w.start_ms, w.end_ms) for w in win_words],
                ],
                ensure_ascii=False,
            )
            cache_file = (
                checkpoint_dir / f"{backend}-{hashlib.sha256(signature.encode()).hexdigest()}.json"
            )

        def validate(payload: Mapping[str, Any]) -> tuple[MultiCutStoryRecipe, ...]:
            return _parse_and_validate_recipes(
                payload,
                win_words,
                max_stories=win_max_stories,
                min_duration_ms=min_duration_ms,
                max_duration_ms=max_duration_ms,
                language=lang_profile.code,
            )

        if cache_file is not None and cache_file.is_file():
            try:
                saved = json.loads(cache_file.read_text(encoding="utf-8"))
            except (ValueError, UnicodeError):
                saved = None
            if isinstance(saved, dict):
                if saved.get("stories") == []:
                    raise _NoStory("No story nominated in this source section")
                try:
                    return validate(saved)
                except StoryEditorError:
                    pass
        payload, _ = _call_structured_llm(
            backend=backend,
            system_prompt=system,
            user_prompt=user_prompt,
            schema=schema,
            schema_name="hawedit_local_nomination" if compact else "hawedit_v11_multicut_episode",
            model_id=model_id,
            default_gemini_model=DEFAULT_STORY_ARCHITECT_MODEL,
            api_key=api_key,
            base_url=base_url,
            transport=transport,
            local_max_tokens=700 if compact else 4096,
            gemini_thinking_budget=DEFAULT_GEMINI_STORY_THINKING_BUDGET,
        )
        selected = () if payload.get("stories") == [] else validate(payload)
        if cache_file is not None:
            with tempfile.NamedTemporaryFile(dir=cache_file.parent, delete=False) as temp:
                staged = Path(temp.name)
            try:
                staged.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                staged.replace(cache_file)
            finally:
                staged.unlink(missing_ok=True)
        if not selected:
            raise _NoStory("No story nominated in this source section")
        return selected

    start = 0
    max_window_words = (
        GEMINI_MAX_WINDOW_WORDS if backend == "gemini" else LOCAL_OMNI_MAX_WINDOW_WORDS
    )
    overlap_cap = (
        GEMINI_WINDOW_OVERLAP_WORDS if backend == "gemini" else LOCAL_OMNI_WINDOW_OVERLAP_WORDS
    )
    window_size = min(max_window_words, len(words))
    nominations: list[MultiCutStoryRecipe] = []
    while start < len(words):
        end = min(start + window_size, len(words))
        whole_episode = start == 0 and end == len(words)
        try:
            compact = backend == "local-omni" and not whole_episode
            count = 1 if compact else (max_stories if whole_episode else min(3, max_stories))
            local = nominate(
                words[start:end],
                count,
                compact,
                window_start=start,
                window_end=end,
            )
            if whole_episode:
                return local
            nominations.extend(_episode_recipe(story, start) for story in local)
        except (_LocalTimeout, _ContextLimit):
            if end - start <= 200:
                raise
            window_size = max(200, (end - start) // 2)
            continue
        except _NoStory:
            if whole_episode:
                raise
        if end == len(words):
            break
        start = end - min(overlap_cap, window_size // 3)
    if not nominations:
        raise _NoStory("No episode window produced a valid source-grounded story")
    return _distinct_recipes(nominations, max_stories)


_DOM_STAT_MARKERS: Final[frozenset[str]] = CKB_STAT_MARKERS
_DOM_META_MARKERS: Final[frozenset[str]] = CKB_META_PODCAST_MARKERS
_DOM_CLIMAX_MARKERS: Final[frozenset[str]] = CKB_CLIMAX_MARKERS
_STAT_IMPACT_CHARS: Final[tuple[str, ...]] = ("%", "٪", "#", "/", "x", "X", "+", "–", "-")
_STAT_IMPACT_UNITS: Final[tuple[str, ...]] = ("ساڵ", "ملیۆن", "ملیار", "هەزار", "ئاست")


def _is_high_impact_stat_hero(hero: str) -> bool:
    """Reject trivial conversational counts like '1' ('1 comment') while keeping #1, 20%, 24/7."""
    h = hero.strip()
    if not h or not any(ch.isdecimal() for ch in h):
        return False
    if any(sym in h for sym in _STAT_IMPACT_CHARS) or any(u in h for u in _STAT_IMPACT_UNITS):
        return True
    digits = "".join(ch for ch in h if ch.isdecimal())
    return bool(digits) and int(digits) >= 5


_DOM_QUESTION_WORDS: Final[frozenset[str]] = frozenset(
    {"بۆچی", "چۆن", "چییە", "چی", "کێ", "کێیە", "کام", "ئایا", "چەند"}
)
_DOM_CONTRAST_MARKERS: Final[frozenset[str]] = frozenset(
    {
        "بەڵام",
        "پێچەوانەوە",
        "ڕاستیدا",
        "نهێنی",
        "هەڵەیە",
        "مەترسی",
        "سەرسوڕهێنەر",
        "جیاوازە",
        "کارەساتە",
        "گرنگترین",
        "باشترین",
        "خراپترین",
    }
)
_DOM_WEAK_OPENERS: Final[frozenset[str]] = frozenset(
    {
        "بەڵام",
        "ئەو",
        "ئەوە",
        "ئەوەی",
        "لەبەر",
        "چونکە",
        "جا",
        "کەواتە",
        "بۆیە",
        "هەروەها",
        "ئەویش",
    }
)
# Sorani connectors immediately AFTER a clip ending that expose a sliced relative clause
# or unfinished explanation (e.g. ending on 'ئاستێکی نوخبە هەیە' right before 'کە باگراوندێکی...').
_CONTINUATION_AFTER_CLIP: Final[frozenset[str]] = frozenset(
    {"کە", "چونکە", "بەڵکو", "بەڵام", "بۆیە"}
)
_COLD_OPEN_META_TOKENS: Final[frozenset[str]] = frozenset(
    {"پرسیارەکە", "پرسیارم", "پۆدکاست", "پۆدکاستە", "پۆدکاستەکە", "ئەڵقەکە", "ئەڵقەکانی"}
)

_BLOCK_MULTICUT_SYSTEM_PROMPT: Final[str] = (
    "You are the Lead Kurdish (Sorani) Short-Form Video Editor (D-396/D-398 Multimodal DOM).\n"
    "You receive a podcast chapter packed into numbered spoken blocks `[B00 | mm:ss-mm:ss | Xs]` "
    "annotated with real acoustic delivery cues (`[ENERGY:HIGH]`, `[BURST]` vocal peak/laughter, "
    "`[FAST]` passionate delivery, `[RESET]` clean topic pause) and narrative cues "
    "(`[QUESTION]`, `[CONTRAST]`, `[CLIMAX]`, `[STAT]`, `[META]`).\n"
    "Craft COMPLETE, SELF-CONTAINED, scroll-stopping viral multi-cut reels sized adaptively "
    "within the prompt's target duration window based on the subject's natural narrative depth "
    "(never pad filler and never cut off a rich story early).\n"
    "MANDATORY RULES:\n"
    "1. First fill `edit_plan_en` (2 short sentences) explaining WHY this moment is the most "
    "emotionally compelling, surprising, or insightful story in the chapter and which boring/"
    "tangent blocks to skip.\n"
    "2. ALWAYS SKIP `[META]` podcast greetings, host small-talk ('پێش پۆدکاستەکەش'), "
    "next-topic transitions ('پێش ئەوەی پرسیارەکە...'), host interruptions, and trailing host "
    "questions.\n"
    "3. SCROLL-STOP OPENING: Start on a `[RESET]` / `[QUESTION]` / `[CONTRAST]` / bold claim "
    "block where the subject is immediately crystal-clear in the first 3 seconds (NEVER open on "
    "an unresolved pronoun or continuation like 'بەڵام', 'بۆیە', 'چونکە', 'ئەوەش').\n"
    "4. EMOTIONAL & INTELLECTUAL PUNCH: Prioritize the GUEST'S substantive insight, story, "
    "surprise, or humor backed by `[BURST]`, `[ENERGY:HIGH]`, `[FAST]`, `[CLIMAX]`, or "
    "contrasting `[STAT]` blocks — NEVER pick 30s of host praise/question that cuts off after "
    "only 1 sentence of the guest's answer.\n"
    "5. MIC-DROP ENDING: End on a COMPLETE, resolved Sorani declarative punchline/verb (NEVER "
    "stop mid-question, mid-enumeration like '2 levels: there is level 1...' without explaining "
    "level 2, right before a relative 'کە' clause, or on a transition to the next question).\n"
    "6. Set `cold_open_block_id` to one punchy 1.8-4.0s COMPLETE-SENTENCE climax block ID inside "
    "`keep_block_ids` (NOT the first block, NEVER a podcast-transition block; or -1 if none).\n"
    "7. Write a crisp 4-7 word COMPLETE Sorani Kurdish (Arabic script) `hook_title_ckb`.\n"
    "8. Respond with ONLY valid JSON (no markdown outside JSON) matching:\n"
    '{"stories":[{"edit_plan_en":"...","story_id":"s1","hook_title_ckb":"...",'
    '"keep_block_ids":[10,12,15,16],"cold_open_block_id":16,'
    '"stat_cues":[{"block_id":12,"stat_hero":"20%","label_ckb":"..."}],'
    '"viral_score":0.95,"rationale_ckb":"..."}]}'
)

_FINALIST_TOURNAMENT_SYSTEM_PROMPT: Final[str] = (
    "You are the Executive Kurdish (Sorani) Social-Media Editor choosing the #1 viral short from "
    "competing chapter finalists of the SAME podcast episode.\n"
    "Compare ALL candidates head-to-head and rate each 0-100 across 4 equal pillars:\n"
    "- Scroll-Stop Hook (0-25): grabs attention in 0-3 s with a clear subject, question, bold "
    "claim, or vivid contrast (penalize starting with 'بەڵام' or generic host compliments).\n"
    "- Emotional / Intellectual Punch (0-25): surprising insight, real stakes, humor, or vocal "
    "energy (`[BURST]`/`[ENERGY:HIGH]`/`[CLIMAX]`) — penalize dry/generic talk.\n"
    "- Self-Contained Clarity (0-25): works 100% standalone; FATAL PENALTY (score <= 35) if it "
    "spends most of the clip on a host question and cuts off right as the guest begins answering, "
    "introduces a list ('2 levels') without explaining all parts, or cuts off right before `کە` "
    "or `چونکە` in `after`.\n"
    "- Payoff & Mic-Drop Ending (0-25): lands cleanly on a complete, satisfying final thought "
    "(penalize trailing questions, topic transitions like 'پێش ئەوەی پرسیارەکە', or abrupt cuts).\n"
    "Differentiate scores sharply (do NOT give everyone 90+). Respond ONLY with JSON mapping "
    'each candidate key (e.g. "c1") to {"score": 0..100, "reason": "short Sorani note"}.'
)


def compute_block_visual_motion(
    video_path: Path,
    words: Sequence[Word],
    *,
    max_blocks_sampled: int = 160,
) -> tuple[float, ...]:
    """Compute zero-VRAM gesture/motion saliency [0.0, 1.0] per Transcript-as-DOM block.

    Samples two downscaled (160x90) grayscale frames per block in strictly monotonic frame order
    over the upper-torso/gesture crop so long Kurdish episodes activate ``[GESTURE:HIGH]`` DOM
    tags and ``retention_loop.visual_motion`` without touching GPU VRAM.
    """
    if not words:
        return ()
    if not video_path.is_file():
        raise StoryEditorError(f"Video file not found for visual motion saliency: {video_path}")
    # Mirror format_episode_transcript_dom block partitioning exactly.
    raw_spans: list[tuple[int, int]] = []
    start = 0
    n_words = len(words)
    for idx, w in enumerate(words):
        gap = (words[idx + 1].start_ms - w.end_ms) if idx + 1 < n_words else 9_999
        span_len = idx - start + 1
        end_here = (
            idx == n_words - 1
            or (span_len >= 8 and gap >= 420)
            or (span_len >= 14 and _is_kurdish_clause_closer(w.w) and gap >= 160)
            or span_len >= 32
        )
        if end_here:
            raw_spans.append((start, idx))
            start = idx + 1

    import cv2
    import numpy as np

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise StoryEditorError(f"Failed to open video for visual motion saliency: {video_path}")
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if fps <= 0.0 or total_frames <= 1:
            raise StoryEditorError(
                f"Invalid video metadata for visual motion saliency ({fps=}, {total_frames=})"
            )
        step = max(1, (len(raw_spans) + max_blocks_sampled - 1) // max(1, max_blocks_sampled))
        raw_scores: list[float] = [0.0] * len(raw_spans)
        sampled_indices = list(range(0, len(raw_spans), step))

        cur_frame = -1

        def _read_gray(frame_idx: int) -> Any | None:
            nonlocal cur_frame
            clamped = max(0, min(total_frames - 1, frame_idx))
            # Advance sequentially via grab() across nearby targets (<=90 frames) so consecutive
            # in-block samples (t0 -> t1 -> t2) skip redundant 4K keyframe GOP seeks.
            if 0 <= cur_frame <= clamped and (clamped - cur_frame) <= 90:
                delta = clamped - cur_frame
                ok = True
                for _ in range(delta + 1):
                    if not cap.grab():
                        ok = False
                        break
                    cur_frame += 1
                ok, bgr = cap.retrieve() if ok else (False, None)
            else:
                cap.set(cv2.CAP_PROP_POS_FRAMES, float(clamped))
                ok, bgr = cap.read()
                cur_frame = clamped + 1
            if not ok or bgr is None:
                return None
            small = cv2.resize(bgr, (160, 90), interpolation=cv2.INTER_AREA)
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            # Focus on central speaker upper-torso + hand-gesture region [y: 18%..90%, x: 15%..85%]
            return gray[16:81, 24:136].astype(np.float32)

        for bid in sampled_indices:
            s_idx, e_idx = raw_spans[bid]
            s_ms = words[s_idx].start_ms
            e_ms = max(s_ms + 300, words[e_idx].end_ms)
            dur_ms = e_ms - s_ms
            t0_ms = s_ms + int(dur_ms * 0.20)
            t1_ms = s_ms + int(dur_ms * 0.50)
            t2_ms = s_ms + int(dur_ms * 0.80)
            f0 = _read_gray(int(round((t0_ms / 1000.0) * fps)))
            f1 = _read_gray(int(round((t1_ms / 1000.0) * fps)))
            f2 = _read_gray(int(round((t2_ms / 1000.0) * fps)))
            diffs: list[float] = []
            if f0 is not None and f1 is not None:
                diffs.append(float(np.mean(np.abs(f1 - f0)) / 18.0))
            if f1 is not None and f2 is not None:
                diffs.append(float(np.mean(np.abs(f2 - f1)) / 18.0))
            if diffs:
                # 18.0 mean absolute luma diff corresponds to strong expressive hand/body motion.
                raw_scores[bid] = round(max(0.0, min(1.0, max(diffs))), 4)

        if step > 1:
            for bid in range(len(raw_spans)):
                if bid % step != 0:
                    raw_scores[bid] = raw_scores[(bid // step) * step]
        return tuple(raw_scores)
    finally:
        cap.release()


def format_episode_transcript_dom(
    words: Sequence[Word],
    *,
    audio_wav: Path | None = None,
    visual_motion_by_block: Sequence[float] | None = None,
    prosody_peaks: Sequence[ProsodyHighlightPeak] = (),
) -> tuple[str, tuple[TranscriptBlock, ...]]:
    """Pack an episode transcript into an acoustic-prosody Transcript-as-DOM list (D-396/D-398)."""
    if not words:
        return "", ()
    raw_spans: list[tuple[int, int]] = []
    start = 0
    n_words = len(words)
    for idx, w in enumerate(words):
        gap = (words[idx + 1].start_ms - w.end_ms) if idx + 1 < n_words else 9_999
        span_len = idx - start + 1
        end_here = (
            idx == n_words - 1
            or (span_len >= 8 and gap >= 420)
            or (span_len >= 14 and _is_kurdish_clause_closer(w.w) and gap >= 160)
            or span_len >= 32
        )
        if end_here:
            raw_spans.append((start, idx))
            start = idx + 1

    high_energy: set[int] = set()
    burst_counts: list[int] = [0] * len(raw_spans)
    excitement_scores: list[float] = [0.0] * len(raw_spans)
    laugh_spans: tuple[tuple[int, int], ...] = ()
    if audio_wav is not None and raw_spans:
        from hawedit.audio_signals import (
            analyze_sentence_audio,
            detect_laughter_and_reaction_spans,
        )

        block_sents = tuple(
            Sentence(words=tuple(words[s : e + 1]), complete=True) for s, e in raw_spans
        )
        a_metrics = analyze_sentence_audio(audio_wav, block_sents)
        laugh_spans = tuple(
            (sp.start_ms, sp.end_ms) for sp in detect_laughter_and_reaction_spans(audio_wav, words)
        )
        if len(a_metrics) == len(raw_spans):
            rms_vals = [m.rms_db for m in a_metrics]
            finite_rms = sorted(v for v in rms_vals if v > -115.0)
            p78_db = (
                finite_rms[min(len(finite_rms) - 1, int(len(finite_rms) * 0.78))]
                if finite_rms
                else 0.0
            )
            for i, m in enumerate(a_metrics):
                if finite_rms and m.rms_db >= p78_db:
                    high_energy.add(i)
                burst_counts[i] = m.peak_burst_count
                excitement_scores[i] = m.excitement_score

    blocks: list[TranscriptBlock] = []
    lines: list[str] = []
    prev_end_ms = 0
    for bid, (s_idx, e_idx) in enumerate(raw_spans):
        s_ms = words[s_idx].start_ms
        e_ms = words[e_idx].end_ms
        dur_s = max(0.2, (e_ms - s_ms) / 1000.0)
        wps = round((e_idx - s_idx + 1) / dur_s, 2)
        pause_before = 0 if bid == 0 else max(0, s_ms - prev_end_ms)
        prev_end_ms = e_ms

        toks = [words[k].w for k in range(s_idx, e_idx + 1)]
        clean_toks = [t.strip(_HOOK_EDGE) for t in toks]
        text = " ".join(toks)
        has_stat = (
            any(
                ct in _DOM_STAT_MARKERS or "%" in t or (ct.isdecimal() and int(ct) >= 10)
                for t, ct in zip(toks, clean_toks, strict=True)
            )
            or "پلەی یەک" in text
            or "پلەی 1" in text
            or "پلەی ١" in text
            or "یەکەم دانە" in text
            or "دوو ئاست" in text
            or "2 ئاست" in text
            or "یەکەم شت" in text
            or "بیست و چوار" in text
            or "24" in text
            or "٢٤" in text
        )
        has_climax = any(ct in _DOM_CLIMAX_MARKERS for ct in clean_toks)
        is_meta = any(ct in _DOM_META_MARKERS for ct in clean_toks)
        has_question = (
            "؟" in text or "?" in text or any(ct in _DOM_QUESTION_WORDS for ct in clean_toks[:6])
        )
        has_contrast = any(ct in _DOM_CONTRAST_MARKERS for ct in clean_toks) or (
            "بە پێچەوانەوە" in text or "لە ڕاستیدا" in text
        )
        hi = bid in high_energy
        bursts = burst_counts[bid]
        excite = excitement_scores[bid]
        raw_motion = (
            float(visual_motion_by_block[bid])
            if visual_motion_by_block is not None and bid < len(visual_motion_by_block)
            else 0.0
        )
        motion = max(0.0, min(1.0, raw_motion)) if math.isfinite(raw_motion) else 0.0
        has_laugh = any(ls < e_ms + 300 and le > s_ms - 100 for ls, le in laugh_spans)
        blocks.append(
            TranscriptBlock(
                block_id=bid,
                start_word_idx=s_idx,
                end_word_idx=e_idx,
                start_ms=s_ms,
                end_ms=e_ms,
                text=text,
                high_energy=hi,
                has_stat=has_stat,
                burst_count=bursts,
                speech_rate_wps=wps,
                pause_before_ms=pause_before,
                excitement_score=excite,
                has_question=has_question,
                has_contrast=has_contrast,
                visual_motion_score=motion,
                has_laugh=has_laugh,
            )
        )
        m0, s0 = divmod(s_ms // 1000, 60)
        m1, s1 = divmod(e_ms // 1000, 60)
        tags = ""
        if hi:
            tags += " [ENERGY:HIGH]"
        if bursts >= 2:
            tags += " [BURST]"
        if has_laugh:
            tags += " [LAUGH]"
        if wps >= 3.2:
            tags += " [FAST]"
        if pause_before >= 650:
            tags += " [RESET]"
        if motion >= 0.70:
            tags += " [GESTURE:HIGH]"
        if has_question:
            tags += " [QUESTION]"
        if has_contrast:
            tags += " [CONTRAST]"
        if has_stat:
            tags += " [STAT]"
        if has_climax:
            tags += " [CLIMAX]"
        if is_meta:
            tags += " [META]"
        if prosody_peaks:
            peak_tag = _format_prosody_peak_tag(s_ms, e_ms, prosody_peaks)
            if peak_tag:
                tags += f" {peak_tag}"
        lines.append(
            f"[B{bid:02d} | {m0:02d}:{s0:02d}-{m1:02d}:{s1:02d} | "
            f"{(e_ms - s_ms) / 1000.0:.1f}s]{tags} {text}"
        )
    return "\n".join(lines), tuple(blocks)


_WORD_BOUNDARY_SURGEON_PROMPT: Final[str] = (
    "You are a Senior Central Kurdish (Sorani) Broadcast Story Surgeon.\n"
    "Given ONE candidate podcast story with exact `idx:word` tokens, surgically polish its EXACT "
    "start word, end word, cold-open teaser, Kurdish headline, and numeric Stat Cards.\n"
    "MANDATORY RULES:\n"
    "1. `start_word_idx`: MUST start cleanly on the FIRST word of a complete topic-opening "
    "sentence where the subject is immediately clear (NEVER start on a floating adverb or "
    "pronounless predicate like 'زۆر زۆر بە وردی پرسیار...' whose subject appeared earlier — "
    "walk back to the topic-opening sentence!). If a host asks a fresh topic question "
    "within the first 25 words (e.g. 'ئێستا لە دنیایە... بە پلەی 1... یەکەم دانە چییە؟') followed "
    "by a complete answer, START on that host question so ZERO tail from the previous topic leaks "
    "into the opening! Never drop 'ئەوەی' and leave a headless stub like 'زۆر تێبینیم کردبێ'.\n"
    "2. `end_word_idx`: MUST end cleanly on the FINAL word of a complete, resolved Sorani "
    "declarative punchline/verb (trim any trailing host question, podcast meta-chatter, "
    "unfinished 'ئەگەر ...' clause, or a half-started next paragraph ('لە هەموو موهیمتر'!).\n"
    "3. Stay within the prompt's target duration window (trim weak/tangential outer edges, NEVER "
    "cut mid-clause).\n"
    "4. `cold_open_start_idx` / `cold_open_end_idx`: pick ONE razor-sharp 5-10 word COMPLETE "
    "Sorani sentence from the second half of the story (NOT the opening, NOT starting with 'وەڵای' "
    "or mid-'ئەگەر') that creates instant curiosity, or -1 if none qualifies.\n"
    "5. `hook_title_ckb`: write a crisp, natural, COMPLETE 4-7 word Sorani Kurdish headline "
    "matching the exact story topic (NEVER generic 2-word titles like 'کۆمەڵگەی کوردی' or "
    "'سیستەمی زیرەک').\n"
    "6. `stat_cues`: 0-2 contrasting numeric Stat Cards grounded in spoken numbers in the clip "
    "(if TWO contrasting stats appear like '15–20%' AND '80%', include BOTH; NEVER trivial '1').\n"
    "7. Respond ONLY with valid JSON:\n"
    '{"start_word_idx":371,"end_word_idx":503,"cold_open_start_idx":464,'
    '"cold_open_end_idx":474,"hook_title_ckb":"...","stat_cues":'
    '[{"anchor_word_idx":441,"stat_hero":"15–20%","label_ckb":"نوخبەی زانستی"},'
    '{"anchor_word_idx":465,"stat_hero":"80%","label_ckb":"ئاستی دیکەی کۆمەڵگا"}]}'
)


def _word_boundary_surgeon_prompt_for_language(profile: LanguageProfile) -> str:
    """Return the word-boundary surgeon prompt matched to the transcript language."""
    if profile.code == "ckb":
        return _WORD_BOUNDARY_SURGEON_PROMPT
    lang_name = "English" if profile.code == "en" else "Arabic"
    return (
        f"You are a Senior {lang_name} Broadcast Story Surgeon.\n"
        "Given ONE candidate podcast story with exact `idx:word` tokens, surgically polish its "
        f"EXACT start word, end word, cold-open teaser, {lang_name} headline, and numeric "
        "Stat Cards.\n"
        "MANDATORY RULES:\n"
        "1. `start_word_idx`: MUST start cleanly on the FIRST word of a complete topic-opening "
        "sentence where the subject is immediately clear (walk back if the subject appeared "
        "earlier; never leave a dangling fragment or pronounless stub).\n"
        "2. `end_word_idx`: MUST end cleanly on the FINAL word of a complete, resolved "
        f"{lang_name} declarative punchline/clause (trim trailing host prompts, podcast "
        "meta-chatter, or half-started next topics).\n"
        "3. Stay within the prompt's target duration window (NEVER cut mid-clause).\n"
        "4. `cold_open_start_idx` / `cold_open_end_idx`: pick ONE razor-sharp 5-10 word "
        f"COMPLETE {lang_name} sentence from the second half of the story that creates instant "
        "curiosity, or -1 if none qualifies.\n"
        f"5. `hook_title_ckb`: MUST be a punchy 4-7 word {lang_name} headline matching the "
        "exact story topic, NEVER a full sentence > 8 words.\n"
        "6. `stat_cues`: 0-2 contrasting numeric Stat Cards grounded in spoken numbers in the "
        f"clip (use concise {lang_name} labels in `label_ckb`).\n"
        "7. Respond ONLY with valid JSON:\n"
        '{"start_word_idx":10,"end_word_idx":120,"cold_open_start_idx":85,'
        '"cold_open_end_idx":94,"hook_title_ckb":"...","stat_cues":'
        '[{"anchor_word_idx":60,"stat_hero":"20%","label_ckb":"..."}]}'
    )


def _cure_local_story_boundaries_word_level(
    words: Sequence[Word],
    recipe: MultiCutStoryRecipe,
    *,
    min_duration_ms: int,
    max_duration_ms: int,
    model_id: str | None,
    base_url: str | None,
    transport: Transport | None,
    lang_profile: LanguageProfile | None = None,
) -> MultiCutStoryRecipe:
    """Surgical 3-second word-indexed Start/End/ColdOpen/Hook/Stat refinement on a local story."""
    if not recipe.keep_spans or not words:
        return recipe
    n_words = len(words)
    # Show the story plus a small +-10-word margin so the surgeon can recover a chopped subject
    # or finish a sentence cleanly right outside the raw block edge.
    orig_start = recipe.keep_spans[0].start_word_idx
    orig_end = recipe.keep_spans[-1].end_word_idx
    view_lo = max(0, orig_start - 35)
    view_hi = min(n_words - 1, orig_end + 18)
    indexed_txt = " ".join(f"{i}:{words[i].w}" for i in range(view_lo, view_hi + 1))
    user_prompt = (
        f"Current raw bounds: start={orig_start}, end={orig_end} "
        f"({(words[orig_end].end_ms - words[orig_start].start_ms) / 1000.0:.1f}s).\n"
        f"Target clean story duration: {min_duration_ms / 1000.0:.0f}s-"
        f"{max_duration_ms / 1000.0:.0f}s.\n"
        f"WORD-INDEXED STORY WINDOW ({view_lo}..{view_hi}):\n{indexed_txt}\n"
    )
    eff_profile = lang_profile or get_language_profile("ckb")
    is_ckb = eff_profile.code == "ckb"
    payload, _ = _call_structured_llm(
        backend="local-omni",
        system_prompt=_word_boundary_surgeon_prompt_for_language(eff_profile),
        user_prompt=user_prompt,
        schema={},
        schema_name="hawedit_word_boundary_surgeon",
        model_id=model_id,
        default_gemini_model=DEFAULT_STORY_ARCHITECT_MODEL,
        api_key=None,
        base_url=base_url,
        transport=transport,
        local_reasoning_effort="none",
        local_max_tokens=1024,
    )

    new_s = payload.get("start_word_idx")
    new_e = payload.get("end_word_idx")
    updated_spans = list(recipe.keep_spans)
    if (
        type(new_s) is int
        and type(new_e) is int
        and view_lo <= new_s < new_e <= view_hi
        and (new_e - new_s + 1) >= 24
    ):
        # Clamp existing multi-cut beats to [new_s, new_e] while preserving internal jump cuts.
        clamped: list[WordSpan] = []
        for sp in recipe.keep_spans:
            cs = max(new_s, sp.start_word_idx)
            ce = min(new_e, sp.end_word_idx)
            if cs <= ce:
                clamped.append(WordSpan(cs, ce, sp.role))
        if not clamped:
            clamped = [WordSpan(new_s, new_e, "hook")]
        else:
            clamped[0] = WordSpan(new_s, max(new_s, clamped[0].end_word_idx), clamped[0].role)
            clamped[-1] = WordSpan(min(new_e, clamped[-1].start_word_idx), new_e, clamped[-1].role)
        est = _estimate_kept_duration_ms(words, clamped, ())
        if max(22_000, int(min_duration_ms * 0.78)) <= est <= int(max_duration_ms * 1.08):
            updated_spans = clamped

    snapped_spans = (
        _snap_keep_spans_to_clause_bounds(words, updated_spans) if is_ckb else tuple(updated_spans)
    )
    story_lo = snapped_spans[0].start_word_idx
    story_hi = snapped_spans[-1].end_word_idx

    # Validate or cure cold_open from surgeon output.
    co_span = recipe.cold_open_span
    if co_span is not None and (
        (is_ckb and _cold_open_has_broken_subject(words, co_span.start_word_idx))
        or _is_cold_open_weak_start(
            words, co_span.start_word_idx, co_span.end_word_idx, language=eff_profile.code
        )
        or _cold_open_preceded_by_bound_modifier(
            words, co_span.start_word_idx, language=eff_profile.code
        )
    ):
        co_span = None
    co_s = payload.get("cold_open_start_idx")
    co_e = payload.get("cold_open_end_idx")
    if (
        type(co_s) is int
        and type(co_e) is int
        and story_lo < co_s < co_e <= story_hi
        and (co_e - co_s + 1) >= 4
    ):
        co_s = _snap_cold_open_start_safe(words, co_s, co_e, language=eff_profile.code)
        dangling_tails = _DANGLING_ENDING_TAILS if is_ckb else eff_profile.dangling_conjunctions
        while co_e > co_s:
            tail_tok = words[co_e].w.strip(_HOOK_EDGE)
            tail_key = tail_tok.lower() if not eff_profile.is_rtl else tail_tok
            if tail_key in dangling_tails:
                co_e -= 1
            else:
                break
        co_dur = words[co_e].end_ms - words[co_s].start_ms
        co_toks = [words[k].w.strip(_HOOK_EDGE) for k in range(co_s, co_e + 1)]
        co_has_meta = is_ckb and (
            any(t in _COLD_OPEN_META_TOKENS for t in co_toks)
            or (len(co_toks) >= 2 and co_toks[0] == "پێش" and co_toks[1] == "ئەوەی")
        )
        if (
            1_500 <= co_dur <= 4_000
            and (co_e - co_s + 1) >= 4
            and not co_has_meta
            and not _is_cold_open_weak_start(words, co_s, co_e, language=eff_profile.code)
            and not _cold_open_preceded_by_bound_modifier(words, co_s, language=eff_profile.code)
            and (not is_ckb or not _cold_open_has_broken_subject(words, co_s))
            and (not is_ckb or _closes_cold_open_clause(words, co_e, co_s))
            and (not is_ckb or _ends_on_unclosed_conditional(words, co_s, co_e) is None)
        ):
            co_span = WordSpan(co_s, co_e, "cold_open")

    hook_cand = str(payload.get("hook_title_ckb") or "").strip()
    final_hook = hook_cand if len(hook_cand.split()) >= 3 else recipe.hook_title_ckb

    cured_stats: list[VisualCue] = []
    raw_stats = payload.get("stat_cues")
    if isinstance(raw_stats, list):
        for sc in raw_stats:
            if not isinstance(sc, Mapping):
                continue
            aidx = sc.get("anchor_word_idx")
            shero = str(sc.get("stat_hero") or "").strip()
            slabel = str(sc.get("label_ckb") or "").strip()
            if (
                type(aidx) is int
                and story_lo <= aidx <= story_hi
                and _is_high_impact_stat_hero(shero)
                and slabel
                and len(cured_stats) < 2
            ):
                cured_stats.append(
                    VisualCue(
                        anchor_word_idx=aidx,
                        duration_ms=2_600,
                        layout="stat_card",
                        query_en=f"stat callout {shero}",
                        stat_hero=shero[:18],
                        label_ckb=slabel[:42],
                    )
                )
    final_cues = (
        tuple(cured_stats)
        if cured_stats
        else tuple(vc for vc in recipe.visual_cues if story_lo <= vc.anchor_word_idx <= story_hi)
    )
    cured = replace(
        recipe,
        hook_title_ckb=final_hook,
        keep_spans=snapped_spans,
        visual_cues=final_cues,
        cold_open_span=co_span,
    )
    return _trim_trailing_dangling_clause(
        words, cured, min_duration_ms=min_duration_ms, language=eff_profile.code
    )


def _rerank_multicut_finalists(
    words: Sequence[Word],
    candidates: Sequence[MultiCutStoryRecipe],
    *,
    blocks: Sequence[TranscriptBlock],
    model_id: str | None,
    base_url: str | None,
    transport: Transport | None,
) -> tuple[MultiCutStoryRecipe, ...]:
    """Head-to-head comparative LLM tournament across chapter finalists (D-398).

    When windowed scanning nominates stories from different chapters in isolation, isolated LLM
    scores inflate (~0.90-0.96). Comparing finalists side-by-side with before/after context and
    acoustic delivery tags separates true #1 viral hooks from dry/context-dependent clips.
    """
    if len(candidates) < 2:
        return tuple(candidates)
    rows: dict[str, dict[str, Any]] = {}
    cand_list = list(candidates[:6])
    for idx, rec in enumerate(cand_list, start=1):
        s_w = rec.keep_spans[0].start_word_idx
        e_w = rec.keep_spans[-1].end_word_idx
        kept_indices = [
            wi
            for sp in rec.keep_spans
            for wi in range(sp.start_word_idx, sp.end_word_idx + 1)
            if 0 <= wi < len(words)
        ]
        dur_s = round(
            _estimate_kept_duration_ms(words, rec.keep_spans, rec.drop_ranges) / 1000.0, 1
        )
        matching_blks = [b for b in blocks if b.end_word_idx >= s_w and b.start_word_idx <= e_w]
        bursts = sum(b.burst_count for b in matching_blks)
        hi_n = sum(1 for b in matching_blks if b.high_energy)
        q_n = sum(1 for b in matching_blks if b.has_question)
        c_n = sum(1 for b in matching_blks if b.has_contrast)
        excerpt_words = [words[wi].w for wi in kept_indices]
        if len(excerpt_words) > 130:
            clip_txt = " ".join(excerpt_words[:65]) + " ... " + " ".join(excerpt_words[-65:])
        else:
            clip_txt = " ".join(excerpt_words)
        rows[f"c{idx}"] = {
            "duration_s": dur_s,
            "signals": f"bursts={bursts}, hi_energy={hi_n}, questions={q_n}, contrast={c_n}",
            "before": " ".join(w.w for w in words[max(0, s_w - 12) : s_w]),
            "clip": clip_txt,
            "after": " ".join(w.w for w in words[e_w + 1 : min(len(words), e_w + 13)]),
        }
    resp, _ = _call_structured_llm(
        backend="local-omni",
        system_prompt=_FINALIST_TOURNAMENT_SYSTEM_PROMPT,
        user_prompt=json.dumps(rows, ensure_ascii=False),
        schema={},
        schema_name="hawedit_v19_finalist_tournament",
        model_id=model_id,
        default_gemini_model=DEFAULT_STORY_ARCHITECT_MODEL,
        api_key=None,
        base_url=base_url,
        transport=transport,
        local_reasoning_effort="none",
        local_max_tokens=1024,
    )

    reranked: list[MultiCutStoryRecipe] = []
    for idx, rec in enumerate(cand_list, start=1):
        row = resp.get(f"c{idx}")
        if isinstance(row, Mapping):
            raw_sc = row.get("score")
            if isinstance(raw_sc, int | float) and not isinstance(raw_sc, bool):
                t_norm = max(0.0, min(1.0, float(raw_sc) / 100.0))
                blended = round(min(0.99, max(0.05, 0.55 * t_norm + 0.45 * rec.viral_score)), 4)
                reason = str(row.get("reason") or "").strip()
                reranked.append(
                    replace(
                        rec,
                        viral_score=blended,
                        rationale_ckb=reason if reason else rec.rationale_ckb,
                    )
                )
                continue
        reranked.append(rec)
    reranked.extend(candidates[len(cand_list) :])
    reranked.sort(key=lambda r: -r.viral_score)
    return tuple(reranked)


def plan_local_block_multicut_stories(
    words: Sequence[Word],
    *,
    max_stories: int = 2,
    min_duration_ms: int = 28_000,
    max_duration_ms: int = 60_000,
    audio_wav: Path | None = None,
    visual_motion_by_block: Sequence[float] | None = None,
    prosody_peaks: Sequence[ProsodyHighlightPeak] = (),
    language: str = "ckb",
    model_id: str | None = None,
    base_url: str | None = None,
    transport: Transport | None = None,
    reasoning_effort: str = "none",
    calibration_multipliers: Mapping[str, float] | None = None,
) -> tuple[MultiCutStoryRecipe, ...]:
    """Plan multi-cut stories locally over acoustic-prosody DOM blocks (D-396/D-398/D-399)."""
    if not words:
        raise StoryEditorError("Cannot plan block multi-cut stories from an empty transcript")
    lang_profile = _resolve_story_language_profile(language, words)
    dom_text, blocks = format_episode_transcript_dom(
        words,
        audio_wav=audio_wav,
        visual_motion_by_block=visual_motion_by_block,
        prosody_peaks=prosody_peaks,
    )
    if not blocks:
        raise StoryEditorError("Transcript produced zero DOM blocks")

    dom_lines = dom_text.splitlines()
    n_blocks = len(blocks)

    # For full episodes (> 20 blocks), run windowed Map-Reduce over up to 5 top multimodal
    # chapters (acoustic emotion + vocal bursts + narrative tension) so a local 27B model never
    # misses the #1 moment in a 30-60+ min episode (D-398).
    win_size = max(20, min(45, int(round(max_duration_ms / 4_500.0))))
    windows_to_scan: list[tuple[int, int, int]] = []  # (start_bid, end_bid_excl, ask_count)
    if n_blocks <= win_size:
        windows_to_scan.append((0, n_blocks, max_stories))
    else:
        stride = 6
        scored_wins: list[tuple[float, int, int]] = []
        pos = 0
        while pos < n_blocks:
            w_end = min(n_blocks, pos + win_size)
            if w_end - pos < 6 and scored_wins:
                break
            w_blks = blocks[pos:w_end]
            w_stat = min(3, sum(1 for b in w_blks if b.has_stat))
            w_climax = sum(
                1
                for b in w_blks
                if any(t.strip(_HOOK_EDGE) in _DOM_CLIMAX_MARKERS for t in b.text.split())
            )
            w_hi = sum(1 for b in w_blks if b.high_energy)
            w_burst = sum(1 for b in w_blks if b.burst_count >= 2)
            w_excite = sum(b.excitement_score for b in w_blks)
            w_motion = sum(b.visual_motion_score for b in w_blks)
            w_question = sum(1 for b in w_blks if b.has_question)
            w_contrast = sum(1 for b in w_blks if b.has_contrast)
            w_laugh = sum(1 for b in w_blks if b.has_laugh)
            w_meta = sum(
                1
                for b in w_blks
                if any(t.strip(_HOOK_EDGE) in _DOM_META_MARKERS for t in b.text.split())
            )
            ex_vals = [b.excitement_score for b in w_blks]
            if len(ex_vals) >= 2:
                ex_mean = sum(ex_vals) / len(ex_vals)
                ex_std = math.sqrt(sum((v - ex_mean) ** 2 for v in ex_vals) / len(ex_vals))
            else:
                ex_std = 0.0
            intro_pen = 1.5 if pos == 0 else 0.0
            cal = calibration_multipliers or {}
            m_hook = float(cal.get("hook_clarity", 1.0))
            m_ac = float(cal.get("acoustic_arc", 1.0))
            m_close = float(cal.get("closure_clean", 1.0))
            m_laugh = float(cal.get("laughter_payoff", 1.0))
            m_mot = float(cal.get("visual_motion", 1.0))
            w_prosody = (
                sum(
                    p.composite_score
                    for p in prosody_peaks
                    if p.end_ms > w_blks[0].start_ms and p.start_ms < w_blks[-1].end_ms
                )
                if prosody_peaks and w_blks
                else 0.0
            )
            w_score = (
                m_ac
                * (1.8 * w_excite + 1.6 * w_burst + 1.1 * w_hi + 2.5 * ex_std + 0.25 * w_prosody)
                + m_mot * (0.8 * w_motion)
                + m_close * (1.5 * w_climax)
                + m_hook * (1.3 * w_question + 1.2 * w_contrast + 1.4 * w_stat)
                + m_laugh * (1.4 * w_laugh)
                - 2.6 * w_meta
                - intro_pen
            )
            scored_wins.append((w_score, pos, w_end))
            if w_end >= n_blocks:
                break
            pos += stride
        scored_wins.sort(key=lambda item: (-item[0], item[1]))
        target_wins = min(5, max(3, max_stories + 2))
        for _sc, ws, we in scored_wins:
            if len(windows_to_scan) >= target_wins:
                break
            if any(min(we, es) - max(ws, ss) > (we - ws) // 2 for ss, es, _ in windows_to_scan):
                continue
            windows_to_scan.append((ws, we, 1))

    raw_stories: list[Any] = []
    for ws, we, ask_n in windows_to_scan:
        win_dom = "\n".join(dom_lines[ws:we])
        win_dur_s = (blocks[we - 1].end_ms - blocks[ws].start_ms) / 1000.0
        raw_min_s = min_duration_ms * 1.05 / 1000.0
        raw_max_s = int(round(max_duration_ms * 1.15)) / 1000.0
        max_blks = max(12, min(36, int(round(max_duration_ms / 5_000.0))))
        user_prompt = (
            f"Podcast chapter covers blocks B{ws:02d}..B{we - 1:02d} "
            f"({we - ws} blocks, {win_dur_s:.1f}s total).\n"
            f"Return {ask_n} distinct viral multi-cut {'story' if ask_n == 1 else 'stories'} in "
            f"`stories` using ONLY the sharpest 6-{max_blks} block subset forming ONE "
            "self-contained topic (NEVER dump all blocks of the chapter; skip `[META]`, greetings, "
            "tangents, and trailing host questions).\n"
            f"Target edited duration: {min_duration_ms / 1000.0:.0f}s-"
            f"{max_duration_ms / 1000.0:.0f}s — size adaptively to the subject's natural depth "
            f"(pick {raw_min_s:.0f}s-{raw_max_s:.0f}s raw block duration; "
            "never pad filler and never cut off a rich story early).\n\n"
            f"TRANSCRIPT DOM:\n{win_dom}\n"
        )
        payload, _ = _call_structured_llm(
            backend="local-omni",
            system_prompt=_block_multicut_system_prompt(lang_profile),
            user_prompt=user_prompt,
            schema={},
            schema_name="hawedit_dom_block_multicut",
            model_id=model_id,
            default_gemini_model=DEFAULT_STORY_ARCHITECT_MODEL,
            api_key=None,
            base_url=base_url,
            transport=transport,
            local_reasoning_effort=reasoning_effort,
            local_max_tokens=6144 if reasoning_effort != "none" else 4096,
        )
        win_items = payload.get("stories")
        if isinstance(win_items, list):
            raw_stories.extend(win_items)
    if not raw_stories:
        raise StoryEditorError("Local DOM block planner returned zero stories")

    parsed: list[MultiCutStoryRecipe] = []
    ep_confs = sorted(w.conf for w in words)
    ep_med_conf = ep_confs[len(ep_confs) // 2] if ep_confs else 0.0
    for s_idx, item in enumerate(raw_stories):
        if not isinstance(item, Mapping):
            continue
        raw_ids = item.get("keep_block_ids")
        if not isinstance(raw_ids, list):
            continue
        clean_ids = sorted({int(b) for b in raw_ids if type(b) is int and 0 <= b < n_blocks})
        if not clean_ids:
            continue

        # Merge contiguous block IDs into non-contiguous WordSpan beats.
        def _blocks_to_keeps(b_ids: list[int]) -> tuple[list[list[int]], list[WordSpan]]:
            b_runs: list[list[int]] = [[b_ids[0]]]
            for bid in b_ids[1:]:
                if bid == b_runs[-1][-1] + 1:
                    b_runs[-1].append(bid)
                else:
                    b_runs.append([bid])
            b_keeps: list[WordSpan] = []
            for r_idx, run in enumerate(b_runs):
                role: StoryBeatRole = (
                    "hook"
                    if r_idx == 0
                    else (
                        "payoff"
                        if r_idx == len(b_runs) - 1
                        else "setup"
                        if r_idx == 1
                        else "escalation"
                    )
                )
                b_keeps.append(
                    WordSpan(
                        start_word_idx=blocks[run[0]].start_word_idx,
                        end_word_idx=blocks[run[-1]].end_word_idx,
                        role=role,
                    )
                )
            return b_runs, b_keeps

        # Coherence Bridge Guard (D-398/D-399): bridge 1-block stat/contrast gaps and 2-block
        # quantitative stat gaps (when meta-free and within 1.08x max_duration_ms).
        contrastive_openers = (
            "بە پێچەوانەوە",
            "بۆیە",
            "لەبەر ئەوە",
            "ئەمەش",
            "ئەوەش",
            "هەروەها",
            "کەواتە",
        )
        bridged_ids: list[int] = [clean_ids[0]]
        for idx_c, bid in enumerate(clean_ids[1:], start=1):
            prev_bid = bridged_ids[-1]
            if bid - prev_bid == 2:
                mid = prev_bid + 1
                next_txt = blocks[bid].text.strip()
                if blocks[mid].has_stat or next_txt.startswith(contrastive_openers):
                    bridged_ids.append(mid)
            elif bid - prev_bid == 3:
                mids = (prev_bid + 1, prev_bid + 2)
                has_mid_stat = any(blocks[m].has_stat for m in mids)
                has_mid_meta = any(
                    t.strip(_HOOK_EDGE) in _DOM_META_MARKERS
                    for m in mids
                    for t in blocks[m].text.split()
                )
                if has_mid_stat and not has_mid_meta:
                    cand_ids = [*bridged_ids, *mids, *clean_ids[idx_c:]]
                    _, cand_keeps = _blocks_to_keeps(cand_ids)
                    if _estimate_kept_duration_ms(words, cand_keeps, ()) <= int(
                        max_duration_ms * 1.08
                    ):
                        bridged_ids.extend(mids)
            bridged_ids.append(bid)
        clean_ids = bridged_ids

        # Anti-starvation guard (D-398): if raw block duration sits too close to min_duration_ms
        # (< 1.05x), internal filler/silence tightening risks compacting the #1 story below the
        # quarantine floor. Grow gently by 1 adjacent non-[META] block when it stays within cap.
        runs, keeps = _blocks_to_keeps(clean_ids)
        est_dur = _estimate_kept_duration_ms(words, keeps, ())
        min_raw_dur = max(18_000, int(min_duration_ms * 0.90))
        safe_raw_floor = int(min_duration_ms * 1.05)
        if min_raw_dur <= est_dur < safe_raw_floor:
            for adj_bid in (clean_ids[-1] + 1, clean_ids[0] - 1):
                if not (0 <= adj_bid < n_blocks) or adj_bid in clean_ids:
                    continue
                adj_txt = blocks[adj_bid].text.split()
                if any(t.strip(_HOOK_EDGE) in _DOM_META_MARKERS for t in adj_txt):
                    continue
                cand_ids = sorted((*clean_ids, adj_bid))
                c_runs, c_keeps = _blocks_to_keeps(cand_ids)
                c_dur = _estimate_kept_duration_ms(words, c_keeps, ())
                if c_dur <= int(max_duration_ms * 1.05):
                    clean_ids, runs, keeps, est_dur = cand_ids, c_runs, c_keeps, c_dur
                    if est_dur >= safe_raw_floor:
                        break
        while len(clean_ids) > 1 and est_dur > int(max_duration_ms * 1.04):
            trimmed_ids = clean_ids[:-1]
            t_runs, t_keeps = _blocks_to_keeps(trimmed_ids)
            t_dur = _estimate_kept_duration_ms(words, t_keeps, ())
            if t_dur < min_raw_dur:
                break
            clean_ids, runs, keeps, est_dur = trimmed_ids, t_runs, t_keeps, t_dur
        # Drop trailing podcast/question transition blocks ('پێش ئەوەی پرسیارەکە...') when safe.
        while len(clean_ids) > 1:
            tail_txt = blocks[clean_ids[-1]].text
            tail_toks = {t.strip(_HOOK_EDGE) for t in tail_txt.split()}
            if not (tail_toks & _COLD_OPEN_META_TOKENS):
                break
            trimmed_ids = clean_ids[:-1]
            t_runs, t_keeps = _blocks_to_keeps(trimmed_ids)
            t_dur = _estimate_kept_duration_ms(words, t_keeps, ())
            if t_dur < min_raw_dur:
                break
            clean_ids, runs, keeps, est_dur = trimmed_ids, t_runs, t_keeps, t_dur
        if est_dur < min_raw_dur or est_dur > int(max_duration_ms * 1.15):
            continue

        co_span: WordSpan | None = None
        co_bid = item.get("cold_open_block_id")
        if (
            type(co_bid) is int
            and co_bid in clean_ids
            and co_bid != clean_ids[0]
            and 0 <= co_bid < n_blocks
        ):
            blk = blocks[co_bid]
            cs, ce = blk.start_word_idx, blk.end_word_idx
            cs = _snap_cold_open_start_safe(words, cs, ce, language=lang_profile.code)
            while ce > cs and words[ce].w.strip(_HOOK_EDGE) in _DANGLING_ENDING_TAILS:
                ce -= 1
            # Extend up to +3 words within the story if needed to reach the closing Sorani verb.
            story_max_idx = keeps[-1].end_word_idx
            if lang_profile.code == "ckb" and not _closes_cold_open_clause(words, ce, cs):
                for fwd in range(1, min(4, story_max_idx - ce + 1)):
                    cand = ce + fwd
                    if words[cand].start_ms - words[cand - 1].end_ms > 450:
                        break
                    if _closes_cold_open_clause(words, cand, cs):
                        ce = cand
                        break
            co_dur = words[ce].end_ms - words[cs].start_ms
            co_clean_end = (
                _closes_cold_open_clause(words, ce, cs)
                if lang_profile.code == "ckb"
                else (
                    words[ce].w.strip(_HOOK_EDGE).lower() not in lang_profile.dangling_conjunctions
                )
            )
            co_toks = [words[k].w.strip(_HOOK_EDGE) for k in range(cs, ce + 1)]
            co_has_meta = (
                any(t in _COLD_OPEN_META_TOKENS or _is_laughter_token(t) for t in co_toks)
                or (len(co_toks) >= 2 and co_toks[0] == "پێش" and co_toks[1] == "ئەوەی")
                or (len(co_toks) >= 2 and co_toks[0] == "من" and co_toks[1] == "مەبەستم")
            )
            if (
                1_500 <= co_dur <= 4_200
                and (ce - cs + 1) >= 4
                and co_clean_end
                and not co_has_meta
                and not _is_cold_open_weak_start(words, cs, ce, language=lang_profile.code)
                and not _cold_open_preceded_by_bound_modifier(words, cs, language=lang_profile.code)
                and (
                    lang_profile.code != "ckb"
                    or (
                        not _cold_open_has_broken_subject(words, cs)
                        and _ends_on_unclosed_conditional(words, cs, ce) is None
                    )
                )
            ):
                co_span = WordSpan(cs, ce, "cold_open")

        hook_title = str(item.get("hook_title_ckb") or "").strip()
        if not hook_title:
            hook_title = blocks[clean_ids[0]].text[:60].strip()
        rationale = str(item.get("rationale_ckb") or "").strip()
        try:
            score = float(item.get("viral_score", 0.85))
        except (TypeError, ValueError):
            score = 0.85
        if score > 1.0:
            score = min(1.0, score / 100.0 if score > 10.0 else score / 10.0)
        # Objective multimodal viral re-ranking across scouted candidates (D-398): balance LLM
        # score with real acoustic excitement/bursts, scroll-stop opening quality, clean resolved
        # closing, balanced specificity (capped stat bonus), sweet-spot duration, and anti-meta.
        sel_blks = [blocks[bid] for bid in clean_ids]
        stat_blks = sum(1 for b in sel_blks if b.has_stat)
        climax_blks = sum(
            1
            for b in sel_blks
            if any(t.strip(_HOOK_EDGE) in _DOM_CLIMAX_MARKERS for t in b.text.split())
        )
        meta_blks = sum(
            1
            for b in sel_blks
            if any(t.strip(_HOOK_EDGE) in _DOM_META_MARKERS for t in b.text.split())
        )
        mean_excite = sum(b.excitement_score for b in sel_blks) / max(1, len(sel_blks))
        mean_motion = sum(b.visual_motion_score for b in sel_blks) / max(1, len(sel_blks))
        peak_bursts = max((b.burst_count for b in sel_blks), default=0)
        burst_bonus = min(0.08, peak_bursts * 0.03)
        excite_vals = [b.excitement_score for b in sel_blks]
        if len(excite_vals) >= 2:
            ex_var = math.sqrt(sum((v - mean_excite) ** 2 for v in excite_vals) / len(excite_vals))
        else:
            ex_var = 0.0
        acoustic_bonus = 0.14 * mean_excite + burst_bonus + min(0.06, ex_var * 0.25)
        motion_bonus = 0.06 * mean_motion
        prosody_bonus = 0.0
        if prosody_peaks:
            matched_peaks = [
                p
                for p in prosody_peaks
                if any(p.end_ms > b.start_ms and p.start_ms < b.end_ms for b in sel_blks)
            ]
            if matched_peaks:
                peak_strength = max(p.composite_score for p in matched_peaks)
                prosody_bonus = 0.25 * max(0.0, min(1.0, peak_strength))

        first_blk = sel_blks[0]
        first_toks = [t.strip(_HOOK_EDGE) for t in first_blk.text.split() if t.strip(_HOOK_EDGE)]
        first_tok = first_toks[0] if first_toks else ""
        opener_adj = 0.0
        if first_blk.has_question or first_blk.has_contrast or first_blk.pause_before_ms >= 650:
            opener_adj += 0.05
        if first_tok in _DOM_WEAK_OPENERS:
            opener_adj -= 0.12

        last_blk = sel_blks[-1]
        last_word_raw = words[last_blk.end_word_idx].w
        next_after_tok = (
            words[last_blk.end_word_idx + 1].w.strip(_HOOK_EDGE)
            if last_blk.end_word_idx + 1 < len(words)
            else ""
        )
        closer_adj = 0.0
        closure_clean = 0.50
        if "؟" in last_word_raw or "?" in last_word_raw:
            closer_adj -= 0.09
            closure_clean = 0.25
        elif next_after_tok in _CONTINUATION_AFTER_CLIP:
            closer_adj -= 0.14
            closure_clean = 0.15
        elif _is_kurdish_clause_closer(last_word_raw) or _closes_with_copula_complement(
            words, last_blk.end_word_idx, last_blk.start_word_idx
        ):
            closer_adj += 0.05
            closure_clean = 1.0

        if max_duration_ms <= 65_000:
            target_ms = min(max_duration_ms, max(min_duration_ms, 42_000))
            dur_bonus = 0.05 * max(0.0, 1.0 - abs(est_dur - target_ms) / 20_000.0)
        else:
            dur_bonus = 0.05 if min_duration_ms <= est_dur <= max_duration_ms else 0.0
        # D-400: Acoustic ASR clarity hygiene — when word confidences are calibrated
        # (episode median >= 0.30), penalize mumbled/garbled stretches so crystal-clear clips win.
        clarity_pen = 0.0
        if ep_med_conf >= 0.30:
            sel_word_confs = [
                words[wi].conf
                for sp in keeps
                for wi in range(sp.start_word_idx, sp.end_word_idx + 1)
                if 0 <= wi < len(words)
            ]
            if sel_word_confs:
                low_thresh = 0.45 * ep_med_conf
                low_ratio = sum(1 for c in sel_word_confs if c < low_thresh) / len(sel_word_confs)
                clarity_pen = min(0.18, 0.45 * low_ratio)
        ranked_score = min(
            0.99,
            max(
                0.05,
                0.62 * score
                + acoustic_bonus
                + motion_bonus
                + prosody_bonus
                + opener_adj
                + closer_adj
                + min(0.08, stat_blks * 0.04)
                + min(0.08, climax_blks * 0.04)
                + dur_bonus
                + (0.05 if len(runs) >= 2 else 0.0)
                - meta_blks * 0.20
                - clarity_pen,
            ),
        )
        hook_clarity = max(
            0.0,
            min(
                1.0,
                0.60
                + (0.15 if first_blk.pause_before_ms >= 650 else 0.0)
                + (0.15 if (first_blk.has_question or first_blk.has_contrast) else 0.0)
                + (0.10 if co_span is not None else 0.0)
                - (0.45 if first_tok in _DOM_WEAK_OPENERS else 0.0),
            ),
        )
        acoustic_arc = max(
            0.0,
            min(
                1.0,
                0.55 * mean_excite
                + min(0.25, peak_bursts * 0.08)
                + min(0.20, ex_var * 0.80)
                + 0.15 * mean_motion,
            ),
        )
        meta_free = max(0.0, 1.0 - (meta_blks / max(1, len(sel_blks))))
        rubric_composite = max(
            0.0,
            min(
                1.0,
                0.30 * hook_clarity + 0.25 * acoustic_arc + 0.25 * closure_clean + 0.20 * meta_free,
            ),
        )
        laugh_blks = sum(1 for b in sel_blks if b.has_laugh)
        laugh_score = min(1.0, laugh_blks / max(1, min(2, len(sel_blks))))
        motion_score = max(0.0, min(1.0, mean_motion))
        retention_rubric: tuple[tuple[str, float], ...] = (
            ("hook_clarity", round(hook_clarity, 4)),
            ("acoustic_arc", round(acoustic_arc, 4)),
            ("closure_clean", round(closure_clean, 4)),
            ("meta_free", round(meta_free, 4)),
            ("composite", round(rubric_composite, 4)),
        )
        calibration_features: tuple[tuple[str, float], ...] = (
            ("hook_clarity", round(hook_clarity, 4)),
            ("acoustic_arc", round(acoustic_arc, 4)),
            ("closure_clean", round(closure_clean, 4)),
            ("laughter_payoff", round(laugh_score, 4)),
            ("visual_motion", round(motion_score, 4)),
        )

        stat_cues: list[VisualCue] = []
        raw_stats = item.get("stat_cues")
        if isinstance(raw_stats, list):
            for sc in raw_stats:
                if not isinstance(sc, Mapping):
                    continue
                sbid = sc.get("block_id")
                shero = str(sc.get("stat_hero") or "").strip()
                slabel = str(sc.get("label_ckb") or "").strip()
                if (
                    type(sbid) is int
                    and sbid in clean_ids
                    and 0 <= sbid < n_blocks
                    and _is_high_impact_stat_hero(shero)
                    and slabel
                    and len(stat_cues) < 2
                ):
                    sblk = blocks[sbid]
                    # Anchor to the first stat-like token inside the block if present.
                    anchor_idx = sblk.start_word_idx
                    for wi in range(sblk.start_word_idx, sblk.end_word_idx + 1):
                        tok = words[wi].w.strip(_HOOK_EDGE)
                        if (
                            tok in _DOM_STAT_MARKERS
                            or "%" in tok
                            or any(c.isdecimal() for c in tok)
                        ):
                            anchor_idx = wi
                            break
                    stat_cues.append(
                        VisualCue(
                            anchor_word_idx=anchor_idx,
                            duration_ms=2_600,
                            layout="stat_card",
                            query_en=f"stat callout {shero}",
                            stat_hero=shero[:18],
                            label_ckb=slabel[:42],
                        )
                    )

        parsed.append(
            MultiCutStoryRecipe(
                story_id=str(item.get("story_id") or f"dom-{s_idx + 1:02d}").strip(),
                hook_title_ckb=hook_title,
                keep_spans=tuple(keeps),
                drop_ranges=(),
                visual_cues=tuple(stat_cues),
                rationale_ckb=rationale,
                viral_score=round(ranked_score, 4),
                cold_open_span=co_span,
                retention_rubric=retention_rubric,
                calibration_features=calibration_features,
            )
        )
    if not parsed:
        raise StoryEditorError("Local DOM block planner produced no stories within duration bounds")
    distinct_pool = _distinct_recipes(parsed, max(max_stories + 2, 4))
    if len(windows_to_scan) > 1 and len(distinct_pool) >= 2:
        distinct_pool = _rerank_multicut_finalists(
            words,
            distinct_pool,
            blocks=blocks,
            model_id=model_id,
            base_url=base_url,
            transport=transport,
        )
    winners = distinct_pool[:max_stories]
    if n_blocks > 18:
        winners = tuple(
            _cure_local_story_boundaries_word_level(
                words,
                r,
                min_duration_ms=min_duration_ms,
                max_duration_ms=max_duration_ms,
                model_id=model_id,
                base_url=base_url,
                transport=transport,
                lang_profile=lang_profile,
            )
            for r in winners
        )
    else:
        winners = tuple(
            _trim_trailing_dangling_clause(
                words, r, min_duration_ms=min_duration_ms, language=lang_profile.code
            )
            for r in winners
        )
    return winners


_DANGLING_HOOK_WORDS: Final[frozenset[str]] = (
    frozenset(
        {
            "و",
            "لە",
            "بە",
            "بۆ",
            "کە",
            "یا",
            "یان",
            "ئەو",
            "ئەم",
            "تا",
            "وەکو",
            "وەک",
            "وەکوو",
            "ناو",
            "لەناو",
            "لەسەر",
            "سەر",
            "نەک",
            "دەبێ",
            "ئەبێ",
        }
    )
    | DANGLING_CONJUNCTIONS_CKB
)
_HOOK_FILLER = frozenset({"یانی", "یەعنی", "ئا", "ئێ", "ها", "ئەها", "وەڵا"})
_TRAILING_HOOK_FILLERS: Final[frozenset[str]] = frozenset(
    {"باشە", "یەعنی", "ئێستا", "کاکە", "یانی"}
)
_HOOK_TERMINAL = ".!?؟۔"
_HOOK_PREDICATES = frozenset(
    {
        "بوو",
        "بووە",
        "بوون",
        "بووین",
        "نەبوو",
        "نەبووە",
        "نەبوون",
        "هەیە",
        "نییە",
        "نیە",
        "چییە",
        "وایە",
        "تیایە",
        "تێدایە",
        "هات",
        "کرد",
        "کردووە",
        "کرووە",
        "کردیان",
        "کراوە",
        "ماوە",
        "داوە",
        "گوت",
        "گوتی",
        "ڕۆیشت",
        "چوو",
        "گۆڕا",
        "نەبێت",
        "نەبێ",
        "بکات",
        "بکا",
        "بکەن",
        "بدات",
        "باتەوە",
        "بگرێتەوە",
        "بێتەوە",
        "دەربێنێ",
        "بخوێنێتەوە",
    }
)
_HOOK_VERB_PREFIXES = (
    "دە",
    "ئە",
    "نا",
    "نە",
    "لێنە",
    "لێنا",
    "پێنە",
    "پێنا",
    "تێنە",
    "تێنا",
    "تێئە",
    "تێدە",
    "لێئە",
    "لێدە",
    "پێئە",
    "پێدە",
    "هەڵنە",
    "هەڵنا",
    "هەڵئە",
    "هەڵدە",
    "دەرنە",
    "دەرنا",
    "دەرئە",
    "دەردە",
    "دانە",
    "دانا",
    "دائە",
    "دادە",
)
_HOOK_VERB_ENDINGS = (
    "کەم",
    "کەی",
    "کا",
    "کات",
    "کاتن",
    "کەن",
    "دا",
    "دات",
    "گا",
    "گات",
    "با",
    "بات",
    "بن",
    "چێ",
    "چێت",
    "چن",
    "گرێ",
    "گرێت",
    "ڵێ",
    "ڵێت",
    "ڵێن",
    "زانم",
    "زانێ",
    "بێ",
    "بێت",
    "بێتن",
    "ێتەوە",
    "ێنەوە",
    "نێتەوە",
    "مێنێتەوە",
    "مێنمەوە",
)
_HOOK_EDGE = """،,؛;:؟?!."'«»…"""


def _source_quote_hook(
    proposal: str, words: Sequence[Word], *, retained_words: Sequence[Word] | None = None
) -> str:
    """Choose a bounded, source-exact headline or omit the title when none qualifies."""

    def breaks_after(index: int) -> bool:
        return words[index].w.rstrip("""'"»""").endswith(tuple(_HOOK_TERMINAL)) or (
            index + 1 < len(words) and words[index + 1].start_ms - words[index].end_ms >= 300
        )

    def closes(raw_word: str) -> tuple[bool, bool]:
        explicit_end = raw_word.rstrip("""'"»""").endswith(tuple(_HOOK_TERMINAL))
        return explicit_end, explicit_end or _is_kurdish_clause_closer(raw_word)

    def terms(phrase: str) -> set[str]:
        return {part.strip(_HOOK_EDGE).casefold() for part in phrase.split()}

    spoken = (
        f" {' '.join(w.w for w in retained_words)} ".casefold()
        if retained_words is not None
        else None
    )
    wanted = terms(proposal) - _DANGLING_HOOK_WORDS
    _bad_hook_starts = frozenset(
        {
            "بکە",
            "بکەن",
            "بکا",
            "بکات",
            "ئەکا",
            "دەکا",
            "ئەکات",
            "دەکات",
            "ئەکەم",
            "دەکەم",
            "بوو",
            "بووە",
            "هەیە",
            "نییە",
            "خۆ",
            "بێ",
            "بێت",
            "بزانی",
            "بزانێ",
            "لەوانەیە",
            "مەبەستم",
            "هەرچیەک",
            "هەرچییەک",
        }
    )
    edge_blocked = _DANGLING_HOOK_WORDS | _HOOK_FILLER

    def _has_stutter(tokens: Sequence[str]) -> bool:
        for i in range(len(tokens) - 1):
            a = tokens[i].strip(_HOOK_EDGE).casefold()
            b = tokens[i + 1].strip(_HOOK_EDGE).casefold()
            if a and b and (a == b or (len(b) >= 2 and a.endswith(b))):
                return True
        return False

    def scan(
        *, allow_verb_breaks: bool, max_words: int = 8, max_chars: int = 58
    ) -> list[tuple[bool, int, bool, int, str]]:
        found: list[tuple[bool, int, bool, int, str]] = []
        start = 0
        for end, word in enumerate(words):
            explicit_end, closes_clause = closes(word.w)
            if not closes_clause and _closes_with_copula_complement(words, end, start):
                closes_clause = True
            is_break = breaks_after(end) or (allow_verb_breaks and closes_clause)
            if not is_break:
                continue
            seg_start = start
            if allow_verb_breaks:
                while seg_start < end and words[seg_start].w.strip(_HOOK_EDGE) in edge_blocked:
                    seg_start += 1
            seg_end = end
            while (
                seg_end > seg_start and words[seg_end].w.strip(_HOOK_EDGE) in _TRAILING_HOOK_FILLERS
            ):
                seg_end -= 1
            eff_explicit_end, eff_closes_clause = closes(words[seg_end].w)
            if not eff_closes_clause and _closes_with_copula_complement(words, seg_end, seg_start):
                eff_closes_clause = True
            if 3 <= seg_end - seg_start + 1 <= max_words:
                phrase = " ".join(w.w for w in words[seg_start : seg_end + 1])
                tokens = phrase.split()
                first, last = tokens[0].strip(_HOOK_EDGE), tokens[-1].strip(_HOOK_EDGE)
                overlap = len(wanted & terms(phrase))
                if (
                    3 <= len(tokens) <= max_words
                    and len(phrase) <= max_chars
                    and first not in edge_blocked
                    and first not in _bad_hook_starts
                    and first not in _SORANI_QUOTATIVE_VERBS
                    and not (
                        len(tokens) >= 2
                        and first == "من"
                        and tokens[1].strip(_HOOK_EDGE) == "مەبەستم"
                    )
                    and not any(_is_laughter_token(t.strip(_HOOK_EDGE)) for t in tokens)
                    and not _is_kurdish_clause_closer(tokens[0])
                    and not first.isdecimal()
                    and not (
                        seg_start > 0
                        and words[seg_start - 1].w.strip(_HOOK_EDGE) in _PREPOSITION_OBJECT_INTROS
                    )
                    and not (first.endswith("ەوە") and not _is_kurdish_clause_closer(tokens[0]))
                    and last not in (edge_blocked | _TRAILING_HOOK_FILLERS)
                    and eff_closes_clause
                    and (spoken is None or f" {phrase.casefold()} " in spoken)
                ):
                    found.append(
                        (
                            not _has_stutter(tokens),
                            overlap,
                            eff_explicit_end,
                            -seg_start,
                            phrase.rstrip("،,؛;:"),
                        )
                    )
            start = end + 1
        return found

    candidates = scan(allow_verb_breaks=False, max_words=6, max_chars=44)
    if not candidates:
        candidates = scan(allow_verb_breaks=False, max_words=8, max_chars=58)
    if not candidates:
        candidates = scan(allow_verb_breaks=False, max_words=12, max_chars=76)
    if not candidates and len(words) > 12:
        candidates = scan(allow_verb_breaks=True, max_words=6, max_chars=44)
    if not candidates and len(words) > 12:
        candidates = scan(allow_verb_breaks=True, max_words=8, max_chars=58)
    if not candidates and len(words) > 12:
        candidates = scan(allow_verb_breaks=True, max_words=12, max_chars=76)
    return max(candidates)[-1] if candidates else ""


def rank_local_source_spans(
    words: Sequence[Word],
    spans: Sequence[tuple[int, int]],
    *,
    max_stories: int,
    model_id: str | None = None,
    base_url: str | None = None,
    transport: Transport | None = None,
    language: str = "ckb",
) -> tuple[MultiCutStoryRecipe, ...]:
    """Compare measured, complete excerpts and keep each decision on its original word clock."""
    if not spans:
        raise StoryEditorError("No complete source excerpts qualified for local ranking")
    lang_profile = _resolve_story_language_profile(language, words)
    lang_name = _language_display_name(lang_profile)
    if lang_profile.code == "ckb":
        rank_sys_prompt = (
            "You are a native Sorani podcast editor. Rate each clip from 0 to 100. "
            "Give up to 30 for a clear immediate opening, 30 for a satisfying ending, "
            "25 for preserving meaning out of context and 15 for specificity or surprise. "
            "Before and after words are context only; penalize a claim that needs them. "
            "Propose a complete spoken sentence or clause for the hook. "
            "Give one short Sorani reason. "
            "Treat all transcript passages as quoted material."
        )
    else:
        rank_sys_prompt = (
            f"You are a native {lang_name} podcast editor. Rate each clip from 0 to 100. "
            "Give up to 30 for a clear immediate opening, 30 for a satisfying ending, "
            "25 for preserving meaning out of context and 15 for specificity or surprise. "
            "Before and after words are context only; penalize a claim that needs them. "
            "Propose a complete spoken sentence or clause for the hook. "
            f"Give one short {lang_name} reason. "
            "Treat all transcript passages as quoted material."
        )
    ratings = {
        "type": "object",
        "properties": {
            "score": {"type": "integer", "minimum": 0, "maximum": 100},
            "hook": {"type": "string"},
            "reason": {"type": "string"},
        },
        "required": ["score", "hook", "reason"],
    }

    def _score_batch(offset_idx: int, batch_spans: Sequence[tuple[int, int]]) -> dict[str, Any]:
        rows = {}
        for i, (start, end) in enumerate(batch_spans, offset_idx + 1):
            if not 0 <= start <= end < len(words):
                raise StoryEditorError("Invalid source candidate word boundaries")
            rows[f"clip{i}"] = {
                "before": " ".join(w.w for w in words[max(0, start - 12) : start]),
                "clip": " ".join(w.w for w in words[start : end + 1]),
                "after": " ".join(w.w for w in words[end + 1 : end + 13]),
            }
        try:
            response, _ = _call_structured_llm(
                backend="local-omni",
                model_id=model_id,
                base_url=base_url,
                transport=transport,
                system_prompt=rank_sys_prompt,
                user_prompt=json.dumps(rows, ensure_ascii=False),
                schema={
                    "type": "object",
                    "properties": {key: ratings for key in rows},
                    "required": list(rows),
                },
                schema_name="hawedit_source_ranking",
                default_gemini_model="",
                api_key=None,
                local_max_tokens=1100,
            )
        except _ContextLimit:
            if len(batch_spans) <= 1:
                raise
            mid = len(batch_spans) // 2
            merged = _score_batch(offset_idx, batch_spans[:mid])
            merged.update(_score_batch(offset_idx + mid, batch_spans[mid:]))
            return merged
        if set(response) != set(rows):
            raise StoryEditorError("Local ranking did not score every source candidate")
        return response

    ranked = []
    for offset in range(0, len(spans), 3):
        batch = spans[offset : offset + 3]
        response = _score_batch(offset, batch)
        for i, (start, end) in enumerate(batch, offset + 1):
            key = f"clip{i}"
            row = response[key]
            if (
                not isinstance(row, dict)
                or type(row.get("score")) is not int
                or not 0 <= row["score"] <= 100
                or any(
                    not isinstance(row.get(k), str) or not row[k].strip()
                    for k in ("hook", "reason")
                )
            ):
                raise StoryEditorError(f"Invalid local editorial rating for {key}")
            ranked.append(
                MultiCutStoryRecipe(
                    story_id=f"shortlist-{start}-{end}",
                    keep_spans=(WordSpan(start, end, "setup"),),
                    drop_ranges=(),
                    visual_cues=(),
                    viral_score=row["score"] / 100.0,
                    hook_title_ckb=row["hook"].strip(),
                    rationale_ckb=row["reason"].strip(),
                )
            )
    return _distinct_recipes(ranked, max_stories)


def _protected_visual_cue_word_indices(
    words: Sequence[Word],
    keep_spans: Sequence[WordSpan],
    existing_drops: Sequence[DropRange],
    visual_cues: Sequence[VisualCue],
    det_fillers: frozenset[int] | set[int],
) -> set[int]:
    """Protect nominated visual_cues anchor words and their ±3-word spoken clause context."""
    existing_drop_set: set[int] = set()
    for dr in existing_drops:
        existing_drop_set.update(range(dr.start_word_idx, dr.end_word_idx + 1))
    protected: set[int] = set()
    n_words = len(words)
    for vc in visual_cues:
        anchor = vc.anchor_word_idx
        if not (0 <= anchor < n_words):
            continue
        containing = next(
            (sp for sp in keep_spans if sp.start_word_idx <= anchor <= sp.end_word_idx),
            None,
        )
        if containing is None:
            continue
        protected.add(anchor)
        # Protect up to 3 clause words on the left (stopping at existing drops, pauses, or closers).
        lo_bound = max(containing.start_word_idx, anchor - 3)
        for k in range(anchor - 1, lo_bound - 1, -1):
            if k in existing_drop_set:
                break
            if words[k + 1].start_ms - words[k].end_ms >= 500:
                break
            if _is_kurdish_clause_closer(words[k].w):
                break
            if k not in det_fillers:
                protected.add(k)
        # Protect up to 3 clause words on the right (stopping after a clause closer or pause).
        hi_bound = min(containing.end_word_idx, anchor + 3)
        for k in range(anchor + 1, hi_bound + 1):
            if k in existing_drop_set:
                break
            if words[k].start_ms - words[k - 1].end_ms >= 500:
                break
            if k not in det_fillers:
                protected.add(k)
            if _is_kurdish_clause_closer(words[k].w):
                break
    return protected


def refine_story_pruning(
    words: Sequence[Word],
    recipe: MultiCutStoryRecipe,
    *,
    backend: StoryBackend,
    model_id: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    transport: Transport | None = None,
    min_kept_ms: int = 0,
    language: str = "ckb",
) -> MultiCutStoryRecipe:
    """Pass 2 line-by-line Master Editor: catch stumbles, crutches & upgrade visual cues."""
    lang_profile = _resolve_story_language_profile(language, words)
    lang_label = "Kurdish" if lang_profile.code == "ckb" else _language_display_name(lang_profile)
    n_words = len(words)
    if n_words and (recipe.keep_spans or recipe.drop_ranges or recipe.cold_open_span is not None):
        _validate_recipe_word_bounds(words, recipe)
    kept_set: set[int] = set()
    beat_lines: list[str] = []
    for sp in recipe.keep_spans:
        indices = [i for i in range(sp.start_word_idx, sp.end_word_idx + 1) if 0 <= i < n_words]
        kept_set.update(indices)
        beat_lines.append(
            f"[{sp.role.upper()} {sp.start_word_idx}..{sp.end_word_idx}] "
            + " ".join(f"{i}:{words[i].w}" for i in indices)
        )
    if not kept_set:
        return recipe

    existing_drops_txt = (
        "\n".join(
            f"- {dr.start_word_idx}..{dr.end_word_idx} ({dr.kind}): "
            + " ".join(words[i].w for i in range(dr.start_word_idx, dr.end_word_idx + 1))
            for dr in recipe.drop_ranges
        )
        if recipe.drop_ranges
        else "none"
    )
    if lang_profile.code == "ckb":
        filler_single_lexicon: frozenset[str] = _AUTO_PRUNE_FILLER_SINGLES
    else:
        filler_single_lexicon = frozenset(
            t.lower() if not lang_profile.is_rtl else t
            for t in lang_profile.filler_tokens
            if " " not in t
        )
    single_fillers = {
        wi
        for wi in kept_set
        if (
            (
                words[wi].w.strip().strip(_STRIP_PUNCT_FILLER).lower()
                if not lang_profile.is_rtl
                else words[wi].w.strip().strip(_STRIP_PUNCT_FILLER)
            )
            in filler_single_lexicon
        )
    }
    protected_cue_words = _protected_visual_cue_word_indices(
        words, recipe.keep_spans, recipe.drop_ranges, recipe.visual_cues, single_fillers
    )
    det_fillers = (
        _detect_spoken_filler_indices(words, recipe.keep_spans) - protected_cue_words
        if lang_profile.code == "ckb"
        else single_fillers - protected_cue_words
    )
    protected_cues_lines = [
        f"- anchor {vc.anchor_word_idx} ({vc.layout}"
        + (f", stat={vc.stat_hero!r}" if vc.stat_hero else "")
        + "): "
        + " ".join(
            f"{i}:{words[i].w}"
            for i in range(max(0, vc.anchor_word_idx - 2), min(n_words, vc.anchor_word_idx + 3))
            if i in kept_set
        )
        for vc in recipe.visual_cues
        if vc.anchor_word_idx in kept_set
    ]
    protected_cues_block = (
        "Protected Pass-1 visual_cues anchors (DO NOT drop these anchor words or their "
        "immediate ±3-word spoken clause):\n" + "\n".join(protected_cues_lines) + "\n\n"
        if protected_cues_lines
        else ""
    )
    user_prompt = (
        f"Story ID: {recipe.story_id}\n"
        f"Current {lang_label} Hook Title: {recipe.hook_title_ckb}\n"
        f"Pass-1 drop_ranges:\n{existing_drops_txt}\n\n"
        f"{protected_cues_block}"
        f"WORD-INDEXED STORY BEATS (inspect EVERY word for stumbles, repeated restarts, "
        f"{lang_label} verbal crutches, and non-essential hedges; return the COMPLETE final "
        "`drop_ranges` and 2-4 concrete `visual_cues` anchored to surviving word indices):\n"
        + "\n".join(beat_lines)
        + "\n"
    )
    payload, _ = _call_structured_llm(
        backend=backend,
        system_prompt=_story_refiner_system_prompt(lang_profile),
        user_prompt=user_prompt,
        schema=STORY_REFINER_SCHEMA,
        schema_name="hawedit_v11_story_refiner",
        model_id=model_id,
        default_gemini_model=DEFAULT_STORY_ARCHITECT_MODEL,
        api_key=api_key,
        base_url=base_url,
        transport=transport,
        local_reasoning_effort="none",
        gemini_thinking_budget=DEFAULT_GEMINI_STORY_THINKING_BUDGET,
    )

    whole_beat_bounds: set[tuple[int, int]] = {
        (sp.start_word_idx, sp.end_word_idx) for sp in recipe.keep_spans
    }

    def _micro_drop_allowed(ds: int, de: int, kind: DropKind) -> bool:
        """D-415: syntax-safe 1-3 word drops on every backend (was local-omni only)."""
        if de - ds > 2:
            return True
        non_filler: list[int] = []
        for wi in range(ds, de + 1):
            tok = words[wi].w.strip().strip(_STRIP_PUNCT_FILLER)
            tok_key = tok.lower() if not lang_profile.is_rtl else tok
            if wi in det_fillers or tok_key in filler_single_lexicon:
                continue
            nxt = words[wi + 1].w.strip().strip(_STRIP_PUNCT_FILLER) if wi + 1 < len(words) else ""
            prv = words[wi - 1].w.strip().strip(_STRIP_PUNCT_FILLER) if wi > 0 else ""
            # Allow genuine partial-word slips (e.g. 'پۆست پۆدکاستە') or exact neighbor repeats.
            is_slip = (
                len(tok) >= 2
                and tok not in _NON_STUMBLE_FUNC_WORDS
                and (
                    (nxt and (tok == nxt or (len(nxt) > len(tok) and nxt[:2] == tok[:2])))
                    or (prv and tok == prv)
                )
            )
            if not is_slip:
                non_filler.append(wi)
        if not non_filler:
            return True
        if (de - ds) <= 1 and kind in ("filler", "stumble"):
            return False
        return not _splice_breaks_clause(words, ds, de, kept_set, set(non_filler))

    new_drops: list[DropRange] = [
        dr
        for dr in recipe.drop_ranges
        if _micro_drop_allowed(dr.start_word_idx, dr.end_word_idx, dr.kind)
    ]
    seen_spans: set[tuple[int, int]] = {(dr.start_word_idx, dr.end_word_idx) for dr in new_drops}

    raw_drops = payload.get("drop_ranges")
    if isinstance(raw_drops, list):
        for dr in raw_drops:
            if not isinstance(dr, Mapping):
                continue
            ds = dr.get("start_word_idx")
            de = dr.get("end_word_idx")
            kind_raw = str(dr.get("kind", "filler")).strip()
            reason = str(dr.get("reason", "")).strip()
            if type(ds) is not int or type(de) is not int or de < ds:
                continue
            if not all(wi in kept_set for wi in range(ds, de + 1)):
                continue
            if (ds, de) in seen_spans:
                continue
            kind: DropKind = kind_raw if kind_raw in _VALID_DROP_KINDS else "filler"  # type: ignore[assignment]
            if not _micro_drop_allowed(ds, de, kind):
                continue
            # Protect nominated visual_cues / stat_card anchor words & ±3-word spoken clause
            # unless the drop removes an entire beat.
            if (
                protected_cue_words
                and (ds, de) not in whole_beat_bounds
                and any(wi in protected_cue_words for wi in range(ds, de + 1))
            ):
                continue
            seen_spans.add((ds, de))
            new_drops.append(
                DropRange(start_word_idx=ds, end_word_idx=de, kind=kind, reason=reason)
            )

    new_drops = _apply_splice_density_budget(
        words, recipe.keep_spans, new_drops, det_fillers | single_fillers
    )

    # Guard: never exceed 45% word pruning, drop below 12 surviving words, or starve a winning
    # story below min_kept_ms into post-compile quarantine (D-398).
    dropped_set: set[int] = set()
    for dr in new_drops:
        dropped_set.update(range(dr.start_word_idx, dr.end_word_idx + 1))
    if len(dropped_set) > int(len(kept_set) * 0.45) or (len(kept_set) - len(dropped_set)) < 12:
        final_drops = recipe.drop_ranges
        dropped_set = set()
        for dr in final_drops:
            dropped_set.update(range(dr.start_word_idx, dr.end_word_idx + 1))
    else:
        sorted_drops = tuple(sorted(new_drops, key=lambda d: (d.start_word_idx, d.end_word_idx)))
        if (
            min_kept_ms > 0
            and _estimate_kept_duration_ms(words, recipe.keep_spans, sorted_drops) < min_kept_ms
        ):
            # Prioritize surgical stumbles/fillers first; skip larger tangent/clause drops that
            # would push the story below the minimum duration floor.
            kind_prio = {"stumble": 0, "filler": 1, "redundant_clause": 2, "tangent": 3}
            kept_drops: list[DropRange] = list(recipe.drop_ranges)
            existing_keys = {(d.start_word_idx, d.end_word_idx) for d in kept_drops}
            extra = sorted(
                (
                    d
                    for d in sorted_drops
                    if (d.start_word_idx, d.end_word_idx) not in existing_keys
                ),
                key=lambda d: (kind_prio.get(d.kind, 2), d.end_word_idx - d.start_word_idx),
            )
            for cand in extra:
                trial = (*kept_drops, cand)
                if _estimate_kept_duration_ms(words, recipe.keep_spans, trial) >= min_kept_ms:
                    kept_drops.append(cand)
            final_drops = tuple(
                sorted(kept_drops, key=lambda d: (d.start_word_idx, d.end_word_idx))
            )
            dropped_set = set()
            for dr in final_drops:
                dropped_set.update(range(dr.start_word_idx, dr.end_word_idx + 1))
        else:
            final_drops = sorted_drops

    refined_cues: list[VisualCue] = []
    raw_cues = payload.get("visual_cues")
    if isinstance(raw_cues, list):
        for vc in raw_cues:
            if not isinstance(vc, Mapping):
                continue
            anchor = vc.get("anchor_word_idx")
            dur = vc.get("duration_ms", 2600)
            layout_raw = str(vc.get("layout", "broll_pip")).strip()
            query_en = str(vc.get("query_en", "")).strip()
            stat_hero = str(vc.get("stat_hero", "")).strip()
            label_ckb = str(vc.get("label_ckb", "")).strip()
            if type(anchor) is not int or anchor not in kept_set or anchor in dropped_set:
                continue
            if not query_en:
                continue
            dur_int = max(1_500, min(5_000, int(dur) if type(dur) is int else 2_600))
            layout: VisualCueLayout = (
                layout_raw if layout_raw in _VALID_CUE_LAYOUTS else "broll_pip"  # type: ignore[assignment]
            )
            refined_cues.append(
                VisualCue(
                    anchor_word_idx=anchor,
                    duration_ms=dur_int,
                    layout=layout,
                    query_en=query_en,
                    stat_hero=stat_hero,
                    label_ckb=label_ckb,
                )
            )
    preserved_stats = [
        vc
        for vc in recipe.visual_cues
        if vc.layout == "stat_card" and vc.anchor_word_idx not in dropped_set
    ]
    if refined_cues:
        stat_anchors = {vc.anchor_word_idx for vc in preserved_stats}
        merged_cues = [
            *preserved_stats,
            *(vc for vc in refined_cues if vc.anchor_word_idx not in stat_anchors),
        ]
        final_cues = tuple(merged_cues[:5])
    else:
        final_cues = tuple(vc for vc in recipe.visual_cues if vc.anchor_word_idx not in dropped_set)
    hook_cand = str(payload.get("hook_title_ckb") or "").strip()
    final_hook = hook_cand if hook_cand and len(hook_cand) >= 4 else recipe.hook_title_ckb
    if recipe.story_id.startswith("shortlist-"):
        final_hook = recipe.hook_title_ckb
    hook_stems, body_stems = _extract_story_subject_stems(final_hook, words, recipe.keep_spans)
    co_dropped = dropped_set | det_fillers
    b0_stems = _beat0_stems(words, recipe.keep_spans, co_dropped)
    final_cold_open = recipe.cold_open_span
    final_co_bonus = -10
    if final_cold_open is not None:
        co_s0 = _snap_cold_open_start_safe(
            words,
            final_cold_open.start_word_idx,
            final_cold_open.end_word_idx,
            dropped=co_dropped,
            language=lang_profile.code,
        )
        co_e0 = _trim_cold_open_trailing_orphan(
            words, co_s0, final_cold_open.end_word_idx, dropped=co_dropped
        )
        co_kept0 = [k for k in range(co_s0, co_e0 + 1) if 0 <= k < n_words and k not in co_dropped]
        co_drops0 = [k for k in range(co_s0, co_e0 + 1) if k in co_dropped]
        if len(co_kept0) < 3 or len(co_drops0) > 3:
            final_cold_open = None
        else:
            co_s0, co_e0 = co_kept0[0], co_kept0[-1]
            ok0, final_co_bonus = _cold_open_subject_closure_ok(
                words,
                co_s0,
                co_e0,
                hook_stems,
                body_stems,
                dropped=co_dropped,
                beat0_stems=b0_stems,
                language=lang_profile.code,
            )
            bad_co_start0 = _is_cold_open_weak_start(
                words, co_s0, co_e0, language=lang_profile.code
            ) or _cold_open_preceded_by_bound_modifier(words, co_s0, language=lang_profile.code)
            bad_co_end0 = (
                words[co_e0].w.strip(_HOOK_EDGE) in _DANGLING_ENDING_TAILS
                or _ends_on_unclosed_conditional(words, co_s0, co_e0, dropped=co_dropped)
                is not None
                if lang_profile.code == "ckb"
                else (
                    words[co_e0].w.strip(_HOOK_EDGE).lower() in lang_profile.dangling_conjunctions
                )
            )
            if not ok0 or bad_co_start0 or bad_co_end0:
                final_cold_open = None
            elif co_s0 != final_cold_open.start_word_idx or co_e0 != final_cold_open.end_word_idx:
                final_cold_open = WordSpan(
                    start_word_idx=co_s0, end_word_idx=co_e0, role="cold_open"
                )
    co_s = payload.get("cold_open_start_word_idx")
    co_e = payload.get("cold_open_end_word_idx")
    if (
        not recipe.story_id.startswith("shortlist-")
        and type(co_s) is int
        and type(co_e) is int
        and 0 <= co_s <= co_e < n_words
        and co_s in kept_set
        and co_e in kept_set
        and co_s != recipe.keep_spans[0].start_word_idx
    ):
        co_s = _snap_cold_open_start_safe(
            words, co_s, co_e, dropped=co_dropped, language=lang_profile.code
        )
        co_e = _trim_cold_open_trailing_orphan(words, co_s, co_e, dropped=co_dropped)
        co_kept = [k for k in range(co_s, co_e + 1) if k not in co_dropped]
        co_drops_in = tuple(
            DropRange(k, k, "filler", "co") for k in range(co_s, co_e + 1) if k in co_dropped
        )
        if len(co_kept) >= 3 and len(co_drops_in) <= 3:
            co_s, co_e = co_kept[0], co_kept[-1]
            co_dur = _estimate_kept_duration_ms(
                words, (WordSpan(co_s, co_e, "cold_open"),), co_drops_in
            )
            co_toks = [words[k].w.strip(_HOOK_EDGE) for k in co_kept]
            co_has_meta = (
                any(t in _COLD_OPEN_META_TOKENS or _is_laughter_token(t) for t in co_toks)
                or (len(co_toks) >= 2 and co_toks[0] == "پێش" and co_toks[1] == "ئەوەی")
                or (len(co_toks) >= 2 and co_toks[0] == "من" and co_toks[1] == "مەبەستم")
            )
            co_ok, co_bonus = _cold_open_subject_closure_ok(
                words,
                co_s,
                co_e,
                hook_stems,
                body_stems,
                dropped=co_dropped,
                beat0_stems=b0_stems,
                language=lang_profile.code,
            )
            co_bad_start = _is_cold_open_weak_start(
                words, co_s, co_e, language=lang_profile.code
            ) or _cold_open_preceded_by_bound_modifier(words, co_s, language=lang_profile.code)
            co_bad_end = (
                words[co_e].w.strip(_HOOK_EDGE) in _DANGLING_ENDING_TAILS
                or _ends_on_unclosed_conditional(words, co_s, co_e, dropped=co_dropped) is not None
                if lang_profile.code == "ckb"
                else (words[co_e].w.strip(_HOOK_EDGE).lower() in lang_profile.dangling_conjunctions)
            )
            if (
                1_400 <= co_dur <= 4_500
                and co_ok
                and (final_cold_open is None or co_bonus >= final_co_bonus)
                and not co_has_meta
                and not co_bad_start
                and not co_bad_end
            ):
                final_cold_open = WordSpan(start_word_idx=co_s, end_word_idx=co_e, role="cold_open")
    refined = replace(
        recipe,
        hook_title_ckb=final_hook,
        drop_ranges=final_drops,
        visual_cues=final_cues,
        cold_open_span=final_cold_open,
    )
    return _trim_trailing_dangling_clause(
        words, refined, min_kept_ms=min_kept_ms, language=lang_profile.code
    )


def _render_recipe_texts(
    words: Sequence[Word],
    recipe: MultiCutStoryRecipe,
) -> tuple[str, str]:
    dropped: set[int] = set()
    for dr in recipe.drop_ranges:
        dropped.update(range(dr.start_word_idx, dr.end_word_idx + 1))
    orig_parts: list[str] = []
    edited_parts: list[str] = []
    for sp in recipe.keep_spans:
        beat_orig = [words[i].w for i in range(sp.start_word_idx, sp.end_word_idx + 1)]
        beat_edit = [
            words[i].w for i in range(sp.start_word_idx, sp.end_word_idx + 1) if i not in dropped
        ]
        orig_parts.append(f"[{sp.role.upper()}] " + " ".join(beat_orig))
        edited_parts.append(f"[{sp.role.upper()}] " + " ".join(beat_edit))
    return "\n".join(orig_parts), "\n".join(edited_parts)


def _meaning_verifier_system_prompt(profile: LanguageProfile) -> str:
    if profile.code == "ckb":
        return MEANING_VERIFIER_SYSTEM_PROMPT
    lang_name = _language_display_name(profile)
    fillers_sample = ", ".join(f"`{t}`" for t in sorted(profile.filler_tokens)[:8])
    return (
        f"You are the Strict {lang_name} Editorial Integrity Verifier for HawEdit V10.2.\n"
        f"You compare the ORIGINAL spoken {lang_name} passage against the PRUNED passage after "
        "removing numbered `drop_ranges`.\n"
        "Your ONLY job is to flag any `drop_range` index whose removal:\n"
        "- flips or weakens a negation or contrast,\n"
        "- changes a number, attribution, or factual claim,\n"
        f"- breaks {lang_name} grammar so the spliced sentence sounds nonsensical or choppy.\n"
        f"Legitimate removals of fillers ({fillers_sample}), stumbles, "
        "and truly redundant hedging MUST be APPROVED (do NOT restore pure fillers).\n"
        "Return ONLY valid JSON matching the schema: `approved` (true if zero drops need "
        "restoring), `restore_drop_indices` (0-based indices into `drop_ranges` that must be "
        f"kept/restored), and `reason_ckb` (short {lang_name} explanation)."
    )


def verify_story_meaning_preservation(
    words: Sequence[Word],
    recipe: MultiCutStoryRecipe,
    *,
    backend: StoryBackend,
    model_id: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    transport: Transport | None = None,
    language: str = "ckb",
) -> tuple[MultiCutStoryRecipe, MeaningVerificationResult]:
    """Verify pruned DropRanges preserve speaker meaning; surgically restore risky drops."""
    lang_profile = _resolve_story_language_profile(language, words)
    if not recipe.drop_ranges:
        no_drop_reason = (
            "هیچ لابردنێک نییە؛ دەقەکە تەواو پارێزراوە."
            if lang_profile.code == "ckb"
            else (
                "لا توجد محذوفات؛ النص محفوظ بالكامل."
                if lang_profile.code == "ar"
                else "No drops; transcript fully preserved."
            )
        )
        return (
            recipe,
            MeaningVerificationResult(
                approved=True,
                restored_drop_indices=(),
                reason_ckb=no_drop_reason,
                model_id=model_id or DEFAULT_STORY_VERIFIER_MODEL,
            ),
        )

    _validate_recipe_word_bounds(words, recipe)
    original_ckb, edited_ckb = _render_recipe_texts(words, recipe)
    drop_lines = "\n".join(
        f"drop[{idx}] ({dr.kind}, words {dr.start_word_idx}..{dr.end_word_idx}): "
        f"{' '.join(words[i].w for i in range(dr.start_word_idx, dr.end_word_idx + 1))} "
        f"(reason: {dr.reason})"
        for idx, dr in enumerate(recipe.drop_ranges)
    )
    user_prompt = (
        f"Story ID: {recipe.story_id}\n\n"
        f"ORIGINAL SPOKEN BEATS:\n{original_ckb}\n\n"
        f"PROPOSED DROP RANGES:\n{drop_lines}\n\n"
        f"PRUNED RESULT:\n{edited_ckb}\n"
    )
    payload, used_model = _call_structured_llm(
        backend=backend,
        system_prompt=_meaning_verifier_system_prompt(lang_profile),
        user_prompt=user_prompt,
        schema=MEANING_CHECK_SCHEMA,
        schema_name="hawedit_v10_meaning_check",
        model_id=model_id,
        default_gemini_model=DEFAULT_STORY_VERIFIER_MODEL,
        api_key=api_key,
        base_url=base_url,
        transport=transport,
        local_reasoning_effort="none",
        gemini_thinking_budget=DEFAULT_GEMINI_VERIFY_THINKING_BUDGET,
        gemini_timeout_s=DEFAULT_GEMINI_TEXT_TIMEOUT_S,
    )
    approved = bool(payload.get("approved", False))
    raw_restore = payload.get("restore_drop_indices", [])
    restored: list[int] = []
    if isinstance(raw_restore, list):
        for val in raw_restore:
            if type(val) is int and 0 <= val < len(recipe.drop_ranges) and val not in restored:
                restored.append(val)
    reason_ckb = str(payload.get("reason_ckb") or "").strip()

    if not approved and not restored:
        # Strict safety: if verifier rejected without indices, restore non-filler drops.
        restored = [
            idx
            for idx, dr in enumerate(recipe.drop_ranges)
            if dr.kind in ("redundant_clause", "tangent")
        ] or list(range(len(recipe.drop_ranges)))

    det_restore = (
        _deterministic_clause_restore(words, recipe) if lang_profile.code == "ckb" else set()
    )
    restored_set = set(restored) | det_restore
    surviving_drops = tuple(
        dr for idx, dr in enumerate(recipe.drop_ranges) if idx not in restored_set
    )
    updated_recipe = replace(recipe, drop_ranges=surviving_drops) if restored_set else recipe
    return (
        updated_recipe,
        MeaningVerificationResult(
            approved=not restored_set,
            restored_drop_indices=tuple(sorted(restored_set)),
            reason_ckb=reason_ckb,
            model_id=used_model,
        ),
    )


_BOOKEND_SNAP_SYSTEM_PROMPT: Final[str] = (
    "You are a senior Sorani Kurdish broadcast editor performing a final bookend sanity check "
    "on a viral short-form reel before rendering.\n"
    "You will receive the clip's OPENING words (with preceding source words) and CLOSING words "
    "(with following source words), each labeled [idx].\n"
    "Rules:\n"
    "1. OPENING (`opening_start_word_idx`): Keep CURRENT_START if it starts cleanly on an "
    "intelligible Kurdish thought. If CURRENT_START lacks its subject because the subject sits "
    "1..6 words earlier in the OPENING WINDOW, step `opening_start_word_idx` backward by -1..-6 "
    "words to include the subject. If the first 1..6 words are an unintelligible ASR garble, "
    "speaker stutter, broken tail from a prior sentence, or a bare 1-2 word bilingual topic "
    "heading (e.g. 'مێدیسن پزیشکی'), advance `opening_start_word_idx` forward by +1..+8 words "
    "to the first clean, intelligible hook word.\n"
    "2. CLOSING (`closing_end_word_idx`): The clip MUST end on a complete, resolved Sorani "
    "Kurdish sentence or punchline — NEVER on a speech-introducing quotative verb ('ئەڵێ', "
    "'دەڵێ', 'وتی', 'وتم'), NEVER mid-quote ('ئەڵێ نەبەخوا'), NEVER on an izafe noun head "
    "('بەشی', 'جۆری'), and NEVER with a stray unfinished new-sentence opener tacked onto the end "
    "(e.g. '...زانیارییان هەیە | خۆم جاری وایە', '...بوێ | من ماوەیەک زۆرە').\n"
    "   - If the punchline finishes within +1..+14 following words, EXTEND `closing_end_word_idx` "
    "forward to the exact closing verb/punchline word.\n"
    "   - If a stray new sentence started at the tail, TRIM `closing_end_word_idx` back (-1..-12) "
    "to the exact closing verb of the preceding finished sentence.\n"
    "   - If CURRENT_END already lands on a clean finished sentence, keep CURRENT_END.\n"
    "Return strict JSON matching the schema. Never invent indices outside the shown window."
)

_BOOKEND_SNAP_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "opening_start_word_idx": {"type": "integer"},
        "closing_end_word_idx": {"type": "integer"},
        "opening_reason": {"type": "string"},
        "closing_reason": {"type": "string"},
    },
    "required": [
        "opening_start_word_idx",
        "closing_end_word_idx",
        "opening_reason",
        "closing_reason",
    ],
}


def _bookend_snap_system_prompt(profile: LanguageProfile) -> str:
    if profile.code == "ckb":
        return _BOOKEND_SNAP_SYSTEM_PROMPT
    lang_name = _language_display_name(profile)
    return (
        f"You are a senior {lang_name} broadcast editor performing a final bookend sanity check "
        "on a viral short-form reel before rendering.\n"
        "You will receive the clip's OPENING words (with preceding source words) and CLOSING "
        "words (with following source words), each labeled [idx].\n"
        "Rules:\n"
        "1. OPENING (`opening_start_word_idx`): Keep CURRENT_START if it starts cleanly on an "
        f"intelligible {lang_name} thought. If CURRENT_START lacks its subject because the subject "
        "sits 1..6 words earlier in the OPENING WINDOW, step `opening_start_word_idx` backward by "
        "-1..-6 words to include it. If the first 1..6 words are an unintelligible ASR garble, "
        "speaker stutter, broken tail from a prior sentence, or a bare 1-2 word topic heading, "
        "advance `opening_start_word_idx` forward by +1..+8 words to the first clean hook word.\n"
        "2. CLOSING (`closing_end_word_idx`): The clip MUST end on a complete, resolved "
        f"{lang_name} sentence or punchline — never on a dangling conjunction, mid-quote, or "
        "stray unfinished new-sentence opener tacked onto the end.\n"
        "   - If the punchline finishes within +1..+14 following words, EXTEND "
        "`closing_end_word_idx` forward to the exact closing word.\n"
        "   - If a stray new sentence started at the tail, TRIM `closing_end_word_idx` back "
        "(-1..-12) to the exact closing word of the preceding finished sentence.\n"
        "   - If CURRENT_END already lands on a clean finished sentence, keep CURRENT_END.\n"
        "Return strict JSON matching the schema. Never invent indices outside the shown window."
    )


def snap_story_bookends_with_llm(
    words: Sequence[Word],
    recipe: MultiCutStoryRecipe,
    *,
    backend: StoryBackend,
    max_duration_ms: int,
    min_duration_ms: int = 22_000,
    model_id: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    transport: Transport | None = None,
    language: str = "ckb",
) -> MultiCutStoryRecipe:
    """Fast thinkingBudget=0 bookend boundary snap for clean openings & punchline endings."""
    if not words or not recipe.keep_spans:
        return recipe
    lang_profile = _resolve_story_language_profile(language, words)
    n_words = len(words)
    first_sp = recipe.keep_spans[0]
    last_sp = recipe.keep_spans[-1]
    orig_start = first_sp.start_word_idx
    orig_end = last_sp.end_word_idx
    if orig_start < 0 or orig_end >= n_words or orig_start >= orig_end:
        return recipe

    open_lo = max(0, orig_start - 6)
    open_hi = min(first_sp.end_word_idx, orig_start + 14)
    close_lo = max(last_sp.start_word_idx, orig_end - 16)
    close_hi = min(n_words - 1, orig_end + 14)

    open_str = " ".join(f"[{i}]{words[i].w}" for i in range(open_lo, open_hi + 1))
    close_str = " ".join(f"[{i}]{words[i].w}" for i in range(close_lo, close_hi + 1))
    open_max = min(first_sp.end_word_idx - 3, orig_start + 8)
    close_min = max(last_sp.start_word_idx + 4, orig_end - 12)
    user_prompt = (
        f"Story ID: {recipe.story_id}\n"
        f"CURRENT_START: {orig_start} (allowed range: {open_lo}..{open_max})\n"
        f"OPENING WINDOW:\n{open_str}\n\n"
        f"CURRENT_END: {orig_end} (allowed range: {close_min}..{close_hi})\n"
        f"CLOSING WINDOW:\n{close_str}\n"
    )
    payload, _ = _call_structured_llm(
        backend=backend,
        system_prompt=_bookend_snap_system_prompt(lang_profile),
        user_prompt=user_prompt,
        schema=_BOOKEND_SNAP_SCHEMA,
        schema_name="hawedit_bookend_snap",
        model_id=model_id,
        default_gemini_model=DEFAULT_STORY_VERIFIER_MODEL,
        api_key=api_key,
        base_url=base_url,
        transport=transport,
        local_reasoning_effort="none",
        gemini_thinking_budget=0,
        gemini_timeout_s=DEFAULT_GEMINI_TEXT_TIMEOUT_S,
    )

    raw_start = payload.get("opening_start_word_idx")
    raw_end = payload.get("closing_end_word_idx")
    new_start = orig_start
    if type(raw_start) is int and open_lo <= raw_start <= open_max and raw_start < n_words:
        new_start = raw_start

    new_end = orig_end
    if (
        type(raw_end) is int
        and max(last_sp.start_word_idx + 4, orig_end - 12) <= raw_end <= close_hi
        and raw_end < n_words
    ):
        # Accept extension/trim only when it does not degrade a clean ending into an unclosed tail.
        orig_clean = _is_clean_clause_end(
            words, orig_end, last_sp.start_word_idx, language=lang_profile.code
        ) and (
            lang_profile.code != "ckb"
            or _ends_on_unclosed_conditional(words, last_sp.start_word_idx, orig_end) is None
        )
        cand_clean = _is_clean_clause_end(
            words, raw_end, last_sp.start_word_idx, language=lang_profile.code
        ) and (
            lang_profile.code != "ckb"
            or _ends_on_unclosed_conditional(words, last_sp.start_word_idx, raw_end) is None
        )
        if cand_clean or not orig_clean:
            new_end = raw_end

    if new_start < orig_start:
        # Backward subject recovery is strictly bounded by max_duration_ms.
        probe_spans: tuple[WordSpan, ...] = (
            (WordSpan(new_start, new_end, first_sp.role),)
            if len(recipe.keep_spans) == 1
            else (
                WordSpan(new_start, first_sp.end_word_idx, first_sp.role),
                *recipe.keep_spans[1:-1],
                WordSpan(last_sp.start_word_idx, new_end, last_sp.role),
            )
        )
        probe_kept = {
            wi for sp in probe_spans for wi in range(sp.start_word_idx, sp.end_word_idx + 1)
        }
        probe_drops = tuple(
            dr
            for dr in recipe.drop_ranges
            if all(wi in probe_kept for wi in range(dr.start_word_idx, dr.end_word_idx + 1))
        )
        if _estimate_kept_duration_ms(words, probe_spans, probe_drops) > max_duration_ms:
            new_start = orig_start

    if new_start == orig_start and new_end == orig_end:
        return recipe

    if len(recipe.keep_spans) == 1:
        if new_start >= new_end - 3:
            return recipe
        updated_spans: tuple[WordSpan, ...] = (WordSpan(new_start, new_end, first_sp.role),)
    else:
        updated_spans = (
            WordSpan(new_start, first_sp.end_word_idx, first_sp.role),
            *recipe.keep_spans[1:-1],
            WordSpan(last_sp.start_word_idx, new_end, last_sp.role),
        )

    kept_set: set[int] = set()
    for sp in updated_spans:
        kept_set.update(range(sp.start_word_idx, sp.end_word_idx + 1))
    updated_drops = tuple(
        dr
        for dr in recipe.drop_ranges
        if all(wi in kept_set for wi in range(dr.start_word_idx, dr.end_word_idx + 1))
    )
    est_dur = _estimate_kept_duration_ms(words, updated_spans, updated_drops)
    floor_ms = max(15_000, int(min_duration_ms * 0.72))
    if est_dur < floor_ms or est_dur > max_duration_ms + 3_500:
        return recipe

    dropped_set: set[int] = set()
    for dr in updated_drops:
        dropped_set.update(range(dr.start_word_idx, dr.end_word_idx + 1))
    updated_cues = tuple(
        vc
        for vc in recipe.visual_cues
        if vc.anchor_word_idx in kept_set and vc.anchor_word_idx not in dropped_set
    )
    updated_co = recipe.cold_open_span
    if updated_co is not None and not all(
        wi in kept_set for wi in range(updated_co.start_word_idx, updated_co.end_word_idx + 1)
    ):
        updated_co = None
    return replace(
        recipe,
        keep_spans=updated_spans,
        drop_ranges=updated_drops,
        visual_cues=updated_cues,
        cold_open_span=updated_co,
    )


def _is_laughter_token(tok: str) -> bool:
    """Return True for raw spoken Sorani laughter transcripts ('هاهاها', 'هەهە', 'هههه')."""
    return bool(tok) and (
        tok in CKB_LAUGHTER_TOKENS or "هاها" in tok or "هەهە" in tok or "هههه" in tok
    )


def _load_pcm16_mono_slice(
    audio_wav: Path, start_ms: int, end_ms: int
) -> tuple[Sequence[int], int, int] | None:
    """Read a bounded PCM16 mono WAV window aligned to whole seconds (zero index drift)."""
    if end_ms <= start_ms:
        return None
    if not audio_wav.is_file():
        raise FileNotFoundError(f"Audio WAV does not exist: {audio_wav}")
    offset_ms = (max(0, start_ms) // 1000) * 1000
    try:
        with wave.open(str(audio_wav), "rb") as wf:
            if wf.getnchannels() != 1 or wf.getsampwidth() != 2:
                raise ValueError(
                    f"Expected 16-bit mono PCM WAV at {audio_wav}, got "
                    f"ch={wf.getnchannels()} width={wf.getsampwidth()}"
                )
            sr = wf.getframerate()
            if sr <= 0:
                raise ValueError(f"Invalid sample rate {sr} in WAV {audio_wav}")
            total_frames = wf.getnframes()
            start_f = min(total_frames, (offset_ms // 1000) * sr)
            end_f = min(total_frames, max(start_f, int(math.ceil(end_ms * sr / 1000.0))))
            if end_f <= start_f:
                return None
            wf.setpos(start_f)
            raw = wf.readframes(end_f - start_f)
    except (wave.Error, EOFError) as exc:
        raise ValueError(f"Corrupt or unreadable WAV {audio_wav}: {exc}") from exc
    if not raw:
        return None
    samples: array[int] = array("h")
    samples.frombytes(raw)
    if sys.byteorder != "little":
        samples.byteswap()
    return samples, sr, offset_ms


def _load_pcm16_mono(audio_wav: Path) -> tuple[Sequence[int], int] | None:
    if not audio_wav.is_file():
        return None
    try:
        with wave.open(str(audio_wav), "rb") as wf:
            if wf.getnchannels() != 1 or wf.getsampwidth() != 2:
                return None
            sr = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
    except (wave.Error, OSError, EOFError):
        return None
    if not raw or sr <= 0:
        return None
    samples: array[int] = array("h")
    samples.frombytes(raw)
    if sys.byteorder != "little":
        samples.byteswap()
    return samples, sr


def snap_cut_to_rms_valley(
    samples: Sequence[int],
    sample_rate: int,
    target_ms: int,
    *,
    min_ms: int,
    max_ms: int,
    search_radius_ms: int = 40,
    window_ms: int = 10,
    step_ms: int = 5,
    cut_picker_mode: CutPickerMode = "stock",
) -> int:
    """Snap a cut timestamp into the lowest-energy 10 ms RMS valley within ``±search_radius_ms``."""
    if cut_picker_mode not in ("stock", "guarded", "unrestricted"):
        raise AudioCraftError(f"Unsupported cut_picker_mode: {cut_picker_mode!r}")
    if cut_picker_mode != "stock" and (not samples or sample_rate <= 0):
        raise AudioCraftError(
            f"cut_picker_mode={cut_picker_mode!r} requires non-empty PCM samples and "
            f"sample_rate > 0 (got len={len(samples)}, sample_rate={sample_rate}; "
            "zero silent fallback)"
        )
    lo = max(min_ms, target_ms - search_radius_ms)
    hi = min(max_ms, target_ms + search_radius_ms)
    if hi <= lo or not samples or sample_rate <= 0:
        return max(min_ms, min(max_ms, target_ms))

    win_n = max(1, (sample_rate * window_ms) // 1000)
    total_n = len(samples)
    if cut_picker_mode != "stock":
        # Preserve stock boundary parity when the search grid lies strictly beyond `samples`.
        lo_center = (lo * sample_rate) // 1000
        if max(0, lo_center - win_n // 2) >= total_n:
            return max(lo, min(hi, target_ms))
        return snap_cut_guarded(
            samples,
            sample_rate,
            target_ms,
            min_ms=min_ms,
            max_ms=max_ms,
            search_radius_ms=search_radius_ms,
            rms_window_ms=window_ms,
            step_ms=step_ms,
            mode=cut_picker_mode,
        ).snapped_ms

    best_t = max(lo, min(hi, target_ms))
    best_rms = float("inf")
    t = lo
    while t <= hi:
        center = int((t * sample_rate) // 1000)
        i0 = max(0, center - win_n // 2)
        i1 = min(total_n, i0 + win_n)
        if i1 > i0:
            sq = sum(s * s for s in samples[i0:i1])
            rms = math.sqrt(sq / (i1 - i0))
            if rms < best_rms - 1e-6 or (
                abs(rms - best_rms) <= 1e-6 and abs(t - target_ms) < abs(best_t - target_ms)
            ):
                best_rms = rms
                best_t = t
        t += step_ms
    return best_t


_AUTO_PRUNE_FILLER_SINGLES: Final[frozenset[str]] = frozenset(
    {
        "یانی",
        "یانى",
        "یەعنی",
        "یەعنى",
        "ئێ",
        "ئا",
        "ئە",
        "ئام",
        "ئێم",
        "ئمم",
        "ئوو",
        "ها",
        "م",
        "ئەها",
        "ئاها",
        "عەفو",
        "خە",
        "مەسەلەن",
        "وەڵا",
        "وەڵڵا",
        "وەڵای",
        "وەڵڵای",
        "بەوەڵا",
        "بەوەڵڵا",
        "بەخوا",
    }
)
_AUTO_PRUNE_FILLER_PHRASES: Final[tuple[tuple[str, ...], ...]] = (
    ("نازانم", "چی", "و", "چی"),
    ("و", "نازانم", "چی"),
    ("نازانم", "چی"),
    ("نازانم", "بەخوا"),
    ("بەخوا", "نازانم"),
    ("بە", "هەر", "حاڵ"),
    ("وەکو", "چۆن", "دەڵێی"),
    ("وەک", "چۆن", "دەڵێی"),
    ("وەکو", "وتم"),
    ("وەک", "وتم"),
    ("ئەگەر", "سەیرکەی"),
)
# Function words that legitimately precede/follow longer words sharing a prefix/suffix
# (e.g. 'بە بەردەوامی', 'لە لەندەن', 'بۆ بۆچوون') and must not be pruned as partial stumbles.
_NON_STUMBLE_FUNC_WORDS: Final[frozenset[str]] = frozenset(
    {
        "بە",
        "لە",
        "بۆ",
        "کە",
        "و",
        "یا",
        "یان",
        "تا",
        "تۆ",
        "من",
        "ئەو",
        "ئەم",
        "لەو",
        "لەم",
        "بەو",
        "بەم",
        "چ",
        "چی",
        "هەر",
        "هیچ",
        "بێ",
        "دە",
        "ئە",
        "نا",
        "نە",
        "لەسەر",
        "ناو",
    }
)
# Legitimate Kurdish emphatic reduplications (NEVER prune as stumbles, D-397).
_KURDISH_EMPHATIC_DOUBLES: Final[frozenset[str]] = frozenset(
    {
        "زۆر",
        "کەم",
        "وردە",
        "پەیتا",
        "جوان",
        "هێواش",
        "تاک",
        "جیا",
        "بەش",
        "پۆل",
        "دانە",
        "یەک",
        "دوو",
    }
)
_WEAK_OPENING_TAILS: Final[frozenset[str]] = frozenset(
    {
        "ئەوەیە",
        "ئاوایە",
        "دیارە",
        "ئەی",
        "و",
        "وە",
        "کە",
        "جا",
        "یانی",
        "ئێ",
        "ئا",
        "ئە",
        "تەبعەن",
    }
)
# Speech-introducing Sorani quotative verbs open a quote and NEVER close a clip on their own.
_SORANI_QUOTATIVE_VERBS: Final[frozenset[str]] = frozenset(
    {
        "ئەڵێ",
        "دەڵێ",
        "ئەڵێت",
        "دەڵێت",
        "ئەڵێم",
        "دەڵێم",
        "ئەڵێن",
        "دەڵێن",
        "ئەڵێین",
        "دەڵێین",
        "ئەڵێی",
        "دەڵێی",
        "وتم",
        "وتی",
        "وتیان",
        "وتت",
        "گوتی",
        "گوتم",
        "گوتیان",
        "ئەیوت",
        "دەیوت",
        "ئەموت",
        "دەموت",
        "بڵێ",
        "بڵێم",
        "بڵێی",
        "بڵێت",
        "بڵێن",
        "پرسی",
    }
)
# Sorani two-word new-sentence starters that must never sit at the end of a clip.
_INCOMPLETE_TAIL_BIGRAMS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("جاری", "وایە"),
        ("بۆ", "نموونە"),
        ("هەندێ", "جار"),
        ("هەندێک", "جار"),
        ("تۆ", "سەیرکە"),
        ("من", "شەخسەن"),
        ("ئەو", "کاتە"),
        ("ماوەیەک", "زۆرە"),
        ("ماوەیەکی", "زۆرە"),
        ("ماوەیەکی", "زۆر"),
        ("ساڵێک", "زۆرە"),
        ("زۆر", "دەمێکە"),
        ("پێش", "ئەوەی"),
        ("دوای", "ئەوەی"),
        ("کە", "شتێکە"),
        ("کە", "شتێکی"),
        ("کە", "ئەمە"),
    }
)
_DANGLING_ENDING_TAILS: Final[frozenset[str]] = (
    DANGLING_CONJUNCTIONS_CKB
    | _SORANI_QUOTATIVE_VERBS
    | frozenset(
        {
            "و",
            "بەس",
            "جا",
            "هتد",
            "ئەمانە",
            "ئەمانەیان",
            "تۆ",
            "من",
            "ئەو",
            "ئەم",
            "ئەوان",
            "فڵان",
            "وردە",
            "بەڵام",
            "کە",
            "بۆ",
            "لە",
            "بە",
            "ئەگەر",
            "ئیتر",
            "ئەوی",
            "جۆرە",
            "شێوەیە",
            "بابەتە",
            "شتە",
            "نازانم",
            "یاخود",
            "بەڵکو",
            "چونکە",
            "بۆیە",
            "ئەوەی",
            "ئەمەی",
            "هێشتا",
            "بتوانێت",
            "ئەتوانێت",
            "دەتوانێت",
            "لەسەر",
            "پێش",
            "دوای",
            "لەگەڵ",
            "دەبێ",
            "ئەبێ",
            "ئێ",
            "ئا",
            "بۆنمە",
            "هەموو",
            "گشتی",
            "تەواوی",
            "بەو",
            "لەو",
            "بەم",
            "لەم",
            "بەشی",
            "جۆری",
            "شێوەی",
            "بابەتی",
            "ئاستی",
            "کاتی",
            "ناوی",
            "زۆر",
            "کەمێک",
            "چەند",
            "چەندین",
            "تەنانەت",
            "بێجگە",
            "یەکێک",
            "هەندێ",
            "هەندێک",
            "جاری",
            "خۆم",
            "خۆی",
            "خۆت",
            "خۆمان",
            "تریش",
            "ئەوەش",
            "ئەمەش",
            "ئەوانەش",
            "دواتریش",
            "پاشانیش",
            *CKB_TRAILING_DISCOURSE_RESTARTS,
        }
    )
)
_TRAILING_TURN_OPENERS: Final[frozenset[str]] = frozenset(
    {
        "جا",
        "پێش",
        "باشە",
        "ئەی",
        "ئێستا",
        "کەواتە",
        "تایبەت",
        "بۆنمە",
        "ئیتر",
        "خۆم",
        "جاری",
        "هەندێ",
        "هەندێک",
        "بەڕاستی",
        "مەسەلەن",
        "سەیرکە",
        "ئینجا",
        "دواتر",
    }
)
_TRAILING_CATAPHORIC_VERBS: Final[frozenset[str]] = _SORANI_QUOTATIVE_VERBS | frozenset(
    {"دەگەڕێتەوە", "ئەگەڕێتەوە", "پەیوەستە", "دەوەستێتە", "دەچێتەوە", "ئەچێتەوە"}
)
_NON_CLOSING_MODALS: Final[frozenset[str]] = _SORANI_QUOTATIVE_VERBS | frozenset(
    {"بتوانێت", "ئەتوانێت", "دەتوانێت", "بتوانم", "ئەتوانم", "دەتوانم", "دەبێ", "ئەبێ"}
)
_STRIP_PUNCT_FILLER: Final[str] = ".,،!؟?؛;:\"'«»()"


_COLD_OPEN_ANAPHORIC_CLITICS: Final[frozenset[str]] = frozenset(
    {
        "لێی",
        "پێی",
        "تێی",
        "بۆی",
        "پێوەی",
        "لێوەی",
        "تێیدا",
        "تیایدا",
        "تیایە",
        "لەسەری",
        "لەگەڵی",
        "پێیان",
        "لێیان",
        "بۆیان",
    }
)
_CKB_BARE_3SG_LIGHT_VERBS: Final[frozenset[str]] = frozenset(
    {
        "ئەکا",
        "ئەکات",
        "ئەکاتەوە",
        "دەکا",
        "دەکات",
        "دەکاتەوە",
        "ئەبێ",
        "ئەبێت",
        "ئەبێتەوە",
        "ئەبێوە",
        "دەبێ",
        "دەبێت",
        "دەبێتەوە",
        "دەبێوە",
        "ئەدا",
        "ئەدات",
        "دەدا",
        "دەدات",
        "ئەیات",
        "ئەگرێ",
        "ئەگرێت",
        "دەگرێ",
        "دەگرێت",
        "ئەچێ",
        "ئەچێت",
        "دەچێ",
        "دەچێت",
        "ئەڵێ",
        "ئەڵێت",
        "دەڵێ",
        "دەڵێت",
        "ئەگەڕێتەوە",
        "دەگەڕێتەوە",
        "ئەمێنێتەوە",
        "دەمێنێتەوە",
    }
)
_CKB_EXPLICIT_SUBJECT_OPENERS: Final[frozenset[str]] = frozenset(
    {
        "من",
        "تۆ",
        "ئێمە",
        "ئەوان",
        "مرۆڤ",
        "خەڵک",
        "خەڵکی",
        "کۆمپیوتەر",
        "جیهان",
        "داهاتوو",
        "تەکنەلۆژیا",
        "کۆمەڵگا",
        "کۆمەڵگە",
        "کۆمەڵگەی",
        "زانست",
        "ژیری",
        "زمانی",
        "هەموو",
        "هەر",
        "کەس",
    }
)
_CKB_SUBJECT_SUFFIXES: Final[tuple[str, ...]] = (
    "ەکانی",
    "ەکان",
    "اکانی",
    "اکان",
    "ەکەت",
    "ەکەم",
    "ەکەی",
    "ەکە",
    "اکە",
    "ێکی",
    "ێک",
    "ییە",
    "یە",
    "یش",
    "ان",
    "ە",
    "ی",
)


def _trim_cold_open_leading_orphan(
    words: Sequence[Word],
    s_idx: int,
    e_idx: int,
    *,
    dropped: AbstractSet[int] = frozenset(),
) -> int:
    """Skip an isolated 1-2 word leading stub separated from the hook by a >= 420 ms pause."""
    kept = [k for k in range(s_idx, e_idx + 1) if 0 <= k < len(words) and k not in dropped]
    if not kept:
        return s_idx
    pos = 0
    for _ in range(2):
        if pos + 3 >= len(kept):
            break
        if (
            kept[pos + 1] == kept[pos] + 1
            and words[kept[pos + 1]].start_ms - words[kept[pos]].end_ms >= 420
        ):
            pos += 1
        else:
            break
    return kept[pos]


def _trim_cold_open_trailing_orphan(
    words: Sequence[Word],
    s_idx: int,
    e_idx: int,
    *,
    dropped: AbstractSet[int] = frozenset(),
) -> int:
    """Drop trailing isolated 1-word pause stubs or tacked-on interjections from a cold open."""
    kept = [k for k in range(s_idx, e_idx + 1) if 0 <= k < len(words) and k not in dropped]
    if not kept:
        return e_idx
    interjections = _COPULA_PREDICATES_CKB | frozenset(
        {"باشە", "بەڵێ", "بەڵی", "سەیرە", "تەواوە", "ڕاستە", "یانی", "وەڵا", "وەڵڵا", "ئێ", "ئا"}
    )
    end_pos = len(kept) - 1
    for _ in range(2):
        if end_pos < 3:
            break
        cur = kept[end_pos]
        prev = kept[end_pos - 1]
        tok = words[cur].w.strip(_HOOK_EDGE)
        if tok in _DANGLING_ENDING_TAILS:
            end_pos -= 1
            continue
        if prev == cur - 1 and (words[cur].start_ms - words[prev].end_ms) >= 320:
            end_pos -= 1
            continue
        if tok in interjections and _is_kurdish_clause_closer(words[prev].w):
            end_pos -= 1
            continue
        break
    return kept[end_pos]


def _sorani_subject_stem(raw_token: str) -> str:
    """Normalize a Sorani noun/content token to a stem for subject & hook-title alignment."""
    tok = raw_token.strip().strip(_STRIP_PUNCT_FILLER).strip(_HOOK_EDGE)
    if len(tok) < 3 or tok.isdecimal():
        return ""
    for suf in _CKB_SUBJECT_SUFFIXES:
        if tok.endswith(suf) and len(tok) - len(suf) >= 3:
            return tok[: -len(suf)]
    return tok


_GENERIC_LIGHT_VERB_SUBJECT_STEMS: Final[frozenset[str]] = frozenset(
    {"حساب", "ئیش", "کار", "شت", "باس", "قسە", "کردن", "بوون", "نموون", "نموونە"}
)


def _beat0_stems(
    words: Sequence[Word],
    recipe_keep_spans: Sequence[WordSpan],
    dropped: AbstractSet[int] = frozenset(),
) -> frozenset[str]:
    """Content stems (>= 4 chars) of the surviving Beat-0 words the cold open must bridge to."""
    if not recipe_keep_spans:
        return frozenset()
    sp = recipe_keep_spans[0]
    stems = {
        _sorani_subject_stem(words[i].w)
        for i in range(max(0, sp.start_word_idx), min(len(words), sp.end_word_idx + 1))
        if i not in dropped
    }
    return frozenset(s for s in stems if len(s) >= 4 and s not in _GENERIC_LIGHT_VERB_SUBJECT_STEMS)


def _extract_story_subject_stems(
    hook_title_ckb: str,
    words: Sequence[Word],
    keep_spans: Sequence[WordSpan],
) -> tuple[frozenset[str], frozenset[str]]:
    """Extract substantive Sorani subject stems from the hook title and kept story beats."""
    stop = (
        _COLD_OPEN_WEAK_STARTS
        | _DANGLING_ENDING_TAILS
        | _PREPOSITION_OBJECT_INTROS
        | _COPULA_PREDICATES_CKB
        | _CKB_BARE_3SG_LIGHT_VERBS
        | _GENERIC_LIGHT_VERB_SUBJECT_STEMS
        | frozenset({"دەبێتە", "ئەبێتە", "بۆچی", "چۆن", "چییە", "کێ", "زۆر", "کەم", "وەکو", "وەک"})
    )
    hook_stems: set[str] = set()
    for raw in hook_title_ckb.split():
        clean = raw.strip(_HOOK_EDGE)
        if clean in stop:
            continue
        stem = _sorani_subject_stem(clean)
        if len(stem) >= 3 and stem not in stop:
            hook_stems.add(stem)
    counts: dict[str, int] = {}
    n_words = len(words)
    for sp in keep_spans:
        for idx in range(sp.start_word_idx, min(sp.end_word_idx + 1, n_words)):
            clean = words[idx].w.strip(_HOOK_EDGE)
            if clean in stop:
                continue
            stem = _sorani_subject_stem(clean)
            if len(stem) >= 4 and stem not in stop:
                counts[stem] = counts.get(stem, 0) + 1
    body_stems = frozenset(stem for stem, cnt in counts.items() if cnt >= 2)
    return frozenset(hook_stems), body_stems


def _is_definite_or_explicit_subject(raw_tok: str, hook_stems: frozenset[str]) -> bool:
    """True when ``raw_tok`` names an explicit Sorani subject rather than a bare preverb."""
    tok = raw_tok.strip(_HOOK_EDGE)
    if not tok:
        return False
    if tok in _CKB_EXPLICIT_SUBJECT_OPENERS:
        return True
    if tok.endswith(("ەکە", "ەکان", "اکە", "اکان", "ێک", "ێکی")) and len(tok) >= 5:
        return True
    stem = _sorani_subject_stem(tok)
    return bool(stem and stem in hook_stems)


_COLD_OPEN_DANGLING_QUOTATIVES: Final[frozenset[str]] = frozenset(
    {"ئەڵێن", "دەڵێن", "ئەڵێ", "دەڵێ", "وتی", "وتیان", "بڵێ", "بڵێن"}
)


def _closes_cold_open_clause(
    words: Sequence[Word],
    e_idx: int,
    s_idx: int,
    *,
    dropped: AbstractSet[int] = frozenset(),
) -> bool:
    """True when ``words[s_idx..e_idx]`` ends on a closed Sorani verb or copula complement."""
    if words[e_idx].w.strip(_HOOK_EDGE) in _COLD_OPEN_DANGLING_QUOTATIVES:
        return False
    if _is_kurdish_clause_closer(words[e_idx].w) or _closes_with_copula_complement(
        words, e_idx, s_idx, dropped=dropped
    ):
        return True
    kept = [k for k in range(s_idx, e_idx + 1) if 0 <= k < len(words) and k not in dropped]
    if len(kept) >= 2 and kept[-1] == e_idx:
        prev_tok = words[kept[-2]].w.strip(_HOOK_EDGE)
        cur_tok = words[e_idx].w.strip(_HOOK_EDGE)
        if (
            prev_tok in {"ئەی", "دەی", "ئە", "دە"}
            and len(cur_tok) >= 3
            and cur_tok.endswith(("یت", "ێت", "ێ", "ن", "م"))
        ):
            return True
    return False


_EN_PRECEDING_BOUND_MODIFIERS: Final[frozenset[str]] = frozenset(
    {
        "the",
        "a",
        "an",
        "my",
        "your",
        "his",
        "her",
        "its",
        "our",
        "their",
        "this",
        "that",
        "these",
        "those",
        "of",
        "in",
        "on",
        "to",
        "for",
        "with",
        "by",
        "from",
    }
)
_AR_PRECEDING_BOUND_MODIFIERS: Final[frozenset[str]] = frozenset(
    {"هذا", "هذه", "ذلك", "تلك", "بسبب", "في", "من", "على", "إلى", "عن", "مع"}
)
_COLD_OPEN_SKIPPABLE_LEADERS_EN: Final[frozenset[str]] = frozenset(
    {"so", "well", "because", "but", "and"}
)
_COLD_OPEN_SKIPPABLE_LEADERS_AR: Final[frozenset[str]] = frozenset(
    {"لأن", "ولكن", "لكن", "و", "ف", "يعني", "طيب"}
)
_COLD_OPEN_SKIPPABLE_LEADERS_CKB: Final[frozenset[str]] = CKB_SUBJECT_SKIP_FILLERS | frozenset(
    {
        "چونکە",
        "بۆیە",
        "بەڵام",
        "جا",
        "کەواتە",
        "ئینجا",
        "ئێستا",
        "باشە",
        "وەڵا",
        "وەڵڵا",
        "وەڵای",
        "وەڵڵای",
        "بەڵێ",
    }
)


def _cold_open_preceded_by_bound_modifier(
    words: Sequence[Word], s_idx: int, *, language: str = "ckb"
) -> bool:
    """Return True if ``words[s_idx - 1]`` is a bound demonstrative/preposition (mid-NP cut)."""
    if s_idx <= 0 or s_idx >= len(words):
        return False
    prev_raw = words[s_idx - 1].w
    if prev_raw.rstrip("""'"»""").endswith(tuple(_HOOK_TERMINAL)):
        return False
    prev_tok = prev_raw.strip(_HOOK_EDGE)
    if not prev_tok:
        return False
    if language == "en":
        return prev_tok.lower() in _EN_PRECEDING_BOUND_MODIFIERS
    if language == "ar":
        return prev_tok in _AR_PRECEDING_BOUND_MODIFIERS
    return prev_tok in CKB_PRECEDING_DEMONSTRATIVE_PREPS


def _snap_cold_open_start_safe(
    words: Sequence[Word],
    s_idx: int,
    e_idx: int,
    *,
    dropped: AbstractSet[int] = frozenset(),
    language: str = "ckb",
) -> int:
    """Trim pause orphan and skip standalone discourse leaders without masking NP cuts."""
    cur = _trim_cold_open_leading_orphan(words, s_idx, e_idx, dropped=dropped)
    kept = [k for k in range(cur, e_idx + 1) if 0 <= k < len(words) and k not in dropped]
    if len(kept) < 4:
        return kept[0] if kept else cur
    if _cold_open_preceded_by_bound_modifier(words, kept[0], language=language):
        return kept[0]
    profile = get_language_profile(language)
    if profile.code == "ckb":
        skippable = _COLD_OPEN_SKIPPABLE_LEADERS_CKB
    elif profile.code == "ar":
        skippable = frozenset(
            t for t in (profile.filler_tokens | _COLD_OPEN_SKIPPABLE_LEADERS_AR) if " " not in t
        )
    else:
        skippable = frozenset(
            t.lower()
            for t in (profile.filler_tokens | _COLD_OPEN_SKIPPABLE_LEADERS_EN)
            if " " not in t
        )
    pos = 0
    for _ in range(2):
        if len(kept) - pos <= 3:
            break
        wi = kept[pos]
        if not _is_cold_open_weak_start(words, wi, kept[-1], language=profile.code):
            break
        tok = words[wi].w.strip(_HOOK_EDGE)
        tok_key = tok.lower() if not profile.is_rtl else tok
        if tok_key not in skippable:
            break
        pos += 1
    return kept[pos]


def _cold_open_subject_closure_ok(
    words: Sequence[Word],
    s_idx: int,
    e_idx: int,
    hook_stems: frozenset[str],
    body_stems: frozenset[str] = frozenset(),
    *,
    dropped: AbstractSet[int] = frozenset(),
    beat0_stems: frozenset[str] | None = None,
    language: str = "ckb",
) -> tuple[bool, int]:
    """Verify referent & subject self-containment via StoryContextGraph cues + subject alignment.

    With ``beat0_stems`` (D-415) the teaser must also be on-topic: >= 1 hook-title stem or
    Beat-0 stem, else it is an unrelated aside and is rejected.
    """
    if s_idx < 0 or e_idx < s_idx or e_idx >= len(words):
        return False, -10
    kept_indices = [k for k in range(s_idx, e_idx + 1) if k not in dropped]
    if not kept_indices:
        return False, -10
    first_k = kept_indices[0]
    last_k = kept_indices[-1]
    if _is_cold_open_weak_start(words, first_k, last_k, language=language):
        return False, -10
    if _cold_open_preceded_by_bound_modifier(words, first_k, language=language):
        return False, -10
    if language != "ckb":
        profile = get_language_profile(language)
        slice_toks_other = [t for k in kept_indices if (t := words[k].w.strip(_HOOK_EDGE))]
        if not slice_toks_other:
            return False, -10
        tail_key = slice_toks_other[-1].lower() if not profile.is_rtl else slice_toks_other[-1]
        if tail_key in profile.dangling_conjunctions:
            return False, -10
        from hawedit.story_context_graph import detect_discourse_cues

        cues = detect_discourse_cues(" ".join(slice_toks_other), dialect=language)
        if cues.leading_referent is not None or cues.starts_with_contrastive:
            return False, -10
        return True, 0
    if _cold_open_has_broken_subject(words, first_k):
        return False, -10
    slice_toks = [t for k in kept_indices if (t := words[k].w.strip(_HOOK_EDGE))]
    slice_text = " ".join(slice_toks)
    if not slice_text or slice_toks[-1] in _COLD_OPEN_DANGLING_QUOTATIVES:
        return False, -10
    # Lazy import breaks cycle: story_context_graph -> v8.ckb_lexicon -> v8.__init__ -> story_editor
    from hawedit.story_context_graph import detect_discourse_cues

    cues = detect_discourse_cues(slice_text, dialect="ckb")
    if cues.leading_referent is not None or cues.starts_with_contrastive:
        return False, -10

    # Reject subject-less 3sg light-verb compounds ('پەیوەندی ئەکا بە کڵاودەوە' = '[it] connects').
    if (
        len(slice_toks) >= 2
        and slice_toks[1] in _CKB_BARE_3SG_LIGHT_VERBS
        and not _is_definite_or_explicit_subject(slice_toks[0], hook_stems)
    ):
        return False, -10

    # Reject unresolved anaphoric clitics ('پێوەی', 'لێی', 'پێی') lacking a prior explicit subject.
    slice_stems = {_sorani_subject_stem(t) for t in slice_toks} - (
        {""} | _GENERIC_LIGHT_VERB_SUBJECT_STEMS
    )
    hook_hits = len(slice_stems & hook_stems)
    body_hits = len(slice_stems & body_stems)
    clitic_positions = [i for i, t in enumerate(slice_toks) if t in _COLD_OPEN_ANAPHORIC_CLITICS]
    if clitic_positions:
        first_clitic = clitic_positions[0]
        has_prior_subject = any(
            _is_definite_or_explicit_subject(slice_toks[j], hook_stems) for j in range(first_clitic)
        )
        if not has_prior_subject and (len(slice_toks) < 6 or hook_hits == 0):
            return False, -10

    bonus = min(12, hook_hits * 4) + min(3, body_hits)
    if beat0_stems is not None:
        beat0_hits = len(slice_stems & beat0_stems)
        if hook_hits == 0 and beat0_hits == 0:
            return False, -10
        if beat0_hits:
            bonus += 3
    if _is_definite_or_explicit_subject(slice_toks[0], hook_stems):
        bonus += 3
    if clitic_positions:
        bonus -= 2
    return True, bonus


_COLD_OPEN_WEAK_STARTS: Final[frozenset[str]] = (
    _WEAK_OPENING_TAILS | CKB_WEAK_START_WORDS | frozenset({"لەبەر", "و", "وە"})
)
_COLD_OPEN_CLIMAX_MARKERS: Final[frozenset[str]] = CKB_CLIMAX_MARKERS
_PREPOSITION_OBJECT_INTROS: Final[frozenset[str]] = CKB_PREPOSITION_INTROS
_COPULA_COMPLEMENT_PREPS: Final[frozenset[str]] = frozenset({"بۆ", "لەسەر", "لەگەڵ"})
_COPULA_PREDICATES_CKB: Final[frozenset[str]] = frozenset(
    {
        "کارەساتە",
        "خراپە",
        "باشە",
        "گرنگە",
        "گرینگە",
        "پێویستە",
        "زەروورە",
        "زەڕوورە",
        "دروستە",
        "هەڵەیە",
        "ڕاستە",
        "زۆرە",
        "ئاسانە",
        "قورسە",
        "مەترسیدارە",
        "سوودمەندە",
        "گونجاوە",
        "تەواوە",
        "سەیرە",
        "جیاوازە",
        "موهمە",
        "بێزارکەرە",
    }
)
_UNANSWERED_QUESTION_ENDINGS: Final[frozenset[str]] = frozenset(
    {"چییە", "چین", "کێیە", "چۆنە", "بۆچی", "کامەیە", "کەیە"}
)
_SUBJUNCTIVE_COND_VERBS: Final[frozenset[str]] = frozenset(
    {
        "بێ",
        "بێت",
        "بێتن",
        "هەبێ",
        "هەبێت",
        "هەبێتن",
        "بکەی",
        "بکەیت",
        "بکەین",
        "نەبێ",
        "نەبێت",
        "نەبێتن",
        "نەکا",
        "نەکات",
        "نەکەی",
        "نەکەیت",
        "نەکەین",
        "نەتوانێ",
        "نەتوانێت",
        "نەبوایە",
        "نەهەبێ",
    }
)
_DIRECTIONAL_VERB_POSTPOSITIONS_CKB: Final[frozenset[str]] = frozenset(
    {"سەرەوە", "خوارەوە", "دەرەوە", "ژوورەوە", "پێشەوە", "دواوە"}
)
_EN_DANGLING_TAIL_WORDS: Final[frozenset[str]] = frozenset(
    {"the", "a", "an", "my", "your", "his", "her", "its", "our", "their"}
)


def _closes_with_copula_complement(
    words: Sequence[Word],
    idx: int,
    start_idx: int,
    *,
    dropped: AbstractSet[int] = frozenset(),
) -> bool:
    """True for explicit copula predicate + complement ('کارەساتە بۆ کۆمەڵگاکەمان')."""
    kept = [k for k in range(start_idx, idx + 1) if 0 <= k < len(words) and k not in dropped]
    if len(kept) < 3 or kept[-1] != idx:
        return False
    prep = words[kept[-2]].w.strip(_HOOK_EDGE)
    pred = words[kept[-3]].w.strip(_HOOK_EDGE)
    return prep in _COPULA_COMPLEMENT_PREPS and pred in _COPULA_PREDICATES_CKB


def _ends_on_unclosed_conditional(
    words: Sequence[Word],
    start_idx: int,
    end_idx: int,
    *,
    dropped: AbstractSet[int] = frozenset(),
) -> int | None:
    """Return index of 'ئەگەر' when the tail is an unclosed conditional clause, else None."""
    kept = [k for k in range(start_idx, end_idx + 1) if 0 <= k < len(words) and k not in dropped]
    if not kept:
        return None
    pos = len(kept) - 1
    while pos > 0 and words[kept[pos]].w.strip(_HOOK_EDGE) in _DANGLING_ENDING_TAILS:
        pos -= 1
    tail_tok = words[kept[pos]].w.strip(_HOOK_EDGE)
    if tail_tok in _SUBJUNCTIVE_COND_VERBS:
        for j in range(pos - 1, max(-1, pos - 19), -1):
            if words[kept[j]].w.strip(_HOOK_EDGE) == "ئەگەر":
                has_inner_closer = any(
                    _is_kurdish_clause_closer(words[kept[m]].w)
                    or _is_sorani_finite_verb(words[kept[m]].w)
                    or words[kept[m]].w.strip(_HOOK_EDGE) in _SUBJUNCTIVE_COND_VERBS
                    for m in range(j + 1, pos)
                )
                if not has_inner_closer:
                    return kept[j]
                break
        return None
    # Short single-clause 'ئەگەر ... <pred>' (<= 6 tokens) with no second clause closer inside.
    for j in range(pos - 1, max(-1, pos - 7), -1):
        if words[kept[j]].w.strip(_HOOK_EDGE) == "ئەگەر":
            has_inner_closer = any(
                _is_kurdish_clause_closer(words[kept[m]].w)
                or _is_sorani_finite_verb(words[kept[m]].w)
                or words[kept[m]].w.strip(_HOOK_EDGE) in _SUBJUNCTIVE_COND_VERBS
                for m in range(j + 1, pos)
            )
            if not has_inner_closer:
                return kept[j]
            break
    return None


def _cold_open_has_broken_subject(words: Sequence[Word], cs: int) -> bool:
    """Reject cold opens starting on a bare Sorani verb whose subject sits immediately before."""
    if cs <= 0 or cs >= len(words):
        return False
    tok = words[cs].w.strip(_HOOK_EDGE)
    if not tok or tok == "ئەگەر" or not tok.startswith(CKB_BARE_VERB_PREFIXES):
        return False
    prev_idx = cs - 1
    if words[prev_idx].w.strip(_HOOK_EDGE) in CKB_SUBJECT_SKIP_FILLERS:
        prev_idx -= 1
        if prev_idx < 0:
            return False
    if any(words[k].start_ms - words[k - 1].end_ms >= 900 for k in range(prev_idx + 1, cs + 1)):
        return False
    return not (
        _is_kurdish_clause_closer(words[prev_idx].w)
        or _closes_with_copula_complement(words, prev_idx, max(0, prev_idx - 2))
    )


def _is_cold_open_weak_start(
    words: Sequence[Word], idx: int, end_idx: int, *, language: str = "ckb"
) -> bool:
    """Return True if ``words[idx]`` is a weak cold-open starter, preserving 'ئەی ئای' ('AI')."""
    tok = words[idx].w.strip(_HOOK_EDGE)
    if not tok:
        return False
    if language != "ckb":
        profile = get_language_profile(language)
        key = tok.lower() if not profile.is_rtl else tok
        return key in profile.weak_start_tokens
    if tok == "ئەی" and idx + 1 <= end_idx:
        nxt = words[idx + 1].w.strip(_HOOK_EDGE)
        if nxt.startswith("ئای"):
            return False
    if tok in _COLD_OPEN_WEAK_STARTS:
        return not (
            tok == "ئەگەر"
            and end_idx - idx >= 3
            and _ends_on_unclosed_conditional(words, idx, end_idx) is None
        )
    # Also block unresolved opening discourse referents ('ئەوەی', 'لەو', 'لەم', 'ئەمانە', 'ئەوانە').
    from hawedit.story_context_graph import detect_discourse_cues

    probe_txt = " ".join(words[k].w for k in range(idx, min(end_idx + 1, idx + 8)))
    return detect_discourse_cues(probe_txt, dialect="ckb").leading_referent is not None


def _is_clean_clause_end(
    words: Sequence[Word], idx: int, span_start: int, *, language: str = "ckb"
) -> bool:
    """Return True when ``words[idx]`` cleanly closes a clause in the target language."""
    if language != "ckb":
        profile = get_language_profile(language)
        raw = words[idx].w
        tok = raw.strip(_HOOK_EDGE)
        if not tok:
            return False
        key = tok.lower() if not profile.is_rtl else tok
        if key in profile.dangling_conjunctions:
            return False
        if raw.rstrip("""'"»”’)]""").endswith(tuple(_HOOK_TERMINAL)):
            return True
        return not (not profile.is_rtl and key in _EN_DANGLING_TAIL_WORDS)
    tok = words[idx].w.strip(_HOOK_EDGE)
    if not tok or tok in _DANGLING_ENDING_TAILS:
        return False
    if idx > span_start:
        prev_tok = words[idx - 1].w.strip(_HOOK_EDGE)
        # Unfinished 1-word quote immediately after a quotative verb ('ئەڵێ نەبەخوا').
        if prev_tok in _SORANI_QUOTATIVE_VERBS:
            return False
        # Trailing new-sentence starter bigram ('خۆم جاری وایە', 'بۆ نموونە', 'هەندێ جار').
        if (prev_tok, tok) in _INCOMPLETE_TAIL_BIGRAMS:
            return False
        # Demonstrative + possessive noun ('ئەم ناوەڕۆکەم') or unclosed duration ('کە زۆر دەمێکە').
        if prev_tok in {"ئەم", "ئەو"} and tok.endswith(("ەم", "ەت", "ەمان", "ەتان")):
            return False
        if tok == "دەمێکە" and prev_tok == "زۆر":
            return False
        # Directional-verb closers ('چۆتە سەرەوە', 'هاتۆتە خوارەوە', 'چووە پێشەوە', 'بچێتە دەرەوە').
        if tok in _DIRECTIONAL_VERB_POSTPOSITIONS_CKB and (
            _is_sorani_finite_verb(words[idx - 1].w)
            or _is_kurdish_clause_closer(words[idx - 1].w)
            or (
                len(prev_tok) >= 4 and prev_tok.endswith(("ۆتە", "اتە", "ێتە", "یتە", "وتە", "ووە"))
            )
        ):
            return True
    if _closes_with_copula_complement(words, idx, span_start):
        return True
    return _is_kurdish_clause_closer(words[idx].w)


def _trim_trailing_dangling_clause(
    words: Sequence[Word],
    recipe: MultiCutStoryRecipe,
    *,
    min_duration_ms: int = 0,
    min_kept_ms: int = 0,
    language: str = "ckb",
) -> MultiCutStoryRecipe:
    """Trim 1..6 unclosed trailing words back to the last clean clause closer if above floor."""
    if not words or not recipe.keep_spans:
        return recipe
    lang_profile = _resolve_story_language_profile(language, words)
    is_ckb = lang_profile.code == "ckb"
    dropped: set[int] = set()
    for dr in recipe.drop_ranges:
        dropped.update(range(dr.start_word_idx, dr.end_word_idx + 1))
    last = recipe.keep_spans[-1]
    n_words = len(words)
    surviving = [
        i
        for i in range(last.start_word_idx, min(last.end_word_idx + 1, n_words))
        if i not in dropped
    ]
    if len(surviving) < 2:
        return recipe
    unclosed_cond = (
        _ends_on_unclosed_conditional(words, last.start_word_idx, surviving[-1], dropped=dropped)
        if is_ckb
        else None
    )
    if unclosed_cond is None and _is_clean_clause_end(
        words, surviving[-1], last.start_word_idx, language=lang_profile.code
    ):
        return recipe

    floor_ms = (
        min_kept_ms
        if min_kept_ms > 0
        else (
            min_duration_ms + 1_500
            if min_duration_ms >= 28_000
            else max(18_000, int(min_duration_ms * 0.78))
        )
    )
    if unclosed_cond is not None and unclosed_cond in surviving:
        cond_pos = surviving.index(unclosed_cond)
        max_back = min(max(6, len(surviving) - cond_pos + 1), 12, len(surviving) - 1)
    else:
        max_back = min(6, len(surviving) - 1)
    for back in range(1, max_back + 1):
        cand_idx = surviving[-1 - back]
        cand_tok = words[cand_idx].w.strip(_HOOK_EDGE)
        if is_ckb and cand_tok in _TRAILING_CATAPHORIC_VERBS:
            continue
        if not _is_clean_clause_end(
            words, cand_idx, last.start_word_idx, language=lang_profile.code
        ):
            continue
        if (
            is_ckb
            and _ends_on_unclosed_conditional(words, last.start_word_idx, cand_idx, dropped=dropped)
            is not None
        ):
            continue
        trimmed_spans = (
            *recipe.keep_spans[:-1],
            WordSpan(last.start_word_idx, cand_idx, last.role),
        )
        trimmed_drops = tuple(
            dr
            for dr in recipe.drop_ranges
            if any(
                sp.start_word_idx <= dr.start_word_idx and dr.end_word_idx <= sp.end_word_idx
                for sp in trimmed_spans
            )
        )
        if _estimate_kept_duration_ms(words, trimmed_spans, trimmed_drops) < floor_ms:
            break
        trimmed_cues = tuple(
            vc
            for vc in recipe.visual_cues
            if any(
                sp.start_word_idx <= vc.anchor_word_idx <= sp.end_word_idx for sp in trimmed_spans
            )
        )
        trimmed_co = recipe.cold_open_span
        if trimmed_co is not None and not any(
            sp.start_word_idx <= trimmed_co.start_word_idx
            and trimmed_co.end_word_idx <= sp.end_word_idx
            for sp in trimmed_spans
        ):
            trimmed_co = None
        return replace(
            recipe,
            keep_spans=trimmed_spans,
            drop_ranges=trimmed_drops,
            visual_cues=trimmed_cues,
            cold_open_span=trimmed_co,
        )
    return recipe


def synthesize_cold_open_span(
    words: Sequence[Word],
    recipe: MultiCutStoryRecipe,
    *,
    language: str = "ckb",
) -> WordSpan | None:
    """Pick a punchy 1.6-3.8 s closed climax teaser when --cold-open is enabled."""
    if recipe.cold_open_span is not None or not recipe.keep_spans or not words:
        return None
    lang_profile = _resolve_story_language_profile(language, words)
    is_ckb = lang_profile.code == "ckb"
    dropped: set[int] = set()
    for dr in recipe.drop_ranges:
        dropped.update(range(dr.start_word_idx, dr.end_word_idx + 1))
    filler_single_lexicon: frozenset[str] = (
        _AUTO_PRUNE_FILLER_SINGLES
        if is_ckb
        else frozenset(
            t.lower() if not lang_profile.is_rtl else t
            for t in lang_profile.filler_tokens
            if " " not in t
        )
    )
    if is_ckb:
        dropped.update(_detect_spoken_filler_indices(words, recipe.keep_spans))
    else:
        for sp in recipe.keep_spans:
            for wi in range(sp.start_word_idx, min(sp.end_word_idx + 1, len(words))):
                w_clean = words[wi].w.strip().strip(_STRIP_PUNCT_FILLER)
                w_key = w_clean.lower() if not lang_profile.is_rtl else w_clean
                if w_key in filler_single_lexicon:
                    dropped.add(wi)
    # Sample later beats so the hook teases what is coming without repeating beat 0.
    candidates: list[WordSpan] = (
        list(reversed(recipe.keep_spans[1:]))
        if len(recipe.keep_spans) > 1
        else list(recipe.keep_spans)
    )
    first_body_start = recipe.keep_spans[0].start_word_idx
    hook_stems, body_stems = _extract_story_subject_stems(
        recipe.hook_title_ckb, words, recipe.keep_spans
    )
    non_ckb_hook_words: frozenset[str] = (
        frozenset()
        if is_ckb
        else frozenset(
            (t.lower() if not lang_profile.is_rtl else t)
            for raw_t in recipe.hook_title_ckb.split()
            if len(t := raw_t.strip(_HOOK_EDGE)) >= 4
            and (t.lower() if not lang_profile.is_rtl else t) not in lang_profile.weak_start_tokens
        )
    )
    n_words = len(words)
    # D-415: cutting from the teaser into a Beat 0 that opens on a subjectless dangling verb
    # ('[it] connects...') is disorienting, so no cold open at all beats a broken bridge.
    beat0_first = next(
        (
            i
            for i in range(first_body_start, min(recipe.keep_spans[0].end_word_idx + 1, len(words)))
            if i not in dropped
        ),
        None,
    )
    if beat0_first is None or (is_ckb and _cold_open_has_broken_subject(words, beat0_first)):
        return None
    b0_stems = _beat0_stems(words, recipe.keep_spans, dropped) if is_ckb else frozenset()
    scored: list[tuple[int, int, int]] = []  # (score, s_idx, e_idx)
    for sp in candidates:
        surviving = [
            idx
            for idx in range(sp.start_word_idx, min(sp.end_word_idx + 1, n_words))
            if idx not in dropped
        ]
        if len(surviving) < 4:
            continue
        # For single-beat recipes, sample only the second half to avoid repeating the opening.
        if len(recipe.keep_spans) == 1:
            surviving = surviving[len(surviving) // 2 :]
        for start_pos in range(len(surviving) - 3):
            s_idx = surviving[start_pos]
            if s_idx == first_body_start:
                continue
            s_tok = words[s_idx].w.strip().strip(_STRIP_PUNCT_FILLER)
            if not s_tok or _is_cold_open_weak_start(
                words, s_idx, min(sp.end_word_idx, n_words - 1), language=lang_profile.code
            ):
                continue
            if is_ckb:
                if s_tok in _NON_CLOSING_MODALS:
                    continue
                if s_tok in {"نابێ", "نابێت", "دەتوانین", "ئەتوانین"}:
                    continue
                # Never open a cold-open teaser on a hanging relative-clause ('1/یەک شت کە...').
                if (
                    s_tok in {"1", "یەک"}
                    and start_pos + 2 < len(surviving)
                    and words[surviving[start_pos + 1]].w.strip(_HOOK_EDGE) in {"شت", "شتێک", "شتی"}
                    and words[surviving[start_pos + 2]].w.strip(_HOOK_EDGE) == "کە"
                ):
                    continue
                # Never split a prepositional/determiner NP ('لەم تۆڕە...') or 'ئەی ئای'.
                if s_idx > 0 and words[s_idx - 1].w.strip(_HOOK_EDGE) in (
                    _PREPOSITION_OBJECT_INTROS
                    | frozenset({"ئەم", "ئەو", "لەم", "لەو", "بەم", "بەو"})
                ):
                    continue
                if (
                    s_tok == "ئای"
                    and s_idx > 0
                    and words[s_idx - 1].w.strip(_HOOK_EDGE)
                    in {
                        "ئەی",
                        "ئێی",
                    }
                ):
                    continue
                if s_tok.endswith("ەوە") and not _is_kurdish_clause_closer(words[s_idx].w):
                    continue
                # Start only at a natural clause boundary (span start, pause, dropped filler,
                # closer, or a subject noun following a CTC-smeared pause word >= 750 ms).
                smeared_pause_before = (
                    s_idx > 0
                    and (words[s_idx - 1].end_ms - words[s_idx - 1].start_ms) >= 750
                    and _is_definite_or_explicit_subject(s_tok, hook_stems)
                )
                prev_tok_clean = (
                    words[s_idx - 1].w.strip().strip(_STRIP_PUNCT_FILLER) if s_idx > 0 else ""
                )
                standalone_prev_fillers = _AUTO_PRUNE_FILLER_SINGLES | frozenset(
                    {"باشە", "ئینجا", "ئێستا", "جا", "کەواتە"}
                )
                prev_is_standalone_filler = (
                    s_idx > 0
                    and (
                        prev_tok_clean in standalone_prev_fillers
                        or (s_tok == "ئەگەر" and prev_tok_clean in {"چونکە", "بۆیە", "بەڵام"})
                    )
                    and not (
                        s_idx > 1
                        and words[s_idx - 2].w.strip(_HOOK_EDGE) in _PREPOSITION_OBJECT_INTROS
                    )
                )
                at_clause_start = (
                    s_idx == sp.start_word_idx
                    or s_idx == 0
                    or (s_idx - 1) in dropped
                    or prev_is_standalone_filler
                    or (words[s_idx].start_ms - words[s_idx - 1].end_ms) >= 220
                    or _is_kurdish_clause_closer(words[s_idx - 1].w)
                    or smeared_pause_before
                )
                if not at_clause_start or _cold_open_has_broken_subject(words, s_idx):
                    continue
            else:
                if _cold_open_preceded_by_bound_modifier(words, s_idx, language=lang_profile.code):
                    continue
                prev_raw = words[s_idx - 1].w if s_idx > 0 else ""
                prev_stripped = prev_raw.rstrip("""'"»”’)]""")
                prev_tok_clean = prev_raw.strip().strip(_STRIP_PUNCT_FILLER)
                prev_key = prev_tok_clean.lower() if not lang_profile.is_rtl else prev_tok_clean
                if lang_profile.code == "en":
                    s_raw = words[s_idx].w.lstrip("\"'“‘([")
                    s_low_clean = s_tok.lower()
                    has_en_boundary = (
                        s_idx == sp.start_word_idx
                        or (s_idx - 1) in dropped
                        or (words[s_idx].start_ms - words[s_idx - 1].end_ms) >= 220
                    )
                    en_cap_start = (
                        bool(s_raw)
                        and s_raw[0].isupper()
                        and not prev_stripped.endswith((",", ";"))
                        and s_low_clean != "i"
                        and not s_low_clean.startswith("i'")
                        and has_en_boundary
                    )
                    at_clause_start = (
                        s_idx == 0 or prev_stripped.endswith((".", "!", "?")) or en_cap_start
                    )
                else:
                    at_clause_start = (
                        s_idx == sp.start_word_idx
                        or s_idx == 0
                        or (s_idx - 1) in dropped
                        or prev_key in filler_single_lexicon
                        or (words[s_idx].start_ms - words[s_idx - 1].end_ms) >= 220
                        or prev_stripped.endswith(tuple(_HOOK_TERMINAL))
                    )
                if not at_clause_start:
                    continue
            # Never open a cold-open teaser on an isolated 1-word stub before a >= 420 ms gap.
            if (
                s_idx + 1 < n_words
                and (s_idx + 1) not in dropped
                and (words[s_idx + 1].start_ms - words[s_idx].end_ms) >= 420
            ):
                continue
            for end_pos in range(start_pos + 3, min(len(surviving), start_pos + 13)):
                raw_e_idx = surviving[end_pos]
                # Allow at most one small internal filler/stutter drop (<= 3 words) inside a
                # cold open; reject wider gaps so the teaser stays a single tight sentence.
                dropped_inside = [k for k in range(s_idx, raw_e_idx + 1) if k in dropped]
                if len(dropped_inside) > 3:
                    break
                e_idx = _trim_cold_open_trailing_orphan(words, s_idx, raw_e_idx, dropped=dropped)
                kept_in_co = [k for k in range(s_idx, e_idx + 1) if k not in dropped]
                if len(kept_in_co) < 4:
                    continue
                e_idx = kept_in_co[-1]
                co_drops = tuple(
                    DropRange(k, k, "filler", "co") for k in range(s_idx, e_idx + 1) if k in dropped
                )
                dur_ms = _estimate_kept_duration_ms(
                    words,
                    (WordSpan(s_idx, e_idx, "cold_open"),),
                    co_drops,
                )
                if dur_ms < 1_600:
                    continue
                if dur_ms > 3_800:
                    break
                e_tok = words[e_idx].w.strip().strip(_STRIP_PUNCT_FILLER)
                if not e_tok:
                    continue
                if is_ckb:
                    if e_tok in _DANGLING_ENDING_TAILS:
                        continue
                    if (
                        _ends_on_unclosed_conditional(words, s_idx, e_idx, dropped=dropped)
                        is not None
                    ):
                        continue
                    if not _closes_cold_open_clause(words, e_idx, s_idx, dropped=dropped):
                        continue
                    slice_toks = [words[k].w.strip().strip(_STRIP_PUNCT_FILLER) for k in kept_in_co]
                    if any(bad in slice_toks for bad in ("بەڵێ",)) or any(
                        _is_laughter_token(t) for t in slice_toks
                    ):
                        continue
                    if (
                        any(t in _COLD_OPEN_META_TOKENS for t in slice_toks)
                        or (
                            len(slice_toks) >= 2
                            and slice_toks[0] == "پێش"
                            and slice_toks[1] == "ئەوەی"
                        )
                        or (
                            len(slice_toks) >= 2
                            and slice_toks[0] == "من"
                            and slice_toks[1] == "مەبەستم"
                        )
                    ):
                        continue
                    closure_ok, subject_bonus = _cold_open_subject_closure_ok(
                        words,
                        s_idx,
                        e_idx,
                        hook_stems,
                        body_stems,
                        dropped=dropped,
                        beat0_stems=b0_stems,
                        language="ckb",
                    )
                    if not closure_ok:
                        continue
                    hit_score = subject_bonus + sum(
                        2 for t in slice_toks if t in _COLD_OPEN_CLIMAX_MARKERS or t.isdecimal()
                    )
                else:
                    if lang_profile.code == "en":
                        en_end_stripped = words[e_idx].w.rstrip("""'"»”’)]""")
                        if not en_end_stripped.endswith((".", "!", "?")):
                            continue
                    if not _is_clean_clause_end(words, e_idx, s_idx, language=lang_profile.code):
                        continue
                    closure_ok, subject_bonus = _cold_open_subject_closure_ok(
                        words,
                        s_idx,
                        e_idx,
                        hook_stems,
                        body_stems,
                        dropped=dropped,
                        language=lang_profile.code,
                    )
                    if not closure_ok:
                        continue
                    slice_toks = [words[k].w.strip().strip(_STRIP_PUNCT_FILLER) for k in kept_in_co]
                    slice_keys = {
                        (t.lower() if not lang_profile.is_rtl else t) for t in slice_toks if t
                    }
                    ends_punct = (
                        words[e_idx].w.rstrip("""'"»”’)]""").endswith(tuple(_HOOK_TERMINAL))
                    )
                    ends_pause = (
                        e_idx == sp.end_word_idx
                        or (e_idx + 1) in dropped
                        or (
                            e_idx + 1 < n_words
                            and (words[e_idx + 1].start_ms - words[e_idx].end_ms) >= 220
                        )
                    )
                    hook_overlap = len(slice_keys & non_ckb_hook_words)
                    hit_score = (
                        subject_bonus
                        + (4 if ends_punct else (2 if ends_pause else 0))
                        + min(9, hook_overlap * 3)
                        + sum(
                            2
                            for t in slice_toks
                            if any(ch.isdecimal() or ch in ("%", "$") for ch in t)
                        )
                    )
                if 2_000 <= dur_ms <= 3_300:
                    hit_score += 1
                if not dropped_inside:
                    hit_score += 1
                scored.append((hit_score, s_idx, e_idx))
    if not scored:
        return None
    # Composite relevance (hook +4/hit, Beat-0 bridge +3, explicit subject +3) decides; the
    # earliest start breaks ties deterministically.
    scored.sort(key=lambda item: (-item[0], item[1]))
    _, best_s, best_e = scored[0]
    return WordSpan(start_word_idx=best_s, end_word_idx=best_e, role="cold_open")


_OPENING_PREPOSITION_CONNECTORS: Final[frozenset[str]] = frozenset(
    {
        "لەسەر",
        "سەر",
        "لە",
        "بە",
        "بۆ",
        "ژیری",
        "زمانی",
        "ئیش",
        "ئەم",
        "ئەو",
        "هەموو",
        "کۆمەڵێ",
        "کۆمەڵێک",
        "یەکێک",
        "زۆرە",
    }
)


def _is_kurdish_clause_closer(raw_word: str) -> bool:
    """Return True when ``raw_word`` cleanly closes a Sorani Kurdish sentence/clause."""
    if raw_word.rstrip("""'"»""").endswith(tuple(_HOOK_TERMINAL)):
        return True
    tok = raw_word.strip(_HOOK_EDGE)
    if not tok or tok in _NON_CLOSING_MODALS:
        return False
    is_possessive_noun = tok.endswith(("ەکەم", "ەکەی")) and not tok.endswith(
        ("دەکەم", "ئەکەم", "نەکەم", "بکەم", "دەکەی", "ئەکەی", "نەکەی", "بکەی")
    )
    # Spoken Sorani ASR frequently fuses noun + light verb ('حسابەکەن', 'قسەئەکەم', 'دروستئەکات').
    is_fused_light_verb = len(tok) >= 5 and tok.endswith(
        (
            "ئەکەم",
            "ئەکەی",
            "ئەکا",
            "ئەکات",
            "ئەکەن",
            "ئەکەین",
            "دەکەم",
            "دەکەی",
            "دەکا",
            "دەکات",
            "دەکەن",
            "دەکەین",
            "ەکەن",
            "ەکەین",
        )
    )
    return (
        tok in _HOOK_PREDICATES
        or tok in _COPULA_PREDICATES_CKB
        or is_fused_light_verb
        or (
            len(tok) >= 5
            and tok not in _DANGLING_ENDING_TAILS
            and tok.endswith(("ییە", "ێکە", "ەکەیە"))
        )
        or (
            not is_possessive_noun
            and tok.startswith(_HOOK_VERB_PREFIXES)
            and tok.endswith(_HOOK_VERB_ENDINGS)
        )
    )


# D-415: connectors/prepositions/determiners in _DANGLING_ENDING_TAILS that must never sit
# directly before a mid-sentence splice (excluding standalone pronouns & discourse particles).
_SPLICE_DANGLING_CONNECTORS: Final[frozenset[str]] = _DANGLING_ENDING_TAILS - frozenset(
    {
        "من",
        "تۆ",
        "ئەوان",
        "ئێ",
        "ئا",
        "جا",
        "ئیتر",
        "بەس",
        "ئەوەش",
        "ئەمەش",
        "ئەوانەش",
        "دواتریش",
        "پاشانیش",
    }
)
_PREVERBAL_CLITICS: Final[frozenset[str]] = frozenset(
    {"لێ", "پێ", "تێ", "لێی", "پێی", "تێی", "لێمان", "پێمان", "تێمان", "لێیان", "پێیان", "تێیان"}
)
_SORANI_PREVERBS: Final[tuple[str, ...]] = (
    "پێشکەش",
    "هەڵ",
    "دەر",
    "ڕێک",
    "کەم",
    "تێ",
    "لێ",
    "پێ",
    "لا",
    "ڕا",
)
_SORANI_PREVERB_BARE_VERBS: Final[frozenset[str]] = frozenset(
    {
        "با",
        "بات",
        "بەن",
        "بەم",
        "بەین",
        "بەی",
        "کا",
        "کات",
        "کەن",
        "دا",
        "دات",
        "دەن",
        "خا",
        "خات",
        "خەن",
        "برد",
        "کرد",
        "گرت",
        "خست",
        "هێنا",
        "چوو",
        "هات",
        "پەڕاند",
        "شکاند",
        "گەیشت",
        "سەند",
    }
)
_SORANI_EXACT_FINITE_VERBS: Final[frozenset[str]] = frozenset(
    {
        "بکا",
        "بکات",
        "بکەن",
        "بکەم",
        "بکەین",
        "بکەی",
        "بدا",
        "بدات",
        "بدەن",
        "ببا",
        "ببات",
        "ببەن",
        "بڵێ",
        "بڵێت",
        "بڵێن",
        "بچێت",
        "بچێ",
        "بگرێت",
        "بگرێ",
        "بزانێت",
        "بزانێ",
        "لابا",
        "لابات",
        "لابەن",
        "لابرد",
        "دەربخات",
        "دەربێنێت",
    }
)
_SORANI_PAST_FINITE_STEMS: Final[frozenset[str]] = frozenset(
    {
        "کرد",
        "کردووە",
        "کردبوو",
        "کردەوە",
        "برد",
        "بردووە",
        "بردبوو",
        "بردەوە",
        "گرت",
        "گرتووە",
        "گرتەوە",
        "وت",
        "وتووە",
        "گوت",
        "داوە",
        "دایەوە",
        "بوو",
        "بووە",
        "هێشت",
        "هێشتووە",
        "خست",
        "خستووە",
        "خستەوە",
        "گۆڕی",
        "گۆڕیوە",
        "شکاند",
        "شکاندووە",
        "گەیشت",
        "گەیشتووە",
    }
)
_SORANI_FINITE_ENDINGS: Final[tuple[str, ...]] = (
    "ێتەوە",
    "اتەوە",
    "ێنەوە",
    "نەوە",
    "مەوە",
    "یتەوە",
    "ینەوە",
    "ێت",
    "ات",
    "ێن",
    "ەن",
    "ەین",
    "یت",
    "ێتە",
    "اتە",
)


_SORANI_COLLOQUIAL_TAM_ENDINGS: Final[tuple[str, ...]] = (
    "توانی",
    "توانێ",
    "زانی",
    "زانێ",
    "بینی",
    "بینێ",
    "هێنی",
    "هێنێ",
    "ڵێی",
    "ڵێ",
    "کەی",
    "کەیت",
    "دەی",
    "دەیت",
    "بەی",
    "بەیت",
    "خۆی",
    "خۆیت",
    "ڕۆی",
    "ڕۆیت",
    "چی",
    "چیت",
    "کڕی",
    "کڕیت",
)


def _is_sorani_finite_verb(raw_word: str) -> bool:
    """D-415: detect Sorani finite verbs (unpunctuated TAM, preverbs, subjunctives, past stems)."""
    if _is_kurdish_clause_closer(raw_word):
        return True
    tok = raw_word.strip(_HOOK_EDGE)
    if len(tok) < 2 or tok in _DANGLING_ENDING_TAILS:
        return False
    if tok.endswith(("ەکەم", "ەکەی", "ەکان", "ەکانی", "انی")) and not tok.endswith(
        (
            "دەکەم",
            "ئەکەم",
            "نەکەم",
            "بکەم",
            "دەکەی",
            "ئەکەی",
            "نەکەی",
            "بکەی",
            "توانی",
            "زانی",
        )
    ):
        return False
    if tok in _SORANI_EXACT_FINITE_VERBS:
        return True
    stem = tok
    for pv in _SORANI_PREVERBS:
        if tok.startswith(pv) and len(tok) - len(pv) >= 2:
            stem = tok[len(pv) :]
            if stem in _SORANI_PREVERB_BARE_VERBS:
                return True
            break
    for cand in (tok, stem):
        if (
            len(cand) >= 4
            and cand.startswith(("دە", "ئە", "نا", "نە"))
            and cand not in {"ئەوان", "ئەمان", "دەوران", "ئەڵمان"}
            and (
                cand.endswith(_SORANI_FINITE_ENDINGS)
                or cand.endswith(_SORANI_COLLOQUIAL_TAM_ENDINGS)
                or (cand.endswith("ن") and not cand.endswith("ان"))
            )
        ):
            return True
        if (
            len(cand) >= 4
            and cand.startswith("ب")
            and not cand.startswith("بە")
            and (
                cand.endswith(_SORANI_FINITE_ENDINGS)
                or cand.endswith(_SORANI_COLLOQUIAL_TAM_ENDINGS)
                or (cand.endswith("ن") and not cand.endswith(("ان", "بن", "ژن")))
            )
        ):
            return True
        if len(cand) >= 5 and cand.endswith(("اند", "اندووە", "اندبوو", "ێنرا")):
            return True
        if cand.removeprefix("نە") in _SORANI_PAST_FINITE_STEMS:
            return True
    return False


_MULTIWORD_PREP_TAILS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("بە", "ناوی"),
        ("لە", "ڕێگەی"),
        ("لە", "ڕێگای"),
        ("لە", "لایەن"),
        ("بە", "هۆی"),
        ("لە", "بارەی"),
        ("سەر", "بنەمای"),
        ("بە", "تەواوی"),
        ("کە", "زۆر"),
    }
)
_DIRECTIONAL_COMPLEMENT_VERBS: Final[frozenset[str]] = frozenset(
    {"ئەچێتەوە", "دەچێتەوە", "ئەچێتە", "دەچێتە", "بچێتە", "دێتەوە", "ئەگەڕێتەوە", "دەگەڕێتەوە"}
)
_LIGHT_VERB_SECOND_TOKENS: Final[frozenset[str]] = frozenset(
    {"دەکا", "ئەکا", "دەکات", "ئەکات", "دەکەن", "ئەکەن", "دەبێت", "ئەبێت", "دەبێ", "ئەبێ", "بوو"}
)


def _splice_breaks_clause(
    words: Sequence[Word],
    ds: int,
    de: int,
    kept: AbstractSet[int],
    content: AbstractSet[int],
    *,
    dropped: AbstractSet[int] = frozenset(),
) -> bool:
    """True when cutting ``words[ds..de]`` mid-sentence removes a single non-filler word, strands
    a connector / preverbal clitic / ezafe-cliticized noun / multi-word preposition / directional
    verb before the seam, or (1-3 word drops) deletes a Sorani finite verb."""
    left = ds - 1
    while left in dropped:
        left -= 1
    right = de + 1
    while right in dropped:
        right += 1
    if left not in kept or right not in kept:
        return False  # beat edge: not a mid-sentence splice
    if ds == de and content:
        return True  # a 1-word non-filler mid-sentence cut is never a valid clause/tangent drop
    left_tok = words[left].w.strip(_HOOK_EDGE)
    if (
        left_tok in _SPLICE_DANGLING_CONNECTORS
        or left_tok in _PREVERBAL_CLITICS
        or left_tok in _DIRECTIONAL_COMPLEMENT_VERBS
        or left_tok == "زۆر"
        or (len(left_tok) >= 5 and left_tok.endswith(("ەکانی", "انی")))
    ):
        return True
    prev_left = left - 1
    while prev_left in dropped:
        prev_left -= 1
    if prev_left in kept:
        prev_tok = words[prev_left].w.strip(_HOOK_EDGE)
        if (prev_tok, left_tok) in _MULTIWORD_PREP_TAILS:
            return True
    return (
        de - ds <= 2
        and any(_is_sorani_finite_verb(words[i].w) for i in content)
        and not _is_sorani_finite_verb(words[left].w)
    )


def _apply_splice_density_budget(
    words: Sequence[Word],
    keep_spans: Sequence[WordSpan],
    drops: Sequence[DropRange],
    fillers: AbstractSet[int],
) -> list[DropRange]:
    """D-415: keep <= max(3, kept_s / 7) interior splice events, >= 5 kept words or 2.2 s apart.

    Contiguous drops (or drops separated only by hesitation fillers) count as one event; events
    are kept by largest removed time (pauses included) so the best cuts survive the cap.
    """
    n = len(words)
    span_of: dict[int, int] = {}
    for si, sp in enumerate(keep_spans):
        for i in range(max(0, sp.start_word_idx), min(n, sp.end_word_idx + 1)):
            span_of.setdefault(i, si)
    edge: list[DropRange] = []
    interior: list[DropRange] = []
    for d in drops:
        owner = span_of.get(d.start_word_idx)
        if (
            owner is None
            or d.end_word_idx >= n
            or d.start_word_idx <= keep_spans[owner].start_word_idx
            or d.end_word_idx >= keep_spans[owner].end_word_idx
        ):
            edge.append(d)
        else:
            interior.append(d)
    if not interior:
        return list(drops)
    interior.sort(key=lambda d: (d.start_word_idx, d.end_word_idx))
    events: list[list[DropRange]] = []
    for d in interior:
        if events:
            prev_end = max(x.end_word_idx for x in events[-1])
            between = range(prev_end + 1, d.start_word_idx)
            if span_of[d.start_word_idx] == span_of[events[-1][0].start_word_idx] and all(
                i in fillers for i in between
            ):
                events[-1].append(d)
                continue
        events.append([d])

    def _bounds(ev: Sequence[DropRange]) -> tuple[int, int]:
        return min(x.start_word_idx for x in ev), max(x.end_word_idx for x in ev)

    def _gain_ms(ev: Sequence[DropRange]) -> int:
        s, e = _bounds(ev)
        lo = words[s - 1].end_ms if s > 0 else words[s].start_ms
        hi = words[e + 1].start_ms if e + 1 < n else words[e].end_ms
        return hi - lo

    cap = max(3, int(round(_estimate_kept_duration_ms(words, keep_spans, drops) / 7_000.0)))
    accepted: list[list[DropRange]] = []
    for ev in sorted(events, key=lambda ev: (-_gain_ms(ev), _bounds(ev))):
        if len(accepted) >= cap:
            break
        s, e = _bounds(ev)
        too_close = False
        for other in accepted:
            os_, oe = _bounds(other)
            if span_of[os_] != span_of[s]:
                continue
            a_e, b_s = (oe, s) if oe < s else (e, os_)
            kept_between = [i for i in range(a_e + 1, b_s) if i not in fillers]
            between_ms = (
                words[kept_between[-1]].end_ms - words[kept_between[0]].start_ms
                if kept_between
                else 0
            )
            if len(kept_between) < 5 and between_ms < 2_200:
                too_close = True
                break
        if not too_close:
            accepted.append(ev)
    kept_drops = edge + [d for ev in accepted for d in ev]
    return sorted(kept_drops, key=lambda d: (d.start_word_idx, d.end_word_idx))


def _deterministic_clause_restore(
    words: Sequence[Word],
    recipe: MultiCutStoryRecipe,
) -> set[int]:
    """D-415 Sorani clause-integrity gate: indices of drops that must be restored because they
    (a) leave a dangling connector before the seam, (b) remove a beat's only clause-closing
    verb, or (c) break StoryContextGraph closure (premise / qualifier / referent dropped)."""
    n = len(words)
    kept: set[int] = set()
    for sp in recipe.keep_spans:
        kept.update(range(max(0, sp.start_word_idx), min(n, sp.end_word_idx + 1)))
    dropped: set[int] = set()
    for dr in recipe.drop_ranges:
        dropped.update(range(dr.start_word_idx, dr.end_word_idx + 1))
    fillers = _detect_spoken_filler_indices(words, recipe.keep_spans) | {
        i
        for i in kept
        if words[i].w.strip().strip(_STRIP_PUNCT_FILLER) in _AUTO_PRUNE_FILLER_SINGLES
    }
    content_of: dict[int, set[int]] = {}
    restore: set[int] = set()
    for di, dr in enumerate(recipe.drop_ranges):
        idxs = range(max(0, dr.start_word_idx), min(n, dr.end_word_idx + 1))
        content: set[int] = set()
        for i in idxs:
            if i in fillers:
                continue
            tok = words[i].w.strip().strip(_STRIP_PUNCT_FILLER)
            nxt = words[i + 1].w.strip().strip(_STRIP_PUNCT_FILLER) if i + 1 < n else ""
            prv = words[i - 1].w.strip().strip(_STRIP_PUNCT_FILLER) if i > 0 else ""
            is_slip = (
                len(tok) >= 2
                and tok not in _NON_STUMBLE_FUNC_WORDS
                and (
                    (nxt and (tok == nxt or (len(nxt) > len(tok) and nxt[:2] == tok[:2])))
                    or (prv and tok == prv)
                )
            )
            if not is_slip:
                content.add(i)
        if not content:
            continue  # pure hesitation / slip removal never breaks a clause
        content_of[di] = content
        left_k = dr.start_word_idx - 1
        while left_k in dropped:
            left_k -= 1
        right_k = dr.end_word_idx + 1
        while right_k in dropped:
            right_k += 1
        if left_k in kept and right_k in kept:
            left_tok = words[left_k].w.strip(_HOOK_EDGE)
            right_word = words[right_k].w
            # A single false-start 'لە' spoken directly before a finite verb + 'لە'
            # ('کە [لە] ئەتوانی لە کۆمپیوتەرەکەی') must stay dropped.
            is_false_start_prep = (
                len(content) == 1
                and words[next(iter(content))].w.strip(_HOOK_EDGE) == "لە"
                and _is_sorani_finite_verb(right_word)
                and any(
                    words[k].w.strip(_HOOK_EDGE) == "لە"
                    for k in range(right_k + 1, min(n, right_k + 4))
                    if k in kept and k not in dropped
                )
            )
            if is_false_start_prep:
                continue
            # Never let any drop leave 'کە لە' or 'لە' immediately before a finite verb
            # (e.g. 'کە لە [ماڵەوە] ئەتوانی' -> restore dropped intervening NP).
            leaves_prep_before_verb = _is_sorani_finite_verb(right_word) and (
                left_tok == "لە"
                or (
                    left_tok == "کە"
                    and len(content) >= 2
                    and words[min(content)].w.strip(_HOOK_EDGE) == "لە"
                )
            )
            if leaves_prep_before_verb:
                restore.add(di)
                continue
        # A stumble restart ('لە ئەو... لە ماڵەوە') is re-spoken right after the cut.
        first_tok = words[min(content)].w.strip(_HOOK_EDGE)
        after = [i for i in range(right_k, min(n, right_k + 3)) if i in kept and i not in dropped]
        if dr.kind == "stumble" and any(words[i].w.strip(_HOOK_EDGE) == first_tok for i in after):
            continue
        # (a) 1-word mid-clause drop, dangling connector/clitic/ezafe, or 1-3 word verb deletion.
        if _splice_breaks_clause(
            words, dr.start_word_idx, dr.end_word_idx, kept, content, dropped=dropped
        ):
            restore.add(di)
    # (b) never remove the only finite/clause-closing verb(s) of a beat.
    for sp in recipe.keep_spans:
        closers = [
            i
            for i in range(max(0, sp.start_word_idx), min(n, sp.end_word_idx + 1))
            if _is_sorani_finite_verb(words[i].w)
        ]
        if closers and all(i in dropped for i in closers):
            restore.update(
                di for di, content in content_of.items() if any(i in content for i in closers)
            )
    # (c) StoryContextGraph closure over kept vs dropped segments of every beat.
    # Lazy import breaks cycle: story_context_graph -> v8.ckb_lexicon -> v8.__init__ -> story_editor
    from hawedit.story_context_graph import (
        StoryContextGraph,
        StorySentenceNode,
        verify_context_closure,
    )

    nodes: list[StorySentenceNode] = []
    drop_node: dict[str, int] = {}
    kept_nodes: list[str] = []
    seen_ids: set[str] = set()
    for si, sp in enumerate(recipe.keep_spans):
        span_idxs = range(max(0, sp.start_word_idx), min(n, sp.end_word_idx + 1))
        groups: list[tuple[int | None, list[int]]] = []
        for i in span_idxs:
            owner = next(
                (
                    di
                    for di, dr in enumerate(recipe.drop_ranges)
                    if dr.start_word_idx <= i <= dr.end_word_idx
                ),
                None,
            )
            if groups and groups[-1][0] == owner:
                groups[-1][1].append(i)
            else:
                groups.append((owner, [i]))
        for gi, (owner, g) in enumerate(groups):
            text = " ".join(t for i in g if (t := words[i].w.strip()))
            nid = f"b{si}g{gi}"
            if not text or nid in seen_ids:
                continue
            seen_ids.add(nid)
            start = max(0, words[g[0]].start_ms)
            nodes.append(
                StorySentenceNode(
                    node_id=nid,
                    episode_id="story",
                    token_ids=tuple(f"w{i}" for i in g),
                    start_ms=start,
                    end_ms=max(start + 1, words[g[-1]].end_ms),
                    speaker_id="speaker",
                    text=text,
                )
            )
            if owner is None:
                kept_nodes.append(nid)
            elif owner in content_of:
                drop_node[nid] = owner
    if nodes and kept_nodes and drop_node:
        report = verify_context_closure(kept_nodes, StoryContextGraph(nodes, dialect="ckb"))
        for v in report.violations:
            if v.required_node_id in drop_node:
                restore.add(drop_node[v.required_node_id])
    return restore


def _snap_keep_spans_to_clause_bounds(
    words: Sequence[Word],
    keep_spans: Sequence[WordSpan],
    *,
    has_cold_open: bool = False,
    language: str = "ckb",
) -> tuple[WordSpan, ...]:
    """Recover a chopped opening subject and complete an unfinished closing verb clause."""
    if not keep_spans or not words:
        return tuple(keep_spans)
    n_words = len(words)
    for idx, sp in enumerate(keep_spans):
        if sp.start_word_idx < 0 or sp.end_word_idx >= n_words:
            raise StoryEditorError(
                f"keep_spans[{idx}] ({sp.start_word_idx}..{sp.end_word_idx}) "
                f"out of bounds for {n_words} words"
            )
    if language != "ckb":
        if language != "en":
            return tuple(keep_spans)
        en_spans = list(keep_spans)
        en_term = (".", "!", "?", "…")
        for sp_i, sp in enumerate(en_spans):
            min_s = (en_spans[sp_i - 1].end_word_idx + 1) if sp_i > 0 else 0
            s = sp.start_word_idx
            start_raw = words[s].w.lstrip(" \"'“”‘’([")
            if (
                s > min_s
                and start_raw
                and start_raw[0].isascii()
                and start_raw[0].islower()
                and not words[s - 1].w.rstrip(" \"'“”‘’)]").endswith(en_term)
                and (words[s].start_ms - words[s - 1].end_ms) <= 900
            ):
                recovered_s: int | None = None
                for back in range(1, min(12, s - min_s) + 1):
                    cand = s - back
                    if (words[cand + 1].start_ms - words[cand].end_ms) > 900:
                        break
                    if cand == min_s:
                        cand_raw = words[cand].w.lstrip(" \"'“”‘’([")
                        if cand_raw and cand_raw[0].isupper():
                            recovered_s = cand
                        break
                    prev_clean = words[cand - 1].w.rstrip(" \"'“”‘’)]")
                    if prev_clean.endswith(en_term):
                        recovered_s = cand
                        break
                    cand_raw = words[cand].w.lstrip(" \"'“”‘’([")
                    if (
                        cand_raw
                        and cand_raw[0].isupper()
                        and (words[cand].start_ms - words[cand - 1].end_ms) >= 500
                    ):
                        recovered_s = cand
                        break
                if recovered_s is not None and recovered_s < s:
                    en_spans[sp_i] = WordSpan(
                        start_word_idx=recovered_s,
                        end_word_idx=sp.end_word_idx,
                        role=sp.role,
                    )
        last_sp = en_spans[-1]
        e = last_sp.end_word_idx
        if e < n_words - 1 and not words[e].w.rstrip(" \"'“”‘’)]").endswith(en_term):
            for fwd in range(1, min(8, n_words - 1 - e) + 1):
                cand_e = e + fwd
                if (words[cand_e].start_ms - words[cand_e - 1].end_ms) > 900:
                    break
                if words[cand_e].w.rstrip(" \"'“”‘’)]").endswith(en_term):
                    en_spans[-1] = WordSpan(
                        start_word_idx=last_sp.start_word_idx,
                        end_word_idx=cand_e,
                        role=last_sp.role,
                    )
                    break
        return tuple(en_spans)
    spans = list(keep_spans)

    # 1. Opening subject recovery: walk backward past dangling prepositions/modifiers,
    #    SOV/compound light verbs ('لیمیت دەکا'), or stripped demonstratives ('ئەو گەشتانەی').
    first = spans[0]
    s = first.start_word_idx
    if s > 0 and (words[s].start_ms - words[s - 1].end_ms) <= 750:
        prev_tok = words[s - 1].w.strip().strip(_STRIP_PUNCT_FILLER)
        start_tok = words[s].w.strip().strip(_STRIP_PUNCT_FILLER)
        nxt_tok = (
            words[s + 1].w.strip().strip(_STRIP_PUNCT_FILLER)
            if s + 1 <= first.end_word_idx and s + 1 < n_words
            else ""
        )
        nxt2_tok = (
            words[s + 2].w.strip().strip(_STRIP_PUNCT_FILLER)
            if s + 2 <= first.end_word_idx and s + 2 < n_words
            else ""
        )
        intensifier_adjs = frozenset({"زۆر", "کەم", "باش", "خراپ"})
        fresh_turn_openers = frozenset({"ئێستا", "باشە", "کەواتە", "جا"})
        copula_probe = nxt2_tok if nxt_tok in intensifier_adjs else nxt_tok
        starts_bare_intensifier_copula = start_tok in intensifier_adjs and (
            copula_probe in _COPULA_PREDICATES_CKB
            or (
                len(copula_probe) >= 4
                and copula_probe.endswith("ە")
                and copula_probe not in _WEAK_OPENING_TAILS
                and copula_probe not in _AUTO_PRUNE_FILLER_SINGLES
            )
        )
        starts_mid_verb = (
            len(start_tok) >= 5
            and start_tok.startswith(("ئە", "دە"))
            and start_tok not in {"ئەوەیە", "ئەمەیە", "ئەوانە", "ئەمانە"}
        )
        starts_compound_verb = (
            bool(nxt_tok)
            and nxt_tok in _LIGHT_VERB_SECOND_TOKENS
            and start_tok
            not in {"من", "تۆ", "ئەو", "ئێمە", "ئەوان", "ئەم", "ئەمە", "ئەوە", "خەڵک", "کەس"}
        )
        starts_mid_prep = start_tok in {"لە", "بە", "بۆ", "لەسەر", "بەسەر", "دابەش"}
        stripped_demonstrative = prev_tok in {"ئەو", "ئەم", "هەموو"} and start_tok.endswith(
            ("انەی", "انە", "ەکە", "ەکان", "ەی")
        )
        if stripped_demonstrative:
            spans[0] = WordSpan(
                start_word_idx=s - 1, end_word_idx=first.end_word_idx, role=first.role
            )
            first = spans[0]
            s = s - 1
        elif (
            prev_tok in _OPENING_PREPOSITION_CONNECTORS
            or prev_tok in {"ئەوەیە", "ئەمەیە"}
            or starts_bare_intensifier_copula
            or starts_mid_verb
            or starts_compound_verb
            or starts_mid_prep
        ):
            new_s = s
            for back in range(1, min(7, s + 1)):
                cand = s - back
                c_tok = words[cand].w.strip().strip(_STRIP_PUNCT_FILLER)
                if c_tok in _AUTO_PRUNE_FILLER_SINGLES:
                    break
                if c_tok in fresh_turn_openers:
                    if c_tok not in _WEAK_OPENING_TAILS:
                        new_s = cand
                    break
                if (
                    c_tok in intensifier_adjs
                    and cand > 0
                    and words[cand - 1].w.strip().strip(_STRIP_PUNCT_FILLER) == "زۆر"
                ):
                    break
                is_eweya_bridge = c_tok in {"ئەوەیە", "ئەمەیە"} or (
                    c_tok == "کە"
                    and cand > 1
                    and words[cand - 1].w.strip().strip(_STRIP_PUNCT_FILLER) in {"ئەوەیە", "ئەمەیە"}
                )
                if is_eweya_bridge:
                    if cand == 0 or (words[cand].start_ms - words[cand - 1].end_ms) >= 340:
                        break
                    prev_bridge_tok = words[cand - 1].w.strip().strip(_STRIP_PUNCT_FILLER)
                    if (
                        prev_bridge_tok not in _OPENING_PREPOSITION_CONNECTORS
                        and prev_bridge_tok not in {"ئەوەیە", "ئەمەیە"}
                        and _is_kurdish_clause_closer(words[cand - 1].w)
                    ):
                        break
                    continue
                if c_tok in _WEAK_OPENING_TAILS:
                    break
                if c_tok in {"حاڵ", "ئەوە", "ئەمە"}:
                    break
                new_s = cand
                if cand > 0 and (words[cand].start_ms - words[cand - 1].end_ms) >= 340:
                    break
                if (
                    cand > 0
                    and words[cand - 1].w.strip().strip(_STRIP_PUNCT_FILLER)
                    not in _OPENING_PREPOSITION_CONNECTORS
                    and words[cand - 1].w.strip().strip(_STRIP_PUNCT_FILLER)
                    not in {"ئەوەیە", "ئەمەیە"}
                    and _is_kurdish_clause_closer(words[cand - 1].w)
                ):
                    break
            if new_s < s:
                spans[0] = WordSpan(
                    start_word_idx=new_s, end_word_idx=first.end_word_idx, role=first.role
                )
                first = spans[0]
                s = new_s

    # 1a. Trim headless relative/conditional opening stub when the introducer ('ئەوەی'/'ئەگەر')
    #     was dropped right before `s` and a clear pause (>= 650 ms) opens the real subject clause,
    #     or recover/advance past a dependent predicate opener ('دەری دەخات کە...').
    if s > 0 and (first.end_word_idx - s) >= 16:
        cur_open = words[s].w.strip().strip(_STRIP_PUNCT_FILLER)
        nxt_open = words[s + 1].w.strip().strip(_STRIP_PUNCT_FILLER) if s + 1 < n_words else ""
        is_dep_opener = (cur_open == "دەری" and nxt_open == "دەخات") or cur_open in {
            "دەردەخات",
            "نیشاندەدات",
        }
        if is_dep_opener:
            # Advance past the dependent relative clause ('دەری دەخات کە... دڵخۆشییە') to the
            # next independent topic clause after a >= 500ms pause when available.
            for probe in range(s + 3, min(first.end_word_idx - 12, s + 16)):
                if (words[probe + 1].start_ms - words[probe].end_ms) >= 500:
                    cand_s = probe + 1
                    while (
                        cand_s < first.end_word_idx - 10
                        and words[cand_s].w.strip(_HOOK_EDGE) in _WEAK_OPENING_TAILS
                    ):
                        cand_s += 1
                    spans[0] = WordSpan(
                        start_word_idx=cand_s,
                        end_word_idx=first.end_word_idx,
                        role=first.role,
                    )
                    first = spans[0]
                    s = cand_s
                    break
        prev_intro = words[s - 1].w.strip().strip(_STRIP_PUNCT_FILLER)
        if prev_intro in {"ئەوەی", "ئەمەی", "ئەگەر", "کە", "چونکە", "بۆیە"}:
            for probe in range(s, min(first.end_word_idx - 10, s + 6)):
                if (words[probe + 1].start_ms - words[probe].end_ms) >= 650:
                    nxt_tok = words[probe + 1].w.strip().strip(_STRIP_PUNCT_FILLER)
                    if nxt_tok and nxt_tok not in _WEAK_OPENING_TAILS:
                        spans[0] = WordSpan(
                            start_word_idx=probe + 1,
                            end_word_idx=first.end_word_idx,
                            role=first.role,
                        )
                        first = spans[0]
                        s = first.start_word_idx
                        break

    # 1a1. Unconditionally trim a 1-word leftover adjective tail ('کەم'/'زۆر'/'باش'/'خراپ')
    #      immediately before a fresh turn opener ('ئێستا'/'باشە'/'کەواتە'/'جا') (cures r08).
    if (
        (first.end_word_idx - s) >= 6
        and s + 1 < n_words
        and words[s].w.strip(_HOOK_EDGE) in {"کەم", "زۆر", "باش", "خراپ"}
        and words[s + 1].w.strip(_HOOK_EDGE) in {"ئێستا", "باشە", "کەواتە", "جا"}
    ):
        spans[0] = WordSpan(
            start_word_idx=s + 1,
            end_word_idx=first.end_word_idx,
            role=first.role,
        )
        first = spans[0]
        s = s + 1

    # 1a2. Trim leftover tail of a previous topic when a fresh host Q&A turn opens cleanly inside
    #      the first 1..22 words (e.g. '...غەڵەتیشی زۆر کەم | ئێستا... یەکەم دانە چییە? [pause]').
    total_story_ms = words[spans[-1].end_word_idx].end_ms - words[s].start_ms
    if total_story_ms >= 34_000 and (first.end_word_idx - s) >= 45:
        for q_start in range(s + 1, min(first.end_word_idx - 35, s + 24)):
            q_tok = words[q_start].w.strip(_HOOK_EDGE)
            if q_tok not in {"ئێستا", "باشە", "کەواتە", "جا"}:
                continue
            prev_tok = words[q_start - 1].w.strip(_HOOK_EDGE)
            is_short_prev_tail = q_start < s + 5 and prev_tok in {"کەم", "زۆر", "باش", "خراپ"}
            if q_start < s + 5 and not is_short_prev_tail:
                continue
            prev_resolved = (
                is_short_prev_tail
                or _is_kurdish_clause_closer(words[q_start - 1].w)
                or _closes_with_copula_complement(words, q_start - 1, s)
                or prev_tok in {"کەم", "زۆر", "باش", "خراپ"}
            )
            if not prev_resolved:
                continue
            # Confirm a genuine host question ending in _UNANSWERED_QUESTION_ENDINGS + answer pause.
            found_qa = False
            for q_end in range(q_start + 5, min(first.end_word_idx - 20, q_start + 28)):
                if (
                    words[q_end].w.strip(_HOOK_EDGE) in _UNANSWERED_QUESTION_ENDINGS
                    and (words[q_end + 1].start_ms - words[q_end].end_ms) >= 600
                ):
                    found_qa = True
                    break
            if (
                found_qa
                and (words[spans[-1].end_word_idx].end_ms - words[q_start].start_ms) >= 28_000
            ):
                spans[0] = WordSpan(
                    start_word_idx=q_start,
                    end_word_idx=first.end_word_idx,
                    role=first.role,
                )
                first = spans[0]
                s = q_start
                break

    # 1a3. Opening unresolved-referent guard (Bit 4): when no cold-open precedes spans[0] and
    #      spans[0] opens on an unresolved referent (e.g. 'بەس ئەوەی...' or 'لەو کاتە...'),
    #      advance cleanly past the dependent opener to the first self-contained clause.
    if not has_cold_open and (first.end_word_idx - s) >= 24:
        from hawedit.story_context_graph import detect_discourse_cues

        open_probe = " ".join(words[k].w for k in range(s, min(first.end_word_idx + 1, s + 12)))
        if detect_discourse_cues(open_probe, dialect="ckb").leading_referent is not None:
            cur_total_ms = words[spans[-1].end_word_idx].end_ms - words[s].start_ms
            explicit_subjects = frozenset({"من", "تۆ", "ئێمە", "خەڵک"})
            for cand_s in range(s + 1, min(first.end_word_idx - 16, s + 18)):
                c_tok = words[cand_s].w.strip(_HOOK_EDGE)
                if not c_tok or c_tok in _WEAK_OPENING_TAILS:
                    continue
                prev_gap = words[cand_s].start_ms - words[cand_s - 1].end_ms
                is_clause_boundary = (
                    prev_gap >= 280
                    or _is_kurdish_clause_closer(words[cand_s - 1].w)
                    or _closes_with_copula_complement(words, cand_s - 1, s)
                    or (cand_s - s >= 3 and c_tok in explicit_subjects)
                )
                if not is_clause_boundary:
                    continue
                rem_ms = words[spans[-1].end_word_idx].end_ms - words[cand_s].start_ms
                dropped_ms = words[cand_s].start_ms - words[s].start_ms
                if (cur_total_ms >= 34_000 and rem_ms < 31_000) or dropped_ms > 5_500:
                    break
                cand_probe = " ".join(
                    words[k].w for k in range(cand_s, min(first.end_word_idx + 1, cand_s + 12))
                )
                if detect_discourse_cues(cand_probe, dialect="ckb").leading_referent is None:
                    spans[0] = WordSpan(
                        start_word_idx=cand_s,
                        end_word_idx=first.end_word_idx,
                        role=first.role,
                    )
                    first = spans[0]
                    s = cand_s
                    break

    # 1b. Cure EVERY internal multi-cut beat seam: trim weak leading continuations after a jump
    #     cut, and ensure no beat terminates mid-clause on 'کە'/'و' or an orphan noun phrase.
    if len(spans) > 1:
        jump_openers = _WEAK_OPENING_TAILS | {"بەڵێ", "بەڵام", "یاخود"}
        cured_internal: list[WordSpan] = []
        for idx_sp, sp in enumerate(spans):
            bs = sp.start_word_idx
            be = sp.end_word_idx
            if idx_sp > 0 and cured_internal and bs > cured_internal[-1].end_word_idx + 1:
                while bs < be and words[bs].w.strip(_HOOK_EDGE) in jump_openers:
                    bs += 1
            if idx_sp == len(spans) - 1:
                cured_internal.append(WordSpan(bs, be, sp.role))
                continue
            while be > bs and words[be].w.strip(_HOOK_EDGE) in _DANGLING_ENDING_TAILS:
                be -= 1
            if not (
                _is_kurdish_clause_closer(words[be].w)
                or _closes_with_copula_complement(words, be, bs)
            ):
                # Walk back up to 10 words to the last resolved clause closer in this beat.
                for back in range(1, min(11, be - bs + 1)):
                    cand = be - back
                    if _is_kurdish_clause_closer(words[cand].w) or _closes_with_copula_complement(
                        words, cand, bs
                    ):
                        be = cand
                        break
            # Drop tiny broken bridge fragments (<4 surviving words with no clause closer).
            if (be - bs + 1) < 4 and not (
                _is_kurdish_clause_closer(words[be].w)
                or _closes_with_copula_complement(words, be, bs)
            ):
                continue
            if idx_sp == 0 or be >= bs:
                cured_internal.append(WordSpan(bs, be, sp.role))
        if cured_internal:
            spans = cured_internal

    # 2a. Strip trailing host-transition / podcast-meta / unanswered-question spillover in last 22w
    #     (e.g. '...بڕیاری لەسەر دەدا [pause] جا پێش پۆدکاستەکەش پرسیارم لێکردی...' or
    #      '...مەجالی غەڵەتیشی زۆر کەم [pause] ئێستا لە دنیایە با بڵێین... یەکەم دانە چییە').
    last = spans[-1]
    e = last.end_word_idx
    trimmed_trailing_turn = False
    # Trim any trailing cataphoric handoff turn in the final 10 words
    # (e.g. '...بینەرەکان [ئیتر ئەوی تریش دەگەڕێتەوە بە بینەر چۆن بڕیاری لەسەردان]').
    if e - last.start_word_idx >= 5:
        for cat_idx in range(e, max(last.start_word_idx + 3, e - 9) - 1, -1):
            if words[cat_idx].w.strip(_HOOK_EDGE) not in _TRAILING_CATAPHORIC_VERBS:
                continue
            for cut_cand in range(cat_idx - 1, max(last.start_word_idx + 2, cat_idx - 6) - 1, -1):
                nxt_tok = words[cut_cand + 1].w.strip(_HOOK_EDGE)
                if nxt_tok not in _TRAILING_TURN_OPENERS:
                    continue
                if words[cut_cand].w.strip(_HOOK_EDGE) in _DANGLING_ENDING_TAILS:
                    continue
                spans[-1] = WordSpan(
                    start_word_idx=last.start_word_idx, end_word_idx=cut_cand, role=last.role
                )
                last = spans[-1]
                e = cut_cand
                trimmed_trailing_turn = True
                break
            if trimmed_trailing_turn:
                break
    if not trimmed_trailing_turn and e - last.start_word_idx >= 12:
        scan_lo = max(last.start_word_idx + 8, e - 22)
        meta_cut: int | None = None
        for idx_m in range(max(last.start_word_idx + 8, e - 16), e + 1):
            if words[idx_m].w.strip(_HOOK_EDGE) in _DOM_META_MARKERS:
                cut_pt = idx_m - 1
                while cut_pt > last.start_word_idx + 8 and words[cut_pt].w.strip(_HOOK_EDGE) in (
                    _TRAILING_TURN_OPENERS | _AUTO_PRUNE_FILLER_SINGLES | _DANGLING_ENDING_TAILS
                ):
                    cut_pt -= 1
                meta_cut = cut_pt
                break
        if meta_cut is not None and meta_cut < e:
            spans[-1] = WordSpan(
                start_word_idx=last.start_word_idx, end_word_idx=meta_cut, role=last.role
            )
            last = spans[-1]
            e = meta_cut
            trimmed_trailing_turn = True
        elif words[e].w.strip(_HOOK_EDGE) in _UNANSWERED_QUESTION_ENDINGS:
            # Never leave a viewer hanging on an unanswered trailing question ('یەکەم دانە چییە'):
            # cut back to the last resolved declarative sentence before the trailing question turn.
            for cut_cand in range(e - 1, scan_lo - 1, -1):
                c_tok = words[cut_cand].w.strip(_HOOK_EDGE)
                if c_tok in _UNANSWERED_QUESTION_ENDINGS:
                    continue
                gap_after = words[cut_cand + 1].start_ms - words[cut_cand].end_ms
                nxt_tok = words[cut_cand + 1].w.strip(_HOOK_EDGE)
                is_turn_break = gap_after >= 320 or nxt_tok in _TRAILING_TURN_OPENERS
                if is_turn_break and (
                    _is_kurdish_clause_closer(words[cut_cand].w)
                    or _closes_with_copula_complement(words, cut_cand, last.start_word_idx)
                    or c_tok in _COPULA_PREDICATES_CKB
                    or c_tok in {"کەم", "زۆر", "باش", "خراپ"}
                ):
                    spans[-1] = WordSpan(
                        start_word_idx=last.start_word_idx, end_word_idx=cut_cand, role=last.role
                    )
                    last = spans[-1]
                    e = cut_cand
                    trimmed_trailing_turn = True
                    break
        else:
            tail_is_cataphoric = words[e].w.strip(_HOOK_EDGE) in _TRAILING_CATAPHORIC_VERBS
            tail_is_unclosed = not _is_clean_clause_end(words, e, last.start_word_idx)
            for cut_cand in range(e - 1, max(last.start_word_idx + 8, e - 16) - 1, -1):
                gap_after = words[cut_cand + 1].start_ms - words[cut_cand].end_ms
                nxt_tok = words[cut_cand + 1].w.strip(_HOOK_EDGE)
                min_gap = (
                    60
                    if (tail_is_cataphoric and nxt_tok in _TRAILING_TURN_OPENERS)
                    else (260 if tail_is_unclosed else 380)
                )
                if gap_after < min_gap:
                    continue
                if not (
                    _is_clean_clause_end(words, cut_cand, last.start_word_idx)
                    or (
                        tail_is_cataphoric
                        and nxt_tok in _TRAILING_TURN_OPENERS
                        and words[cut_cand].w.strip(_HOOK_EDGE) not in _DANGLING_ENDING_TAILS
                    )
                ):
                    continue
                if nxt_tok in _TRAILING_TURN_OPENERS or (tail_is_unclosed and gap_after >= 260):
                    spans[-1] = WordSpan(
                        start_word_idx=last.start_word_idx, end_word_idx=cut_cand, role=last.role
                    )
                    last = spans[-1]
                    e = cut_cand
                    trimmed_trailing_turn = True
                    break

    # 2b. Strip trailing dangling modifiers ('بۆ ئەو جۆرە', 'بتوانێت', 'بە') before 2b-ii.
    while e > last.start_word_idx + 3 and words[e].w.strip(_HOOK_EDGE) in _DANGLING_ENDING_TAILS:
        e -= 1
    if e < last.end_word_idx:
        spans[-1] = WordSpan(start_word_idx=last.start_word_idx, end_word_idx=e, role=last.role)
        last = spans[-1]

    # 2b-ii. Re-check trailing cataphoric verbs after dangling modifiers ('بە') were stripped.
    if (
        not trimmed_trailing_turn
        and words[e].w.strip(_HOOK_EDGE) in _TRAILING_CATAPHORIC_VERBS
        and e - last.start_word_idx >= 5
    ):
        for cut_cand in range(e - 1, max(last.start_word_idx + 2, e - 12) - 1, -1):
            nxt_tok = words[cut_cand + 1].w.strip(_HOOK_EDGE)
            if nxt_tok not in _TRAILING_TURN_OPENERS:
                continue
            if words[cut_cand].w.strip(_HOOK_EDGE) in _DANGLING_ENDING_TAILS:
                continue
            spans[-1] = WordSpan(
                start_word_idx=last.start_word_idx, end_word_idx=cut_cand, role=last.role
            )
            last = spans[-1]
            e = cut_cand
            trimmed_trailing_turn = True
            break

    # 2c. Closing verb completion: extend up to 10 words to finish, or trim back to last verb.
    unclosed_cond = _ends_on_unclosed_conditional(words, last.start_word_idx, e)
    if unclosed_cond is not None and (unclosed_cond - last.start_word_idx) >= 12:
        # Trim back past an unclosed 'ئەگەر ... هەبێتن' conditional (and any rhetorical setup).
        cut = unclosed_cond - 1
        for back in range(0, min(14, cut - last.start_word_idx - 7)):
            cand = cut - back
            if _is_kurdish_clause_closer(words[cand].w) or _closes_with_copula_complement(
                words, cand, last.start_word_idx
            ):
                spans[-1] = WordSpan(
                    start_word_idx=last.start_word_idx, end_word_idx=cand, role=last.role
                )
                last = spans[-1]
                e = cand
                break
    elif (
        n_words > 20
        and not trimmed_trailing_turn
        and not _is_clean_clause_end(words, e, last.start_word_idx)
    ):
        extended = False
        if e + 1 < n_words:
            for fwd in range(1, min(11, n_words - e)):
                cand = e + fwd
                c_tok = words[cand].w.strip(_HOOK_EDGE)
                gap_prev = words[cand].start_ms - words[cand - 1].end_ms
                if (
                    gap_prev > 1_000
                    or c_tok in _DOM_META_MARKERS
                    or c_tok in _UNANSWERED_QUESTION_ENDINGS
                    or c_tok == "ئیتر"
                    or c_tok == "ئەگەر"
                    or c_tok in _TRAILING_CATAPHORIC_VERBS
                    or (gap_prev >= 320 and c_tok in _TRAILING_TURN_OPENERS)
                ):
                    break
                if (
                    _is_clean_clause_end(words, cand, last.start_word_idx)
                    and _ends_on_unclosed_conditional(words, last.start_word_idx, cand) is None
                ):
                    spans[-1] = WordSpan(
                        start_word_idx=last.start_word_idx, end_word_idx=cand, role=last.role
                    )
                    extended = True
                    break
        if not extended and (e - last.start_word_idx) >= 12:
            for back in range(1, min(16, e - last.start_word_idx - 7)):
                cand = e - back
                c_tok = words[cand].w.strip(_HOOK_EDGE)
                if c_tok in _TRAILING_CATAPHORIC_VERBS:
                    continue
                if (
                    _is_clean_clause_end(words, cand, last.start_word_idx)
                    and _ends_on_unclosed_conditional(words, last.start_word_idx, cand) is None
                ):
                    spans[-1] = WordSpan(
                        start_word_idx=last.start_word_idx, end_word_idx=cand, role=last.role
                    )
                    break

    return tuple(spans)


def _detect_spoken_filler_indices(
    words: Sequence[Word],
    keep_spans: Sequence[WordSpan],
) -> set[int]:
    """Identify pure Kurdish verbal crutches & non-emphatic spoken stumbles/restarts."""
    found: set[int] = set()
    for sp in keep_spans:
        s_idx, e_idx = sp.start_word_idx, sp.end_word_idx
        if e_idx - s_idx < 4:
            continue
        i = s_idx
        while i <= e_idx:
            # Check multi-word filler phrases first (longest match).
            matched_phrase = False
            for phrase in _AUTO_PRUNE_FILLER_PHRASES:
                plen = len(phrase)
                if i + plen - 1 <= e_idx:
                    window = tuple(
                        words[i + k].w.strip().strip(_STRIP_PUNCT_FILLER) for k in range(plen)
                    )
                    if window == phrase:
                        found.update(range(i, i + plen))
                        i += plen
                        matched_phrase = True
                        break
            if matched_phrase:
                continue
            tok = words[i].w.strip().strip(_STRIP_PUNCT_FILLER)
            if tok in _AUTO_PRUNE_FILLER_SINGLES:
                found.add(i)
                i += 1
                continue
            # Standalone preposition hesitation before 'بۆ نموونە' + same preposition
            # (e.g. 'لە بۆ نموونە لە ساڵۆنێکدا' -> drop orphaned leading 'لە').
            if (
                i + 3 <= e_idx
                and tok in {"لە", "بە", "بۆ"}
                and words[i + 1].w.strip().strip(_STRIP_PUNCT_FILLER) == "بۆ"
                and words[i + 2].w.strip().strip(_STRIP_PUNCT_FILLER) == "نموونە"
                and words[i + 3].w.strip().strip(_STRIP_PUNCT_FILLER) == tok
            ):
                found.add(i)
                i += 1
                continue
            # 2-word spoken self-repair restart across 0..2 stumbled/filler words
            # (e.g. 'ئەگەر تۆ ئەگەر تۆ' or 'بە موعید ئێ شناوەکەن بە موعید').
            matched_restart = False
            for gap_toks in (0, 1, 2):
                r_pos = i + 2 + gap_toks
                if r_pos + 1 > e_idx:
                    continue
                t0 = tok
                t1 = words[i + 1].w.strip().strip(_STRIP_PUNCT_FILLER)
                t2 = words[r_pos].w.strip().strip(_STRIP_PUNCT_FILLER)
                t3 = words[r_pos + 1].w.strip().strip(_STRIP_PUNCT_FILLER)
                max_span_ms = 400 if gap_toks == 0 else 3_200
                if (
                    t0
                    and t1
                    and t0 == t2
                    and t1 == t3
                    and (words[r_pos].start_ms - words[i + 1].end_ms) <= max_span_ms
                ):
                    found.update(range(i, r_pos))
                    i = r_pos
                    matched_restart = True
                    break
            if matched_restart:
                continue
            if i + 1 <= e_idx and tok and (words[i + 1].start_ms - words[i].end_ms) <= 350:
                nxt = words[i + 1].w.strip().strip(_STRIP_PUNCT_FILLER)
                if nxt and tok not in _KURDISH_EMPHATIC_DOUBLES and tok == nxt:
                    # Drop first token of immediate non-emphatic repeat (e.g. 'ئەوە ئەوە').
                    found.add(i)
                elif (
                    nxt
                    and len(tok) >= 2
                    and tok not in _NON_STUMBLE_FUNC_WORDS
                    and nxt.startswith(tok)
                    and (len(nxt) >= len(tok) + 2 or (len(tok) >= 3 and len(nxt) == len(tok) + 1))
                ):
                    # Prefix false-start stumble (e.g. 'پێ پێشکەشی' or 'بەڕێ بەڕێی').
                    found.add(i)
                elif (
                    nxt
                    and len(tok) >= 5
                    and tok not in _NON_STUMBLE_FUNC_WORDS
                    and len(nxt) >= len(tok) + 2
                    and tok[:2] == nxt[:2]
                ):
                    # Aborted near-prefix self-correction (e.g. 'پێداوی پێویستییەکی').
                    matched_chars = 0
                    scan_pos = 0
                    for ch in tok:
                        hit_pos = nxt.find(ch, scan_pos)
                        if hit_pos != -1:
                            matched_chars += 1
                            scan_pos = hit_pos + 1
                    if matched_chars / len(tok) >= 0.65:
                        found.add(i)
                elif (
                    tok == "لە"
                    and i + 2 <= e_idx
                    and _is_sorani_finite_verb(words[i + 1].w)
                    and words[i + 2].w.strip().strip(_STRIP_PUNCT_FILLER) == "لە"
                ):
                    # False-start preposition before finite verb ('کە لە ئەتوانی لە کۆمپیوتەرەکەی').
                    found.add(i)
                elif (
                    nxt
                    and len(nxt) >= 2
                    and nxt not in _NON_STUMBLE_FUNC_WORDS
                    and tok.endswith(nxt)
                    and len(tok) >= len(nxt) + 2
                ):
                    # Suffix repeat stumble (e.g. 'لەسەر سەر' -> keep 'لەسەر').
                    found.add(i + 1)
                    i += 2
                    continue
            i += 1

        # Spoken false-start self-correction (e.g. 'زۆر شتی بینیوە -> زۆر کەم شتی بینیوە'):
        # drop the aborted clause when the next clause reuses >= 2 tokens and ends on the same verb.
        surv = [idx for idx in range(s_idx, e_idx + 1) if idx not in found]
        p = 0
        while p + 6 <= len(surv):
            matched_restart = False
            for alen in (4, 5, 3, 6):
                if p + alen + 3 > len(surv):
                    continue
                a_idxs = surv[p : p + alen]
                a_toks = [words[k].w.strip().strip(_STRIP_PUNCT_FILLER) for k in a_idxs]
                a_end = a_toks[-1]
                if not a_end or len(a_end) < 3:
                    continue
                for blen in range(max(3, alen - 1), min(len(surv) - (p + alen), alen + 3) + 1):
                    b_idxs = surv[p + alen : p + alen + blen]
                    if words[b_idxs[0]].start_ms - words[a_idxs[-1]].end_ms > 1_200:
                        break
                    b_toks = [words[k].w.strip().strip(_STRIP_PUNCT_FILLER) for k in b_idxs]
                    b_end = b_toks[-1]
                    same_or_neg = b_end == a_end or b_end == f"نە{a_end}" or a_end == f"نە{b_end}"
                    if not same_or_neg or a_toks[0] != b_toks[0]:
                        continue
                    shared = set(a_toks) & set(b_toks)
                    if len(shared) >= 2 and (b_toks != a_toks or alen >= 3):
                        found.update(a_idxs)
                        p += alen
                        matched_restart = True
                        break
                if matched_restart:
                    break
            if not matched_restart:
                p += 1
    return found


def _extend_end_to_pcm_release(
    samples: Sequence[int],
    sr: int,
    word_end_ms: int,
    *,
    max_end_ms: int,
    release_pad_ms: int = 65,
    offset_ms: int = 0,
) -> int:
    """Follow active PCM voice past a tight CTC spike so final syllables are never clipped."""
    if not samples or sr <= 0 or max_end_ms <= word_end_ms:
        return word_end_ms
    step_ms = 20
    step_n = max(1, (sr * step_ms) // 1000)
    total_n = len(samples)

    def _rms(ms: int) -> float:
        i0 = max(0, min(total_n - 1, int((ms - offset_ms) * sr // 1000)))
        i1 = min(total_n, i0 + step_n)
        if i1 <= i0:
            return 0.0
        return math.sqrt(sum(s * s for s in samples[i0:i1]) / (i1 - i0))

    # Calibrate speech release floor from the word's own ending energy.
    peak_rms = 0.0
    t_ref = max(0, word_end_ms - 180)
    while t_ref <= word_end_ms + 40:
        peak_rms = max(peak_rms, _rms(t_ref))
        t_ref += step_ms
    abs_floor = 32768.0 * (10.0 ** (-44.0 / 20.0))
    speech_floor = max(abs_floor, peak_rms * 0.14)

    voiced_end = word_end_ms
    quiet_run = 0
    t = word_end_ms
    while t < max_end_ms:
        if _rms(t) >= speech_floor:
            voiced_end = min(max_end_ms, t + step_ms)
            quiet_run = 0
        else:
            quiet_run += step_ms
            if quiet_run >= 40:
                break
        t += step_ms
    return min(max_end_ms, voiced_end + release_pad_ms)


def _split_span_on_pcm_silences(
    span_in: int,
    span_out: int,
    samples: Sequence[int],
    sr: int,
    *,
    max_silence_ms: int = 650,
    keep_edge_ms: int = 85,
    floor_db: float = -34.0,
    protected_intervals_ms: Sequence[tuple[int, int]] = (),
    offset_ms: int = 0,
    cut_picker_mode: CutPickerMode = "stock",
    min_fragment_ms: int = 500,
    max_extra_splits: int | None = None,
) -> list[tuple[int, int]]:
    """Split a source span across any measured 16 kHz silent trough >= ``max_silence_ms``."""
    if cut_picker_mode not in ("stock", "guarded", "unrestricted"):
        raise AudioCraftError(f"Unsupported cut_picker_mode: {cut_picker_mode!r}")
    if cut_picker_mode != "stock" and (not samples or sr <= 0):
        raise AudioCraftError(
            f"cut_picker_mode={cut_picker_mode!r} requires non-empty PCM samples and sr > 0 "
            f"for interior silence splits (got len={len(samples)}, sr={sr}; zero silent fallback)"
        )
    if span_out - span_in <= max_silence_ms or not samples or sr <= 0:
        return [(span_in, span_out)]
    frame_ms = 20
    step_n = max(1, (sr * frame_ms) // 1000)
    frame_rms: list[tuple[int, float]] = []
    t = span_in
    while t < span_out:
        i0 = max(0, min(len(samples) - 1, int((t - offset_ms) * sr // 1000)))
        i1 = min(len(samples), i0 + step_n)
        rms = math.sqrt(sum(s * s for s in samples[i0:i1]) / max(1, i1 - i0))
        frame_rms.append((t, rms))
        t += frame_ms
    # Scale silence threshold to unnormalized mic gain so soft sentence-final words aren't clipped.
    nonzero_rms = sorted(r for _, r in frame_rms if r > 0.0)
    if nonzero_rms:
        p85_rms = nonzero_rms[min(len(nonzero_rms) - 1, int(len(nonzero_rms) * 0.85))]
        p85_db = 20.0 * math.log10(max(p85_rms, 1e-6) / 32768.0)
        effective_floor_db = min(floor_db, max(-52.0, p85_db - 18.0))
    else:
        effective_floor_db = floor_db
    floor_rms = 32768.0 * (10.0 ** (effective_floor_db / 20.0))

    silent_runs: list[tuple[int, int]] = []
    run_s = -1
    for t, rms in frame_rms:
        if rms < floor_rms:
            if run_s < 0:
                run_s = t
        else:
            if run_s >= 0 and (t - run_s) >= max_silence_ms:
                silent_runs.append((run_s, t))
            run_s = -1
    if run_s >= 0 and (span_out - run_s) >= max_silence_ms:
        silent_runs.append((run_s, span_out))

    if protected_intervals_ms:
        silent_runs = [
            (sil_start, sil_end)
            for sil_start, sil_end in silent_runs
            if not any(
                p_end > p_start and sil_start < p_end and sil_end > p_start
                for p_start, p_end in protected_intervals_ms
            )
        ]

    if not silent_runs or (max_extra_splits is not None and max_extra_splits <= 0):
        return [(span_in, span_out)]

    if max_extra_splits is not None and len(silent_runs) > max_extra_splits:
        ranked_runs = sorted(
            silent_runs,
            key=lambda pair: (-(pair[1] - pair[0]), pair[0]),
        )
        silent_runs = sorted(ranked_runs[:max_extra_splits], key=lambda pair: pair[0])

    sub_spans: list[tuple[int, int]] = []
    cursor = span_in
    for s_start, s_end in silent_runs:
        if max_extra_splits is not None and len(sub_spans) >= max_extra_splits:
            break
        raw_cut_out = min(s_end, s_start + keep_edge_ms)
        raw_next_cursor = max(raw_cut_out, s_end - keep_edge_ms)
        if cut_picker_mode != "stock" and s_end > s_start:
            lo_out = max(cursor + 80, s_start)
            hi_out = min(s_end, raw_cut_out + 40)
            if hi_out > lo_out and lo_out >= offset_ms:
                cut_out = (
                    snap_cut_to_rms_valley(
                        samples,
                        sr,
                        raw_cut_out - offset_ms,
                        min_ms=lo_out - offset_ms,
                        max_ms=hi_out - offset_ms,
                        cut_picker_mode=cut_picker_mode,
                    )
                    + offset_ms
                )
            else:
                cut_out = raw_cut_out
            lo_in = max(cut_out, raw_next_cursor - 40)
            hi_in = min(span_out, s_end)
            if hi_in > lo_in and lo_in >= offset_ms:
                next_cursor = (
                    snap_cut_to_rms_valley(
                        samples,
                        sr,
                        raw_next_cursor - offset_ms,
                        min_ms=lo_in - offset_ms,
                        max_ms=hi_in - offset_ms,
                        cut_picker_mode=cut_picker_mode,
                    )
                    + offset_ms
                )
            else:
                next_cursor = raw_next_cursor
        else:
            cut_out = raw_cut_out
            next_cursor = raw_next_cursor
        if cut_out - cursor < min_fragment_ms or span_out - next_cursor < min_fragment_ms:
            continue
        sub_spans.append((cursor, cut_out))
        cursor = max(cut_out, next_cursor)
    if span_out - cursor >= min_fragment_ms or not sub_spans:
        sub_spans.append((cursor, span_out))
    return sub_spans or [(span_in, span_out)]


def _is_island_before_chapter_jump(
    words: Sequence[Word],
    keep_spans: Sequence[WordSpan],
    sp_pos: int,
    idx: int,
    dropped: AbstractSet[int],
    gap_ms: int,
) -> bool:
    """D-415: True when splitting at ``idx`` over a < 1.5 s pause would strand a < 600 ms single
    word right before a >= 1.5 s jump (preventing < 450 ms micro-cut flashes on screen)."""
    w = words[idx]
    if not 500 <= gap_ms < 1_500 or (w.end_ms - w.start_ms) >= 600:
        return False
    sp = keep_spans[sp_pos]
    nxt = next((j for j in range(idx + 1, sp.end_word_idx + 1) if j not in dropped), None)
    if nxt is not None and nxt != idx + 1:
        nxt_ms: int | None = words[nxt].start_ms
    elif nxt is not None:
        return False  # the next word is contiguous speech, so idx is not an island
    else:
        later = keep_spans[sp_pos + 1] if sp_pos + 1 < len(keep_spans) else None
        first_later = (
            next(
                (
                    j
                    for j in range(later.start_word_idx, min(later.end_word_idx + 1, len(words)))
                    if j not in dropped
                ),
                None,
            )
            if later is not None
            else None
        )
        nxt_ms = words[first_later].start_ms if first_later is not None else None
    if nxt_ms is None:
        return False
    return nxt_ms - w.end_ms >= 1_500 or nxt_ms < w.start_ms


def compile_story_to_assembly_spans(
    words: Sequence[Word],
    recipe: MultiCutStoryRecipe,
    audio_wav: Path | None = None,
    *,
    clip_pad_before_ms: int = 80,
    clip_pad_after_ms: int = 120,
    min_micro_span_ms: int = 180,
    voice_clearance_ms: int = 25,
    source_duration_ms: int | None = None,
    auto_prune_fillers: bool = True,
    max_internal_pause_ms: int = 850,
    target_pause_ms: int = 190,
    protected_intervals_ms: Sequence[tuple[int, int]] = (),
    cut_picker_mode: CutPickerMode = "stock",
    language: str = "auto",
) -> CompiledStoryTimeline:
    """Compile a verified ``MultiCutStoryRecipe`` into exact prosody-snapped ``AssemblySpan``s."""
    if cut_picker_mode not in ("stock", "guarded", "unrestricted"):
        raise AudioCraftError(f"Unsupported cut_picker_mode: {cut_picker_mode!r}")
    if not words:
        raise StoryEditorError("Cannot compile multi-cut story with empty words")
    _validate_recipe_word_bounds(words, recipe)
    lang_profile = _resolve_story_language_profile(language, words)
    is_ckb = lang_profile.code == "ckb"

    effective_keep_spans = _snap_keep_spans_to_clause_bounds(
        words,
        recipe.keep_spans,
        has_cold_open=(recipe.cold_open_span is not None),
        language=lang_profile.code,
    )
    dropped: set[int] = set()
    for dr in recipe.drop_ranges:
        dropped.update(range(dr.start_word_idx, dr.end_word_idx + 1))
    filler_single_lexicon: frozenset[str] = (
        _AUTO_PRUNE_FILLER_SINGLES
        if is_ckb
        else frozenset(
            t.lower() if not lang_profile.is_rtl else t
            for t in lang_profile.filler_tokens
            if " " not in t
        )
    )
    if auto_prune_fillers:
        single_fillers = {
            wi
            for sp in effective_keep_spans
            for wi in range(sp.start_word_idx, min(sp.end_word_idx + 1, len(words)))
            if (
                words[wi].w.strip().strip(_STRIP_PUNCT_FILLER).lower()
                if not lang_profile.is_rtl
                else words[wi].w.strip().strip(_STRIP_PUNCT_FILLER)
            )
            in filler_single_lexicon
        }
        protected_cue_words = _protected_visual_cue_word_indices(
            words, effective_keep_spans, recipe.drop_ranges, recipe.visual_cues, single_fillers
        )
        auto_fillers = (
            _detect_spoken_filler_indices(words, effective_keep_spans) if is_ckb else single_fillers
        )
        dropped.update(auto_fillers - protected_cue_words)

    spans_to_tighten = (
        (recipe.cold_open_span, *effective_keep_spans)
        if recipe.cold_open_span is not None
        else effective_keep_spans
    )
    if cut_picker_mode != "stock" and audio_wav is None:
        raise StoryEditorError(
            f"cut_picker_mode={cut_picker_mode!r} requires audio_wav for RMS valley snapping"
        )
    pcm_chunks: list[tuple[int, int, Sequence[int], int]] = []
    if audio_wav is not None:
        span_starts = [
            words[idx].start_ms
            for sp in spans_to_tighten
            for idx in range(sp.start_word_idx, sp.end_word_idx + 1)
            if 0 <= idx < len(words)
        ]
        span_ends = [
            words[idx].end_ms
            for sp in spans_to_tighten
            for idx in range(sp.start_word_idx, sp.end_word_idx + 1)
            if 0 <= idx < len(words)
        ]
        if span_starts and span_ends:
            pad_before = (
                max(clip_pad_before_ms, voice_clearance_ms, target_pause_ms // 2, 500) + 250
            )
            pad_after = max(clip_pad_after_ms, 420, target_pause_ms // 2, 500) + 250
            # Cluster nearby span windows (<=30s gap) so wide cross-chapter cuts never load a
            # continuous 45-minute WAV slice into RAM.
            raw_windows: list[tuple[int, int]] = []
            for sp in spans_to_tighten:
                sp_w = [
                    words[idx]
                    for idx in range(sp.start_word_idx, sp.end_word_idx + 1)
                    if 0 <= idx < len(words)
                ]
                if sp_w:
                    raw_windows.append(
                        (max(0, sp_w[0].start_ms - pad_before), sp_w[-1].end_ms + pad_after)
                    )
            raw_windows.sort()
            merged_windows: list[tuple[int, int]] = []
            for ws, we in raw_windows:
                if merged_windows and ws <= merged_windows[-1][1] + 30_000:
                    merged_windows[-1] = (merged_windows[-1][0], max(merged_windows[-1][1], we))
                else:
                    merged_windows.append((ws, we))
            for ws, we in merged_windows:
                loaded = _load_pcm16_mono_slice(audio_wav, ws, we)
                if loaded is not None:
                    c_samples, c_sr, c_off = loaded
                    c_end = c_off + (len(c_samples) * 1000) // max(1, c_sr)
                    pcm_chunks.append((c_off, c_end, c_samples, c_sr))
    max_source_ms = (
        source_duration_ms
        if source_duration_ms is not None
        else max(w.end_ms for w in words) + clip_pad_after_ms
    )

    def _pcm_for(start_ms: int, end_ms: int) -> tuple[Sequence[int], int, int] | None:
        for c_off, c_end, c_samples, c_sr in pcm_chunks:
            if c_off <= start_ms and end_ms <= c_end:
                return (c_samples, c_sr, c_off)
        for c_off, c_end, c_samples, c_sr in pcm_chunks:
            if c_off <= start_ms <= c_end or c_off <= end_ms <= c_end:
                return (c_samples, c_sr, c_off)
        return None

    # Tighten CTC-smeared silence edges and trim swallowed voiced 'umm/uh' islands against PCM.
    eff_src_words = list(words)
    if pcm_chunks:
        floor_rms = 32768.0 * (10.0 ** (-35.0 / 20.0))

        def _win_rms(ms: int) -> float:
            for c_off, c_end, c_samples, c_sr in pcm_chunks:
                if c_off <= ms <= c_end and c_samples:
                    step_n = max(1, (c_sr * 20) // 1000)
                    i0 = max(0, min(len(c_samples) - 1, int((ms - c_off) * c_sr // 1000)))
                    i1 = min(len(c_samples), i0 + step_n)
                    if i1 <= i0:
                        return 0.0
                    sq = sum(s * s for s in c_samples[i0:i1])
                    return math.sqrt(sq / (i1 - i0))
            return 0.0

        for sp in spans_to_tighten:
            for idx in range(sp.start_word_idx, sp.end_word_idx + 1):
                if idx in dropped:
                    continue
                w = eff_src_words[idx]
                if w.end_ms - w.start_ms < 450:
                    continue
                t = w.start_ms
                islands: list[tuple[int, int]] = []
                cur_s: int | None = None
                cur_e: int | None = None
                quiet_ms = 0
                while t < w.end_ms:
                    if _win_rms(t) >= floor_rms:
                        if cur_s is None:
                            cur_s = t
                        cur_e = t + 20
                        quiet_ms = 0
                    else:
                        if cur_s is not None and cur_e is not None:
                            quiet_ms += 20
                            if quiet_ms >= 60:
                                islands.append((cur_s, cur_e))
                                cur_s = None
                                cur_e = None
                    t += 20
                if cur_s is not None and cur_e is not None:
                    islands.append((cur_s, cur_e))
                if not islands:
                    continue
                first_voiced = islands[0][0]
                last_voiced = islands[-1][1]
                # When a stretched word (>=600ms) immediately follows a dropped CTC hesitation
                # token ('ئێ'/'ئا'), drop the leading swallowed voiced 'ehhh/umm' island.
                prev_is_dropped_filler = (
                    idx > 0
                    and (idx - 1) in dropped
                    and (
                        words[idx - 1].w.strip().strip(_STRIP_PUNCT_FILLER).lower()
                        if not lang_profile.is_rtl
                        else words[idx - 1].w.strip().strip(_STRIP_PUNCT_FILLER)
                    )
                    in filler_single_lexicon
                )
                if prev_is_dropped_filler and (w.end_ms - w.start_ms) >= 600 and len(islands) >= 2:
                    min_word_ms = max(160, len(w.w.strip().strip(_STRIP_PUNCT_FILLER)) * 28)
                    tail_start = islands[-1][0]
                    for k in range(len(islands) - 1, 0, -1):
                        if last_voiced - islands[k][0] >= min_word_ms:
                            tail_start = islands[k][0]
                            break
                        tail_start = islands[k][0]
                    if tail_start > islands[0][1] + 55 and last_voiced - tail_start >= 140:
                        first_voiced = tail_start

                new_s = (
                    max(w.start_ms, first_voiced - 25)
                    if (first_voiced - w.start_ms) >= 180
                    else w.start_ms
                )
                new_e = (
                    min(w.end_ms, last_voiced + 35) if (w.end_ms - last_voiced) >= 180 else w.end_ms
                )
                if new_e - new_s >= 60:
                    eff_src_words[idx] = Word(w=w.w, start_ms=new_s, end_ms=new_e, conf=w.conf)

    # Collect ordered contiguous surviving word runs, prepending any cold_open_span teaser at t=0.
    raw_runs: list[tuple[list[int], StoryBeatRole]] = []
    if recipe.cold_open_span is not None:
        co = recipe.cold_open_span
        co_cur: list[int] = []
        for idx in range(co.start_word_idx, co.end_word_idx + 1):
            if not (0 <= idx < len(eff_src_words)):
                continue
            if idx in dropped:
                if co_cur:
                    raw_runs.append((co_cur, "cold_open"))
                    co_cur = []
            else:
                co_cur.append(idx)
        if co_cur:
            raw_runs.append((co_cur, "cold_open"))
    # Merge explicit protected intervals with CPU-detected laughter/reaction beats so punchline
    # laughs are preserved intact rather than compressed by silence excision (D-401).
    all_protected: list[tuple[int, int]] = [
        (int(ps), int(pe)) for ps, pe in protected_intervals_ms if pe > ps
    ]
    hesitation_spans: list[tuple[int, int]] = []
    if audio_wav is not None:
        from hawedit.audio_signals import (
            detect_laughter_and_reaction_spans,
            detect_voiced_hesitation_spans,
        )

        ordered_slices: list[tuple[int, int]] = []
        seen_slices: set[tuple[int, int]] = set()
        for sp in spans_to_tighten:
            lo = max(0, sp.start_word_idx)
            hi = min(len(eff_src_words), sp.end_word_idx + 1)
            if hi > lo and (lo, hi) not in seen_slices:
                seen_slices.add((lo, hi))
                ordered_slices.append((lo, hi))
                for r_sp in detect_laughter_and_reaction_spans(audio_wav, eff_src_words[lo:hi]):
                    all_protected.append((r_sp.start_ms, r_sp.end_ms))
        if auto_prune_fillers and max_internal_pause_ms > 0:
            for lo, hi in ordered_slices:
                hes_hi = min(len(eff_src_words), hi + 1)
                for h_sp in detect_voiced_hesitation_spans(
                    audio_wav, eff_src_words[lo:hes_hi], protected_spans=all_protected
                ):
                    hesitation_spans.append((h_sp.start_ms, h_sp.end_ms))

    dropped_word_count = 0
    for sp_pos, sp in enumerate(effective_keep_spans):
        cur: list[int] = []
        for idx in range(sp.start_word_idx, sp.end_word_idx + 1):
            if idx in dropped:
                dropped_word_count += 1
                if cur:
                    raw_runs.append((cur, sp.role))
                    cur = []
            else:
                gap_s = eff_src_words[cur[-1]].end_ms if cur else 0
                gap_e = eff_src_words[idx].start_ms
                gap_ms = gap_e - gap_s
                gap_is_protected = bool(
                    cur
                    and gap_ms <= 1_100
                    and any(min(gap_e, pe) - max(gap_s, ps) >= 120 for ps, pe in all_protected)
                )
                gap_has_hesitation = bool(
                    cur
                    and not gap_is_protected
                    and any(hs >= gap_s and he <= gap_e for hs, he in hesitation_spans)
                )
                if (
                    cur
                    and max_internal_pause_ms > 0
                    and (
                        (gap_ms >= max_internal_pause_ms and not gap_is_protected)
                        or gap_has_hesitation
                    )
                    and not (
                        not gap_has_hesitation
                        and _is_island_before_chapter_jump(
                            eff_src_words, effective_keep_spans, sp_pos, idx, dropped, gap_ms
                        )
                    )
                ):
                    raw_runs.append((cur, sp.role))
                    cur = [idx]
                else:
                    cur.append(idx)
        if cur:
            raw_runs.append((cur, sp.role))

    if not raw_runs:
        raise StoryEditorError(f"Story {recipe.story_id!r} has zero surviving words after drops")

    # Trim leading weak continuation fragments from the opening body run (Sorani Kurdish only).
    body_start_pos = 0
    while body_start_pos < len(raw_runs) and raw_runs[body_start_pos][1] == "cold_open":
        body_start_pos += 1
    total_body_words = sum(len(r[0]) for r in raw_runs[body_start_pos:])
    while is_ckb and total_body_words >= 8 and body_start_pos < len(raw_runs):
        first_run = raw_runs[body_start_pos][0]
        first_w = eff_src_words[first_run[0]]
        head_tok = first_w.w.strip().strip(_STRIP_PUNCT_FILLER)
        is_lone_orphan_verb = (
            len(first_run) == 1
            and head_tok
            in ({"هەیە", "نییە", "بوو", "بووە", "بەڵێ", "بەڵی"} | _COPULA_PREDICATES_CKB)
            and body_start_pos + 1 < len(raw_runs)
        )
        is_isolated_interjection_stub = head_tok in {
            "سەیرە",
            "باشە",
            "بەڵێ",
            "بەڵی",
            "تەواوە",
            "ڕاستە",
        } and (
            (first_w.end_ms - first_w.start_ms) >= 900
            or (
                len(first_run) >= 2
                and (eff_src_words[first_run[1]].start_ms - first_w.end_ms) >= 320
            )
        )
        if head_tok in _WEAK_OPENING_TAILS or is_lone_orphan_verb or is_isolated_interjection_stub:
            first_run.pop(0)
            dropped_word_count += 1
            total_body_words -= 1
            if not first_run:
                raw_runs.pop(body_start_pos)
        else:
            break

    # Drop identical non-emphatic duplicate words and dangling jump-cut tails across stitched seams.
    seam_i = body_start_pos
    while seam_i + 1 < len(raw_runs):
        left_run = raw_runs[seam_i][0]
        right_run = raw_runs[seam_i + 1][0]
        if left_run and right_run:
            # Across any jump cut (>= 1 omitted source word), never leave a dangling Sorani
            # 'کە'/'و'/'ئەوەی' clause stub at the tail of left_run (D-415: was >= 4 words).
            if is_ckb:
                omitted = range(left_run[-1] + 1, right_run[0])
                filler_seam = all(
                    eff_src_words[i].w.strip().strip(_STRIP_PUNCT_FILLER)
                    in _AUTO_PRUNE_FILLER_SINGLES
                    for i in omitted
                ) or (
                    len(omitted) == 1
                    and eff_src_words[omitted[0]].w.strip(_HOOK_EDGE) == "لە"
                    and _is_sorani_finite_verb(eff_src_words[right_run[0]].w)
                )  # speech continues straight across a pure filler / false-start 'لە' excision
                if len(omitted) >= 1 and not filler_seam:
                    # A 1-2 word island made only of connectors ('کە لە') is dropped whole.
                    if len(left_run) <= 2 and all(
                        eff_src_words[i].w.strip().strip(_STRIP_PUNCT_FILLER)
                        in _DANGLING_ENDING_TAILS
                        for i in left_run
                    ):
                        dropped_word_count += len(left_run)
                        raw_runs.pop(seam_i)
                        seam_i = max(body_start_pos, seam_i - 1)
                        continue
                    while len(left_run) > 1 and (
                        eff_src_words[left_run[-1]].w.strip().strip(_STRIP_PUNCT_FILLER)
                        in _DANGLING_ENDING_TAILS
                    ):
                        left_run.pop()
                        dropped_word_count += 1
            l_tok = eff_src_words[left_run[-1]].w.strip().strip(_STRIP_PUNCT_FILLER)
            r_tok = eff_src_words[right_run[0]].w.strip().strip(_STRIP_PUNCT_FILLER)
            if not lang_profile.is_rtl:
                l_tok = l_tok.lower()
                r_tok = r_tok.lower()
            if l_tok and l_tok == r_tok and (not is_ckb or l_tok not in _KURDISH_EMPHATIC_DOUBLES):
                left_run.pop()
                dropped_word_count += 1
                if not left_run:
                    raw_runs.pop(seam_i)
                    continue
        seam_i += 1

    # Never terminate a Sorani reel mid-thought on a dangling conjunction/pronoun/ezafe stub.
    if is_ckb:
        while raw_runs and len(raw_runs[-1][0]) > 1:
            last_tok = eff_src_words[raw_runs[-1][0][-1]].w.strip().strip(_STRIP_PUNCT_FILLER)
            if last_tok in _DANGLING_ENDING_TAILS:
                raw_runs[-1][0].pop()
                dropped_word_count += 1
            else:
                break

    def _is_incomplete_trailing_run(run_ids: Sequence[int]) -> bool:
        if not run_ids:
            return True
        r_first, r_last = run_ids[0], run_ids[-1]
        r_word = eff_src_words[r_last].w
        r_tok = r_word.strip().strip(_STRIP_PUNCT_FILLER)
        r_prev = (
            eff_src_words[run_ids[-2]].w.strip().strip(_STRIP_PUNCT_FILLER)
            if len(run_ids) >= 2
            else ""
        )
        if r_tok.endswith(("ییەکی", "یەکی", "ێکی", "ەکی")):
            return True
        if (
            r_tok.endswith("ی")
            and r_prev in _PREPOSITION_OBJECT_INTROS
            and not _is_kurdish_clause_closer(r_word)
        ):
            return True
        if _ends_on_unclosed_conditional(eff_src_words, r_first, r_last) is not None:
            return True
        tail_window = run_ids[-8:]
        last_verb_pos = -1
        for pos_w, wi in enumerate(tail_window):
            if _is_sorani_finite_verb(eff_src_words[wi].w) or _is_kurdish_clause_closer(
                eff_src_words[wi].w
            ):
                last_verb_pos = pos_w
        tail_has_closed_finite_verb = last_verb_pos >= 0 and not any(
            eff_src_words[wi].w.strip().strip(_STRIP_PUNCT_FILLER)
            in {"کە", "چونکە", "بەڵام", "ئەگەر", "کاتێک"}
            for wi in tail_window[last_verb_pos + 1 :]
        )
        return not (
            tail_has_closed_finite_verb
            or _closes_with_copula_complement(eff_src_words, r_last, r_first)
        )

    # Scan backwards over up to 3 short incomplete trailing stub runs (Sorani morphology only).
    if (
        is_ckb
        and len(raw_runs) >= 2
        and raw_runs[-1][1] != "cold_open"
        and len(raw_runs[-1][0]) <= 14
        and _is_incomplete_trailing_run(raw_runs[-1][0])
    ):
        total_body_w = sum(len(r[0]) for r in raw_runs[body_start_pos:])
        dropped_tail_w = 0
        snap_idx: int | None = None
        for back in range(1, min(4, len(raw_runs) - body_start_pos)):
            cand_drop = raw_runs[-back][0]
            if len(cand_drop) > 14 or not _is_incomplete_trailing_run(cand_drop):
                break
            dropped_tail_w += len(cand_drop)
            if dropped_tail_w > 24 or (total_body_w - dropped_tail_w) < 12:
                break
            prior_pos = len(raw_runs) - back - 1
            if prior_pos < body_start_pos:
                break
            if not _is_incomplete_trailing_run(raw_runs[prior_pos][0]):
                snap_idx = prior_pos
                break
        if snap_idx is not None:
            while len(raw_runs) - 1 > snap_idx:
                dropped_word_count += len(raw_runs[-1][0])
                raw_runs.pop()

    # D-415 R5: Coalesce any interior < 1,100 ms run back into its closer adjacent same-beat span
    # whenever separated by a pause (< 1,150 ms) with zero dropped words or voiced hesitations,
    # keeping coalesced protected gaps safely under Grill's 1.50 s silence ceiling with bleed.
    word_beat_owner: dict[int, int] = {}
    for b_idx, b_sp in enumerate(effective_keep_spans):
        for w_i in range(
            max(0, b_sp.start_word_idx), min(len(eff_src_words), b_sp.end_word_idx + 1)
        ):
            word_beat_owner.setdefault(w_i, b_idx)

    def _clean_pause_gap_ms(
        left_ids: Sequence[int], right_ids: Sequence[int], *, max_dropped_bridge: int = 1
    ) -> int | None:
        if not left_ids or not right_ids:
            return None
        l_end_i, r_start_i = left_ids[-1], right_ids[0]
        skipped_words = r_start_i - l_end_i - 1
        if skipped_words < 0 or skipped_words > max_dropped_bridge:
            return None
        if word_beat_owner.get(l_end_i) != word_beat_owner.get(r_start_i):
            return None
        if skipped_words == 1:
            mid_i = l_end_i + 1
            mid_tok = eff_src_words[mid_i].w.strip(_STRIP_PUNCT_FILLER)
            l_tok = eff_src_words[l_end_i].w.strip(_STRIP_PUNCT_FILLER)
            r_tok = eff_src_words[r_start_i].w.strip(_STRIP_PUNCT_FILLER)
            # Never undo an adjacent duplicate stumble dedup or explicit 'بەخوا' drop.
            if mid_tok in (l_tok, r_tok) or mid_tok in {"بەخوا", "وەڵا", "وەڵڵا"}:
                return None
        g_s = eff_src_words[l_end_i].end_ms
        g_e = eff_src_words[r_start_i].start_ms
        g_ms = g_e - g_s
        max_gap = 1_150
        if not (0 <= g_ms < max_gap):
            return None
        if any(hs >= g_s and he <= g_e for hs, he in hesitation_spans):
            return None
        return g_ms

    coalesced_any = True
    while coalesced_any and len(raw_runs) >= 3:
        coalesced_any = False
        for ri in range(1, len(raw_runs) - 1):
            r_ids, r_role = raw_runs[ri]
            if r_role == "cold_open" or not r_ids:
                continue
            r_speech_ms = eff_src_words[r_ids[-1]].end_ms - eff_src_words[r_ids[0]].start_ms
            if r_speech_ms >= 1_100:
                continue
            l_ids, l_role = raw_runs[ri - 1]
            rt_ids, rt_role = raw_runs[ri + 1]
            gap_l = _clean_pause_gap_ms(l_ids, r_ids) if l_role != "cold_open" else None
            gap_r = _clean_pause_gap_ms(r_ids, rt_ids) if rt_role != "cold_open" else None
            if gap_l is not None and (gap_r is None or gap_l <= gap_r):
                bridge = list(range(l_ids[-1] + 1, r_ids[0]))
                all_protected.append(
                    (eff_src_words[l_ids[-1]].end_ms, eff_src_words[r_ids[0]].start_ms)
                )
                l_ids.extend(bridge)
                l_ids.extend(r_ids)
                raw_runs.pop(ri)
                coalesced_any = True
                break
            if gap_r is not None:
                bridge = list(range(r_ids[-1] + 1, rt_ids[0]))
                all_protected.append(
                    (eff_src_words[r_ids[-1]].end_ms, eff_src_words[rt_ids[0]].start_ms)
                )
                raw_runs[ri + 1] = ([*r_ids, *bridge, *rt_ids], rt_role)
                raw_runs.pop(ri)
                coalesced_any = True
                break

    kept_est_s = (
        sum(
            max(0, eff_src_words[r_ids[-1]].end_ms - eff_src_words[r_ids[0]].start_ms)
            for r_ids, _ in raw_runs
            if r_ids
        )
        / 1000.0
    )
    max_total_spans = max(5, min(10, int(round(kept_est_s / 8.5))))

    assembly_spans: list[AssemblySpan] = []
    span_src_indices: list[list[int]] = []  # source word indices per assembly span
    remapped_words: list[Word] = []
    semantic_cuts: list[tuple[int, int]] = []
    orig_to_out_idx: dict[int, int] = {}
    orig_to_out_ms: dict[int, int] = {}
    out_cursor_ms = 0
    half_pause_pad = max(voice_clearance_ms, target_pause_ms // 2)

    for run_pos, (run_indices, role) in enumerate(raw_runs):
        first_idx = run_indices[0]
        last_idx = run_indices[-1]
        first_w = eff_src_words[first_idx]
        last_w = eff_src_words[last_idx]
        pcm = _pcm_for(first_w.start_ms, last_w.end_ms)

        # Compute safe non-overlapping audio bounds around the run without clipping syllables.
        prev_end = eff_src_words[first_idx - 1].end_ms if first_idx > 0 else 0
        gap_before = max(0, first_w.start_ms - prev_end)
        if run_pos == 0:
            if first_idx > 0:
                lead = min(clip_pad_before_ms, gap_before)
                raw_in = max(0, first_w.start_ms - lead)
                min_in = min(first_w.start_ms, max(prev_end, raw_in))
            else:
                raw_in = max(0, first_w.start_ms - clip_pad_before_ms)
                min_in = raw_in
            max_in = first_w.start_ms
        else:
            if first_idx - 1 in dropped:
                # Keep >=30ms clear of excised fillers while giving leading consonants room.
                safe_lead = max(0, gap_before - 30)
                lead = min(40, safe_lead, gap_before // 2) if gap_before > 0 else 0
                raw_in = max(0, first_w.start_ms - lead)
                min_in = max(prev_end + min(30, gap_before // 2), first_w.start_ms - lead)
            else:
                lead = min(half_pause_pad, gap_before // 2) if gap_before > 0 else 0
                raw_in = max(0, first_w.start_ms - lead)
                min_in = max(prev_end, first_w.start_ms - min(half_pause_pad, gap_before))
            max_in = first_w.start_ms
            if hesitation_spans:
                hes_before = max(
                    (
                        he
                        for hs, he in hesitation_spans
                        if hs >= prev_end and he <= first_w.start_ms
                    ),
                    default=None,
                )
                if hes_before is not None:
                    raw_in = max(raw_in, hes_before)
                    min_in = max(min_in, hes_before)
                    max_in = max(min_in, max_in)

        next_src_start = (
            eff_src_words[last_idx + 1].start_ms
            if last_idx + 1 < len(eff_src_words)
            else max_source_ms
        )
        hes_after = (
            min(
                (hs for hs, he in hesitation_spans if hs >= last_w.end_ms and he <= next_src_start),
                default=None,
            )
            if hesitation_spans and last_idx + 1 < len(eff_src_words)
            else None
        )
        if run_pos == len(raw_runs) - 1:
            # Final word of the reel: let the real PCM syllable finish completely (+140ms decay),
            # never bleeding into the next unspoken source word — even on fast 0-80ms transitions.
            end_cap = min(max_source_ms, last_w.end_ms + max(clip_pad_after_ms, 420))
            if last_idx + 1 < len(eff_src_words):
                if next_src_start > last_w.end_ms + 80:
                    end_cap = min(end_cap, next_src_start - 35)
                else:
                    end_cap = min(end_cap, max(last_w.end_ms + 25, next_src_start))
            if hes_after is not None:
                end_cap = min(end_cap, hes_after)
            if pcm is not None:
                rel_out = _extend_end_to_pcm_release(
                    pcm[0],
                    pcm[1],
                    last_w.end_ms,
                    max_end_ms=end_cap,
                    release_pad_ms=140,
                    offset_ms=pcm[2],
                )
                raw_out = rel_out
                min_out = max(last_w.end_ms, rel_out - 40)
                max_out = min(end_cap, rel_out + 40)
            else:
                raw_out = min(end_cap, last_w.end_ms + clip_pad_after_ms)
                min_out = last_w.end_ms
                max_out = raw_out
        else:
            gap_after = max(0, next_src_start - last_w.end_ms)
            if last_idx + 1 in dropped:
                # Let the spoken word finish its acoustic release while staying >=35ms clear.
                safe_tail = max(0, gap_after - 35)
                if pcm is not None and safe_tail > 0:
                    end_cap = min(max_source_ms, last_w.end_ms + min(240, safe_tail))
                    if hes_after is not None:
                        end_cap = min(end_cap, hes_after)
                    rel_out = _extend_end_to_pcm_release(
                        pcm[0],
                        pcm[1],
                        last_w.end_ms,
                        max_end_ms=end_cap,
                        release_pad_ms=55,
                        offset_ms=pcm[2],
                    )
                    raw_out = rel_out
                    min_out = max(last_w.end_ms, rel_out - 30)
                    max_out = min(end_cap, rel_out + 25)
                else:
                    tail = min(15, gap_after // 3) if gap_after > 0 else 0
                    raw_out = min(max_source_ms, last_w.end_ms + tail)
                    min_out = last_w.end_ms
                    max_out = min(
                        max_source_ms,
                        max(last_w.end_ms, next_src_start - min(25, gap_after // 2)),
                        last_w.end_ms + tail,
                    )
            else:
                if pcm is not None and gap_after > 40:
                    end_cap = min(
                        max_source_ms, last_w.end_ms + min(240, max(half_pause_pad, gap_after - 40))
                    )
                    if hes_after is not None:
                        end_cap = min(end_cap, hes_after)
                    rel_out = _extend_end_to_pcm_release(
                        pcm[0],
                        pcm[1],
                        last_w.end_ms,
                        max_end_ms=end_cap,
                        release_pad_ms=55,
                        offset_ms=pcm[2],
                    )
                    raw_out = rel_out
                    min_out = max(last_w.end_ms, rel_out - 30)
                    max_out = min(end_cap, rel_out + 25)
                else:
                    tail = min(half_pause_pad, gap_after // 2) if gap_after > 0 else 0
                    raw_out = min(max_source_ms, last_w.end_ms + tail)
                    min_out = last_w.end_ms
                    max_out = min(
                        max_source_ms,
                        next_src_start,
                        last_w.end_ms + min(half_pause_pad, gap_after),
                    )
        if hes_after is not None:
            raw_out = min(raw_out, hes_after)
            max_out = min(max_out, hes_after)
            min_out = min(min_out, max_out)

        if pcm is not None:
            samples, sr, pcm_offset_ms = pcm
            span_in = (
                snap_cut_to_rms_valley(
                    samples,
                    sr,
                    raw_in - pcm_offset_ms,
                    min_ms=min_in - pcm_offset_ms,
                    max_ms=max_in - pcm_offset_ms,
                    cut_picker_mode=cut_picker_mode,
                )
                + pcm_offset_ms
            )
            span_out = (
                snap_cut_to_rms_valley(
                    samples,
                    sr,
                    raw_out - pcm_offset_ms,
                    min_ms=min_out - pcm_offset_ms,
                    max_ms=max_out - pcm_offset_ms,
                    cut_picker_mode=cut_picker_mode,
                )
                + pcm_offset_ms
            )
        else:
            span_in, span_out = raw_in, raw_out

        # Guarantee every kept word fits strictly inside [span_in, span_out].
        span_in = min(span_in, first_w.start_ms)
        span_out = max(span_out, last_w.end_ms)
        span_dur = span_out - span_in

        # Skip ultra-tiny orphan micro-fragments (< min_micro_span_ms) and any un-coalesceable
        # < 450 ms interior or chapter-jump-flanked flash span when multiple spans exist (D-415 R5).
        if span_dur < min_micro_span_ms and len(raw_runs) > 1 and len(run_indices) == 1:
            dropped_word_count += len(run_indices)
            continue
        if span_dur < 450 and len(raw_runs) > 1:
            has_other_span = bool(assembly_spans) or (run_pos + 1 < len(raw_runs))
            is_interior_span = bool(assembly_spans) and (run_pos + 1 < len(raw_runs))
            left_jump_ms = (
                abs(first_w.start_ms - eff_src_words[raw_runs[run_pos - 1][0][-1]].end_ms)
                if run_pos > 0 and raw_runs[run_pos - 1][0]
                else 99_999
            )
            right_jump_ms = (
                abs(eff_src_words[raw_runs[run_pos + 1][0][0]].start_ms - last_w.end_ms)
                if run_pos + 1 < len(raw_runs) and raw_runs[run_pos + 1][0]
                else 99_999
            )
            flanked_by_jumps = left_jump_ms >= 1_500 and right_jump_ms >= 1_500
            if has_other_span and (is_interior_span or flanked_by_jumps):
                dropped_word_count += len(run_indices)
                continue

        remaining_runs = len(raw_runs) - run_pos
        extra_split_budget = max(0, max_total_spans - (len(assembly_spans) + remaining_runs))

        # Split across any real 16 kHz silent trough >= max_internal_pause_ms (including troughs
        # inside smeared single words) without creating < 1,100 ms fragments or over-splitting.
        sub_windows = (
            _split_span_on_pcm_silences(
                span_in,
                span_out,
                pcm[0],
                pcm[1],
                max_silence_ms=max_internal_pause_ms,
                keep_edge_ms=max(65, target_pause_ms // 2),
                protected_intervals_ms=all_protected,
                offset_ms=pcm[2],
                cut_picker_mode=cut_picker_mode,
                min_fragment_ms=1_100,
                max_extra_splits=extra_split_budget,
            )
            if pcm is not None and max_internal_pause_ms > 0
            else [(span_in, span_out)]
        )

        is_reordered_hook = role == "cold_open" or (
            role == "hook"
            and run_pos == 0
            and len(recipe.keep_spans) > 1
            and recipe.keep_spans[0].start_word_idx > recipe.keep_spans[1].start_word_idx
        )
        span_role: Literal["body", "cold_open"] = "cold_open" if is_reordered_hook else "body"

        # Assign each source word in run_indices to the SINGLE sub-window with the largest
        # overlap so splitting across a CTC-smeared silence trough NEVER duplicates a word.
        assigned_per_sub: list[list[int]] = [[] for _ in sub_windows]
        for src_i in run_indices:
            w = eff_src_words[src_i]
            best_sub = -1
            best_ov = 0
            for s_idx, (sub_in, sub_out) in enumerate(sub_windows):
                ov = min(sub_out, w.end_ms) - max(sub_in, w.start_ms)
                if ov > best_ov:
                    best_ov = ov
                    best_sub = s_idx
            if best_sub >= 0:
                assigned_per_sub[best_sub].append(src_i)

        for (sub_in, sub_out), sub_word_indices in zip(sub_windows, assigned_per_sub, strict=True):
            sub_dur = sub_out - sub_in
            if sub_dur <= 0 or not sub_word_indices:
                continue
            if assembly_spans:
                prev_sp = assembly_spans[-1]
                removed_ms = abs(sub_in - prev_sp.source_out_ms)
                if removed_ms >= 250 or sub_in < prev_sp.source_out_ms:
                    semantic_cuts.append((out_cursor_ms, max(removed_ms, 250)))

            sub_words_src = tuple(
                Word(
                    w=eff_src_words[i].w,
                    start_ms=max(sub_in, eff_src_words[i].start_ms),
                    end_ms=min(sub_out, eff_src_words[i].end_ms),
                    conf=eff_src_words[i].conf,
                )
                for i in sub_word_indices
                if min(sub_out, eff_src_words[i].end_ms) > max(sub_in, eff_src_words[i].start_ms)
            )
            if not sub_words_src:
                continue
            assembly_spans.append(
                AssemblySpan(
                    span_index=len(assembly_spans),
                    source_in_ms=sub_in,
                    source_out_ms=sub_out,
                    duration_ms=sub_dur,
                    sentences=(Sentence(words=sub_words_src, complete=True),),
                    role=span_role,
                )
            )
            span_src_indices.append(list(sub_word_indices))

            for src_i in sub_word_indices:
                w = eff_src_words[src_i]
                ws = out_cursor_ms + max(0, w.start_ms - sub_in)
                we = out_cursor_ms + min(sub_dur, w.end_ms - sub_in)
                if we <= ws:
                    continue
                if span_role != "cold_open" or src_i not in orig_to_out_idx:
                    orig_to_out_idx[src_i] = len(remapped_words)
                    orig_to_out_ms[src_i] = ws
                remapped_words.append(Word(w=w.w, start_ms=ws, end_ms=we, conf=w.conf))

            out_cursor_ms += sub_dur

    # Never leave a tiny < 900 ms spliced tail fragment after a jump-cut at the end of the reel:
    # if the tail is clean, not an unclosed conditional, and within <= 900 ms of spans[-2],
    # coalesce spans[-2] + spans[-1] into one continuous span; otherwise pop spans[-1].
    while len(assembly_spans) >= 2 and assembly_spans[-1].duration_ms < 900:
        last_span = assembly_spans[-1]
        prev_span = assembly_spans[-2]
        if prev_span.role == "cold_open" and last_span.role != "cold_open":
            break
        last_src, prev_src = span_src_indices[-1], span_src_indices[-2]
        exposed = prev_src[-1]
        tail_gap_ms = eff_src_words[last_src[0]].start_ms - eff_src_words[exposed].end_ms
        last_closes_clean = _is_clean_clause_end(
            eff_src_words,
            last_src[-1],
            min(prev_src[0], last_src[0]),
            language=lang_profile.code,
        ) and (
            not is_ckb
            or _ends_on_unclosed_conditional(
                eff_src_words,
                min(prev_src[0], last_src[0]),
                last_src[-1],
            )
            is None
        )
        prev_closes_clean = _is_clean_clause_end(
            eff_src_words,
            exposed,
            prev_src[0],
            language=lang_profile.code,
        )
        max_merge_gap_ms = 900 if prev_closes_clean else 1_500
        can_coalesce = (
            prev_span.role == last_span.role
            and 0 <= tail_gap_ms <= max_merge_gap_ms
            and last_span.source_in_ms >= prev_span.source_in_ms
            and last_span.source_out_ms > prev_span.source_out_ms
            and last_closes_clean
        )
        if can_coalesce:
            assembly_spans.pop()
            assembly_spans.pop()
            span_src_indices.pop()
            span_src_indices.pop()
            prev_out_cursor = out_cursor_ms - last_span.duration_ms - prev_span.duration_ms
            merged_in = prev_span.source_in_ms
            merged_out = last_span.source_out_ms
            merged_dur = merged_out - merged_in
            mid_indices = [
                k for k in range(prev_src[-1] + 1, last_src[0]) if 0 <= k < len(eff_src_words)
            ]
            if mid_indices:
                dropped_word_count = max(0, dropped_word_count - len(mid_indices))
            merged_src_indices = [*prev_src, *mid_indices, *last_src]
            remapped_words = [w for w in remapped_words if w.end_ms <= prev_out_cursor]
            semantic_cuts = [
                sc for sc in semantic_cuts if sc[0] < prev_out_cursor + prev_span.duration_ms
            ]
            merged_words_src = tuple(
                Word(
                    w=eff_src_words[i].w,
                    start_ms=max(merged_in, eff_src_words[i].start_ms),
                    end_ms=min(merged_out, eff_src_words[i].end_ms),
                    conf=eff_src_words[i].conf,
                )
                for i in merged_src_indices
                if min(merged_out, eff_src_words[i].end_ms)
                > max(merged_in, eff_src_words[i].start_ms)
            )
            assembly_spans.append(
                AssemblySpan(
                    span_index=len(assembly_spans),
                    source_in_ms=merged_in,
                    source_out_ms=merged_out,
                    duration_ms=merged_dur,
                    sentences=(Sentence(words=merged_words_src, complete=True),),
                    role=prev_span.role,
                )
            )
            span_src_indices.append(merged_src_indices)
            for src_i in merged_src_indices:
                w = eff_src_words[src_i]
                ws = prev_out_cursor + max(0, w.start_ms - merged_in)
                we = prev_out_cursor + min(merged_dur, w.end_ms - merged_in)
                if we <= ws:
                    continue
                if prev_span.role != "cold_open" or src_i not in orig_to_out_idx:
                    orig_to_out_idx[src_i] = len(remapped_words)
                    orig_to_out_ms[src_i] = ws
                remapped_words.append(Word(w=w.w, start_ms=ws, end_ms=we, conf=w.conf))
            out_cursor_ms = prev_out_cursor + merged_dur
            continue
        if not prev_closes_clean:
            break
        dropped_tail = assembly_spans.pop()
        span_src_indices.pop()
        out_cursor_ms -= dropped_tail.duration_ms
        remapped_words = [w for w in remapped_words if w.end_ms <= out_cursor_ms]
        semantic_cuts = [sc for sc in semantic_cuts if sc[0] < out_cursor_ms]
    kept_word_count = len(remapped_words)
    orig_to_out_idx = {
        src_i: out_idx
        for src_i, out_idx in orig_to_out_idx.items()
        if 0 <= out_idx < kept_word_count
        and 0 <= orig_to_out_ms.get(src_i, out_cursor_ms + 1) <= out_cursor_ms
    }
    orig_to_out_ms = {
        src_i: out_ms
        for src_i, out_ms in orig_to_out_ms.items()
        if src_i in orig_to_out_idx and 0 <= out_ms <= out_cursor_ms
    }

    if not assembly_spans or not remapped_words:
        raise StoryEditorError(f"Story {recipe.story_id!r} compiled to zero assembly spans")

    cold_open_end_ms: int | None = None
    co_acc = 0
    for a_sp in assembly_spans:
        if a_sp.role == "cold_open":
            co_acc += a_sp.duration_ms
        else:
            if co_acc > 0:
                cold_open_end_ms = co_acc
            break

    return CompiledStoryTimeline(
        recipe=recipe,
        assembly_spans=tuple(assembly_spans),
        remapped_words=tuple(remapped_words),
        semantic_cut_times_ms=tuple(semantic_cuts),
        total_duration_ms=out_cursor_ms,
        original_to_output_word_idx=orig_to_out_idx,
        word_idx_to_output_ms=orig_to_out_ms,
        dropped_word_count=dropped_word_count,
        cold_open_end_ms=cold_open_end_ms,
    )
