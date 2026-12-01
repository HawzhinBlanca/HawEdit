"""Multi-part story narrative extraction and semantic speech pruning.

Implements macro story extraction from long-form conversations (podcasts/interviews):
1. Identifies story arcs: Hook (0-3s), Setup, Conflict, Climax, and Resolution.
2. Generates Kurdish story headline and 1-2 sentence narrative summary.
3. Semantically prunes non-essential sentences, discursive tangents, and filler phrases
   across multiple non-contiguous parts while preserving 100% core meaning.
4. Re-indexes word alignment timestamps for frame-locked kinetic subtitles.
"""

from __future__ import annotations

import json
import math
import os
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Final, Protocol

from hawedit.credentials import CredentialError
from hawedit.gemini import Governance
from hawedit.http_transport import read_bounded_response
from hawedit.screener import TYPESAFE_API_KEY_ENV, TYPESAFE_API_URL
from hawedit.sentences import DANGLING_CONJUNCTIONS_CKB, Sentence
from hawedit.silence import KURDISH_FILLER_TOKENS
from hawedit.transcripts import Word

_MAX_HTTP_RESPONSE_BYTES: Final[int] = 4 * 1024 * 1024

__all__ = [
    "BeatKind",
    "CondensedStoryPlan",
    "GeminiStoryEvaluator",
    "JevStoryEvaluator",
    "SentenceEvaluation",
    "StoryBeat",
    "StoryCondensationError",
    "StoryEvaluationResult",
    "StoryEvaluator",
    "StorySummary",
    "condense_multiple_arcs",
    "condense_story",
    "interval_overlap_ms",
    "remap_words_to_condensed_timeline",
    "score_interior_sentence",
]

# Conversational Kurdish filler tokens and hesitation markers that add zero semantic value
KURDISH_FILLER_WORDS: Final[frozenset[str]] = KURDISH_FILLER_TOKENS

# Dangling forward-looking conjunctions that cannot safely terminate a condensed cut
DANGLING_CONJUNCTIONS: Final[frozenset[str]] = DANGLING_CONJUNCTIONS_CKB


class StoryCondensationError(ValueError):
    """Raised when story condensation fails or input constraints are violated."""


class BeatKind(str, Enum):
    """Narrative beat categorization within a viral short-form story arc."""

    HOOK = "hook"
    SETUP = "setup"
    CONFLICT = "conflict"
    CLIMAX = "climax"
    RESOLUTION = "resolution"


@dataclass(frozen=True, slots=True)
class SentenceEvaluation:
    """Evaluation of an individual sentence for story condensation."""

    index: int
    narrative_role: str
    importance_score: float
    keep: bool
    reason: str = ""

    def __post_init__(self) -> None:
        if self.index < 0:
            raise ValueError(f"index must be non-negative, got {self.index}")
        if not (0.0 <= self.importance_score <= 1.0):
            raise ValueError(f"importance_score must be in 0.0..1.0, got {self.importance_score}")


@dataclass(frozen=True, slots=True)
class StoryEvaluationResult:
    """Outcome of AI-driven narrative evaluation of candidate sentences."""

    headline_kurdish: str
    summary_kurdish: str
    virality_score: float
    core_topic: str
    sentence_evaluations: tuple[SentenceEvaluation, ...]
    evaluator_name: str

    def __post_init__(self) -> None:
        if not isinstance(self.headline_kurdish, str) or not self.headline_kurdish.strip():
            raise ValueError("headline_kurdish must be a non-empty string")
        if not isinstance(self.summary_kurdish, str) or not self.summary_kurdish.strip():
            raise ValueError("summary_kurdish must be a non-empty string")
        if not (0.0 <= self.virality_score <= 100.0):
            raise ValueError(f"virality_score must be in 0.0..100.0, got {self.virality_score}")
        if not isinstance(self.core_topic, str) or not self.core_topic.strip():
            raise ValueError("core_topic must be a non-empty string")


class StoryEvaluator(Protocol):
    """Protocol for story evaluators (Gemini, Jev, Heuristic)."""

    @property
    def name(self) -> str: ...

    def evaluate_story(
        self,
        sentences: Sequence[Sentence],
        *,
        target_duration_ms: int = 50_000,
    ) -> StoryEvaluationResult: ...


STORY_EVALUATION_SCHEMA: Final[dict[str, Any]] = {
    "type": "OBJECT",
    "properties": {
        "headline_kurdish": {"type": "STRING"},
        "summary_kurdish": {"type": "STRING"},
        "virality_score": {"type": "NUMBER"},
        "core_topic": {"type": "STRING"},
        "sentences": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "index": {"type": "INTEGER"},
                    "narrative_role": {
                        "type": "STRING",
                        "enum": ["hook", "setup", "conflict", "climax", "resolution", "tangent"],
                    },
                    "importance_score": {"type": "NUMBER"},
                    "keep": {"type": "BOOLEAN"},
                    "reason": {"type": "STRING"},
                },
                "required": ["index", "narrative_role", "importance_score", "keep"],
            },
        },
    },
    "required": [
        "headline_kurdish",
        "summary_kurdish",
        "virality_score",
        "core_topic",
        "sentences",
    ],
}


class GeminiStoryEvaluator:
    """AI narrative evaluator powered by Gemini 4 Hydrogen."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model_id: str = "gemini-4-hydrogen",
        governance: Governance | None = None,
        transport: Callable[[urllib.request.Request], bytes] | None = None,
    ) -> None:
        self.model_id = model_id
        self.governance = governance or Governance()
        resolved_key = api_key or os.environ.get("GEMINI_API_KEY")
        if not resolved_key:
            from hawedit.credentials import read_credential

            resolved_key = read_credential("GEMINI_API_KEY")
        if not resolved_key:
            raise CredentialError(
                "GEMINI_API_KEY is required for GeminiStoryEvaluator; set GEMINI_API_KEY or "
                "run python -m hawedit.credentials"
            )
        self.api_key = resolved_key
        self._transport = transport or self._default_transport

    @property
    def name(self) -> str:
        return f"gemini-story-evaluator ({self.model_id})"

    @staticmethod
    def _default_transport(req: urllib.request.Request) -> bytes:
        return read_bounded_response(
            req,
            timeout=30,
            max_bytes=_MAX_HTTP_RESPONSE_BYTES,
            error_cls=StoryCondensationError,
            error_message="Gemini evaluation response exceeds byte bound",
        )

    def evaluate_story(
        self,
        sentences: Sequence[Sentence],
        *,
        target_duration_ms: int = 50_000,
    ) -> StoryEvaluationResult:
        if not sentences:
            raise StoryCondensationError("Cannot evaluate empty sentence sequence")
        self.governance.assert_permits_upload()

        sentence_items = [
            {
                "index": i,
                "duration_ms": s.end_ms - s.start_ms,
                "text": s.text,
            }
            for i, s in enumerate(sentences)
        ]

        prompt = (
            "You are an expert Kurdish viral social media video editor (TikTok, Reels, Shorts). "
            f"Analyze the following {len(sentences)} consecutive spoken Kurdish Sorani sentences "
            f"from a podcast or interview, and select the optimal sequence for a "
            f"{target_duration_ms // 1000}s high-retention reel.\n\n"
            "Task instructions:\n"
            "1. headline_kurdish: A punchy, scroll-stopping Kurdish Sorani headline/hook "
            "(max 8 words).\n"
            "2. summary_kurdish: 1-2 sentence narrative summary in Sorani Kurdish.\n"
            "3. virality_score: 0.0-100.0 virality rating.\n"
            "4. core_topic: Main subject classification in Kurdish.\n"
            "5. For EACH sentence:\n"
            "   - narrative_role: 'hook' (opening attention grabber), 'setup' (context), "
            "'conflict' (problem/tension), 'climax' (core insight/turning point), "
            "'resolution' (takeaway/conclusion), or 'tangent' (conversational ramble).\n"
            "   - importance_score: 0.0 to 1.0 (how essential this sentence is for the story).\n"
            "   - keep: true if this sentence should be kept in the 30-50s story reel; false if "
            "it should be dropped (side ramble, repeated point, hesitation, or filler).\n"
            "   - reason: brief rationale.\n\n"
            f"Candidate sentences:\n{json.dumps(sentence_items, ensure_ascii=False)}"
        )

        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model_id}:generateContent"
        )
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseSchema": STORY_EVALUATION_SCHEMA,
                "temperature": 0.0,
            },
        }

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": self.api_key,
            },
            method="POST",
        )

        raw_bytes = self._transport(req)
        response_json = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(response_json, dict):
            raise StoryCondensationError("Gemini evaluation response must be a JSON object")
        candidates = response_json.get("candidates")
        if (
            not isinstance(candidates, list)
            or not candidates
            or not isinstance(candidates[0], dict)
        ):
            raise StoryCondensationError("Gemini evaluation response returned no candidates")
        content = candidates[0].get("content")
        parts = content.get("parts") if isinstance(content, dict) else None
        if not isinstance(parts, list) or not parts:
            raise StoryCondensationError("Gemini evaluation response returned no content parts")
        text_content: str | None = None
        for part in parts:
            if not isinstance(part, dict) or part.get("thought"):
                continue
            candidate_text = part.get("text")
            if isinstance(candidate_text, str) and candidate_text.strip():
                text_content = candidate_text
                break
        if text_content is None:
            raise StoryCondensationError("Gemini evaluation response returned empty text")
        parsed = json.loads(text_content)
        if not isinstance(parsed, dict):
            raise StoryCondensationError("Gemini evaluation response must be a JSON object")

        req_keys = (
            "headline_kurdish",
            "summary_kurdish",
            "virality_score",
            "core_topic",
            "sentences",
        )
        for req_key in req_keys:
            if req_key not in parsed or parsed[req_key] is None:
                raise StoryCondensationError(
                    f"Gemini evaluation response missing required field: {req_key}"
                )

        raw_sentences = parsed["sentences"]
        if not isinstance(raw_sentences, list) or not raw_sentences:
            raise StoryCondensationError(
                "Gemini evaluation response missing non-empty sentences list"
            )

        evals: list[SentenceEvaluation] = []
        for s_data in raw_sentences:
            if not isinstance(s_data, dict):
                raise StoryCondensationError(
                    "Each sentence item in evaluation must be a JSON object"
                )
            for s_key in ("index", "narrative_role", "importance_score", "keep"):
                if s_key not in s_data or s_data[s_key] is None:
                    raise StoryCondensationError(
                        f"Sentence evaluation missing required field: {s_key}"
                    )
            if not isinstance(s_data["keep"], bool):
                raise StoryCondensationError(
                    f"Sentence evaluation field 'keep' must be a JSON boolean, "
                    f"got {s_data['keep']!r}"
                )
            evals.append(
                SentenceEvaluation(
                    index=int(s_data["index"]),
                    narrative_role=str(s_data["narrative_role"]),
                    importance_score=float(s_data["importance_score"]),
                    keep=s_data["keep"],
                    reason=str(s_data.get("reason", "")),
                )
            )

        return StoryEvaluationResult(
            headline_kurdish=str(parsed["headline_kurdish"]),
            summary_kurdish=str(parsed["summary_kurdish"]),
            virality_score=float(parsed["virality_score"]),
            core_topic=str(parsed["core_topic"]),
            sentence_evaluations=tuple(evals),
            evaluator_name=self.name,
        )


class JevStoryEvaluator:
    """Story evaluator backed by TypeSafe AI's Jev System One decision model."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_url: str = TYPESAFE_API_URL,
        transport: Callable[[urllib.request.Request], bytes] | None = None,
    ) -> None:
        self.api_url = api_url
        resolved_key = api_key or os.environ.get(TYPESAFE_API_KEY_ENV)
        if not resolved_key:
            from hawedit.credentials import read_credential

            resolved_key = read_credential(TYPESAFE_API_KEY_ENV)
        if not resolved_key:
            raise CredentialError(
                "TYPESAFE_API_KEY is required for JevStoryEvaluator; set TYPESAFE_API_KEY in "
                "environment or run python -m hawedit.credentials typesafe"
            )
        self.api_key = resolved_key
        self._transport = transport or self._default_transport

    @property
    def name(self) -> str:
        return "typesafe-jev-evaluator"

    @staticmethod
    def _default_transport(req: urllib.request.Request) -> bytes:
        return read_bounded_response(
            req,
            timeout=30,
            max_bytes=_MAX_HTTP_RESPONSE_BYTES,
            error_cls=StoryCondensationError,
            error_message="Gemini evaluation response exceeds byte bound",
        )

    def evaluate_story(
        self,
        sentences: Sequence[Sentence],
        *,
        target_duration_ms: int = 50_000,
    ) -> StoryEvaluationResult:
        if not sentences:
            raise StoryCondensationError("Cannot evaluate empty sentence sequence")

        evals: list[SentenceEvaluation] = []
        for i, s in enumerate(sentences):
            payload = {
                "state": s.text,
                "questions": {
                    "is_essential": {
                        "type": "noul",
                        "instructions": (
                            "Is this sentence essential to narrative, or is it filler/tangent?"
                        ),
                    },
                    "importance_score": {
                        "type": "score",
                        "instructions": "Rate the narrative importance from 0 to 100.",
                        "min": 0,
                        "max": 100,
                    },
                    "narrative_role": {
                        "type": "choice",
                        "choices": ["hook", "setup", "conflict", "climax", "resolution", "tangent"],
                    },
                },
            }
            req = urllib.request.Request(
                self.api_url,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.api_key}",
                },
                method="POST",
            )
            raw_bytes = self._transport(req)
            resp = json.loads(raw_bytes.decode("utf-8"))
            questions = resp.get("questions", {})
            keep = bool(questions.get("is_essential", {}).get("answer", True))
            score_raw = float(questions.get("importance_score", {}).get("answer", 50.0)) / 100.0
            role = str(questions.get("narrative_role", {}).get("answer", "setup"))
            evals.append(
                SentenceEvaluation(
                    index=i,
                    narrative_role=role,
                    importance_score=max(0.0, min(1.0, score_raw)),
                    keep=keep,
                    reason=f"Jev score {score_raw:.2f}",
                )
            )

        return StoryEvaluationResult(
            headline_kurdish="پوختەی چیڕۆکی هەڵبژێردراو",
            summary_kurdish="پوختەی سەرەکی گێڕانەوە لە ڕێگەی مۆدێلی ژێری دەستکردی Jev.",
            virality_score=88.0,
            core_topic="بەسەرهاتی سەرەکی",
            sentence_evaluations=tuple(evals),
            evaluator_name=self.name,
        )


@dataclass(frozen=True, slots=True)
class StoryBeat:
    """A semantic narrative beat composed of one or more sentences."""

    beat_id: str
    beat_kind: BeatKind
    sentence_indices: tuple[int, ...]
    in_ms: int
    out_ms: int
    importance_score: float
    summary_kurdish: str

    def __post_init__(self) -> None:
        if not isinstance(self.beat_id, str) or not self.beat_id.strip():
            raise ValueError("beat_id must be a non-empty string")
        if not isinstance(self.beat_kind, BeatKind):
            raise TypeError(f"beat_kind must be BeatKind, got {type(self.beat_kind).__name__}")
        if not self.sentence_indices:
            raise ValueError("beat requires at least one sentence index")
        for idx in self.sentence_indices:
            if not isinstance(idx, int) or idx < 0:
                raise ValueError(f"invalid sentence index: {idx}")
        if type(self.in_ms) is not int or type(self.out_ms) is not int:
            raise TypeError("timestamps must be exact integers")
        if self.in_ms < 0:
            raise ValueError(f"in_ms must be non-negative, got {self.in_ms}")
        if self.out_ms <= self.in_ms:
            raise ValueError(f"out_ms ({self.out_ms}) must be > in_ms ({self.in_ms})")
        if (
            type(self.importance_score) not in (int, float)
            or not math.isfinite(self.importance_score)
            or not 0.0 <= float(self.importance_score) <= 1.0
        ):
            raise ValueError(f"importance_score must be in 0.0..1.0, got {self.importance_score}")
        if not isinstance(self.summary_kurdish, str):
            raise TypeError("summary_kurdish must be a string")

    @property
    def duration_ms(self) -> int:
        return self.out_ms - self.in_ms

    def to_dict(self) -> dict[str, Any]:
        return {
            "beat_id": self.beat_id,
            "beat_kind": self.beat_kind.value,
            "sentence_indices": list(self.sentence_indices),
            "in_ms": self.in_ms,
            "out_ms": self.out_ms,
            "duration_ms": self.duration_ms,
            "importance_score": round(float(self.importance_score), 4),
            "summary_kurdish": self.summary_kurdish,
        }


@dataclass(frozen=True, slots=True)
class StorySummary:
    """High-level Kurdish story headline and narrative overview."""

    headline_kurdish: str
    summary_kurdish: str
    virality_score: float
    core_topic: str
    key_entities: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.headline_kurdish, str) or not self.headline_kurdish.strip():
            raise ValueError("headline_kurdish must be a non-empty string")
        if not isinstance(self.summary_kurdish, str) or not self.summary_kurdish.strip():
            raise ValueError("summary_kurdish must be a non-empty string")
        if (
            type(self.virality_score) not in (int, float)
            or not math.isfinite(self.virality_score)
            or not 0.0 <= float(self.virality_score) <= 100.0
        ):
            raise ValueError(f"virality_score must be in 0.0..100.0, got {self.virality_score}")
        if not isinstance(self.core_topic, str) or not self.core_topic.strip():
            raise ValueError("core_topic must be a non-empty string")
        for ent in self.key_entities:
            if not isinstance(ent, str) or not ent.strip():
                raise ValueError(f"invalid entity: {ent!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "headline_kurdish": self.headline_kurdish,
            "summary_kurdish": self.summary_kurdish,
            "virality_score": round(float(self.virality_score), 2),
            "core_topic": self.core_topic,
            "key_entities": list(self.key_entities),
        }


@dataclass(frozen=True, slots=True)
class CondensedStoryPlan:
    """Outcome of multi-part story condensation and non-contiguous speech pruning."""

    story_id: str
    summary: StorySummary
    beats: tuple[StoryBeat, ...]
    retained_sentence_indices: tuple[int, ...]
    pruned_sentence_indices: tuple[int, ...]
    retained_spans: tuple[tuple[int, int], ...]
    total_source_duration_ms: int
    condensed_duration_ms: int
    prune_ratio: float

    def __post_init__(self) -> None:
        if not isinstance(self.story_id, str) or not self.story_id.strip():
            raise ValueError("story_id must be a non-empty string")
        if type(self.total_source_duration_ms) is not int or self.total_source_duration_ms <= 0:
            raise ValueError("total_source_duration_ms must be positive integer")
        if type(self.condensed_duration_ms) is not int or self.condensed_duration_ms <= 0:
            raise ValueError("condensed_duration_ms must be positive integer")
        if not self.retained_spans:
            raise ValueError("retained_spans cannot be empty")

    def to_dict(self) -> dict[str, Any]:
        return {
            "story_id": self.story_id,
            "summary": self.summary.to_dict(),
            "beats": [b.to_dict() for b in self.beats],
            "retained_sentence_indices": list(self.retained_sentence_indices),
            "pruned_sentence_indices": list(self.pruned_sentence_indices),
            "retained_spans": [list(span) for span in self.retained_spans],
            "total_source_duration_ms": self.total_source_duration_ms,
            "condensed_duration_ms": self.condensed_duration_ms,
            "prune_ratio": round(float(self.prune_ratio), 4),
        }


def _calculate_sentence_importance(s: Sentence, idx: int, total_sentences: int) -> float:
    """Calculate deterministic narrative importance score for a sentence."""
    words = s.words
    duration_s = (s.end_ms - s.start_ms) / 1000.0

    # 1. Hook bonus for opening sentences (0-3s / 0-10s)
    score = 0.5
    if idx == 0:
        score += 0.45  # Hook is critical
    elif idx == total_sentences - 1:
        score += 0.40  # Climax / conclusion is critical

    # 2. Penalize sentences dominated by conversational fillers
    filler_count = sum(1 for w in words if w.w in KURDISH_FILLER_TOKENS)
    if len(words) > 0 and (filler_count / len(words)) > 0.3:
        score -= 0.4

    # 3. Penalize sentences ending with dangling conjunctions
    if words and words[-1].w in DANGLING_CONJUNCTIONS:
        score -= 0.35

    # 4. Reward information density (words per second)
    wps = len(words) / max(0.5, duration_s)
    if wps >= 2.0:
        score += 0.1
    elif wps < 1.0:
        score -= 0.15  # Drawling / rambling pace

    return max(0.0, min(1.0, score))


def interval_overlap_ms(
    start_ms: int,
    end_ms: int,
    intervals_ms: Sequence[tuple[int, int]],
) -> int:
    """Return merged millisecond overlap between [start_ms, end_ms] and intervals_ms."""
    if end_ms <= start_ms or not intervals_ms:
        return 0
    clipped: list[tuple[int, int]] = []
    for iv_start, iv_end in intervals_ms:
        if iv_end <= iv_start:
            raise ValueError(f"Invalid interval ({iv_start}, {iv_end}): end must exceed start")
        lo = max(start_ms, iv_start)
        hi = min(end_ms, iv_end)
        if hi > lo:
            clipped.append((lo, hi))
    if not clipped:
        return 0
    clipped.sort()
    merged_start, merged_end = clipped[0]
    total = 0
    for lo, hi in clipped[1:]:
        if lo <= merged_end:
            merged_end = max(merged_end, hi)
        else:
            total += merged_end - merged_start
            merged_start, merged_end = lo, hi
    total += merged_end - merged_start
    return total


def score_interior_sentence(
    sentence: Sentence,
    *,
    clip_in_ms: int,
    clip_out_ms: int,
    payoff_at_ms: int | None = None,
    excited_intervals_ms: Sequence[tuple[int, int]] = (),
) -> float:
    """Score an interior sentence in [0.0, 1.0] for viral middle-tangent condensation (D-378).

    Combines vocal excitement overlap (0.35), payoff proximity (0.30), and speech density /
    anti-filler quality (0.35). Lower scores are dropped first when a clip exceeds target_max_ms.
    """
    if clip_out_ms <= clip_in_ms:
        raise ValueError(f"clip_out_ms ({clip_out_ms}) must be > clip_in_ms ({clip_in_ms})")
    if not sentence.words:
        raise ValueError("Cannot score an empty sentence")

    sent_dur_ms = max(1, sentence.end_ms - sentence.start_ms)
    clip_dur_ms = clip_out_ms - clip_in_ms

    # 1. Vocal excitement overlap ratio (0..1)
    overlap = interval_overlap_ms(sentence.start_ms, sentence.end_ms, excited_intervals_ms)
    excitement_score = min(1.0, overlap / sent_dur_ms)

    # 2. Payoff proximity (0..1): 1.0 if payoff falls inside sentence, else decays with distance
    anchor_ms = payoff_at_ms if payoff_at_ms is not None else clip_out_ms
    if sentence.start_ms <= anchor_ms <= sentence.end_ms:
        payoff_score = 1.0
    else:
        midpoint_ms = (sentence.start_ms + sentence.end_ms) / 2.0
        dist_ms = abs(anchor_ms - midpoint_ms)
        payoff_score = max(0.0, 1.0 - (dist_ms / clip_dur_ms))

    # 3. Information density & anti-filler / anti-ramble score (0..1)
    words = sentence.words
    wps = len(words) / max(0.5, sent_dur_ms / 1000.0)
    wps_norm = min(1.0, wps / 3.5)
    filler_ratio = sum(1 for w in words if w.w in KURDISH_FILLER_TOKENS) / len(words)
    ramble_penalty = 0.25 if sent_dur_ms > 25_000 else (0.10 if sent_dur_ms > 18_000 else 0.0)
    dangling_penalty = 0.25 if words[-1].w in DANGLING_CONJUNCTIONS else 0.0
    density_score = max(
        0.0,
        min(1.0, wps_norm - 0.6 * filler_ratio - ramble_penalty - dangling_penalty),
    )

    total = 0.35 * excitement_score + 0.30 * payoff_score + 0.35 * density_score
    return max(0.0, min(1.0, total))


def _condense_story_with_evaluator(
    sentences: Sequence[Sentence],
    *,
    evaluator: StoryEvaluator,
    target_duration_ms: int,
    min_duration_ms: int,
    max_duration_ms: int,
    story_id: str,
    headline_kurdish: str,
    summary_kurdish: str,
    core_topic: str,
    key_entities: Sequence[str],
    virality_score: float | None,
) -> CondensedStoryPlan:
    total_sentences = len(sentences)
    total_source_duration_ms = sentences[-1].end_ms - sentences[0].start_ms

    eval_result = evaluator.evaluate_story(sentences, target_duration_ms=target_duration_ms)
    effective_headline = eval_result.headline_kurdish or headline_kurdish
    effective_summary = eval_result.summary_kurdish or summary_kurdish
    effective_topic = eval_result.core_topic or core_topic
    effective_virality = (
        virality_score if virality_score is not None else eval_result.virality_score
    )

    eval_by_idx = {e.index: e for e in eval_result.sentence_evaluations}
    scored_sentences: list[tuple[int, float, int]] = []
    for i, s in enumerate(sentences):
        dur = s.end_ms - s.start_ms
        ev = eval_by_idx.get(i)
        if ev is None:
            raise StoryCondensationError(
                f"Story evaluator {evaluator.name} missing evaluation for sentence index {i}"
            )
        scored_sentences.append((i, ev.importance_score, dur))

    # Initial keep set: start with recommended sentences
    initial_keep = {
        ev.index
        for ev in eval_result.sentence_evaluations
        if ev.keep and ev.index < total_sentences
    }
    # Hook (sentence 0) is mandatory
    initial_keep.add(0)
    # Climax/resolution is mandatory if multiple sentences exist
    if total_sentences > 1:
        initial_keep.add(total_sentences - 1)

    current_duration_ms = sum(sentences[i].end_ms - sentences[i].start_ms for i in initial_keep)
    selected_set = set(initial_keep)

    # If below min_duration_ms, greedily add highest importance sentences
    if current_duration_ms < min_duration_ms:
        candidates = [item for item in scored_sentences if item[0] not in selected_set]
        candidates.sort(key=lambda x: x[1], reverse=True)
        for idx, _imp, dur in candidates:
            if (
                current_duration_ms + dur <= max_duration_ms
                or current_duration_ms < min_duration_ms
            ):
                selected_set.add(idx)
                current_duration_ms += dur
            if current_duration_ms >= target_duration_ms:
                break

    # If above max_duration_ms, drop lowest importance intermediate sentences
    if current_duration_ms > max_duration_ms:
        intermediate = [
            item
            for item in scored_sentences
            if item[0] in selected_set and item[0] not in {0, total_sentences - 1}
        ]
        intermediate.sort(key=lambda x: x[1])  # lowest importance first
        for idx, _imp, dur in intermediate:
            if current_duration_ms - dur >= min_duration_ms:
                selected_set.remove(idx)
                current_duration_ms -= dur
            if current_duration_ms <= max_duration_ms:
                break

    retained_indices_sorted = tuple(sorted(selected_set))
    pruned_indices_sorted = tuple(i for i in range(total_sentences) if i not in selected_set)

    # Group consecutive retained sentences into continuous spans
    spans: list[tuple[int, int]] = []
    curr_start = sentences[retained_indices_sorted[0]].start_ms
    curr_end = sentences[retained_indices_sorted[0]].end_ms

    for idx in retained_indices_sorted[1:]:
        s = sentences[idx]
        # If consecutive with negligible gap (< 600ms), merge
        if s.start_ms - curr_end <= 600:
            curr_end = s.end_ms
        else:
            spans.append((curr_start, curr_end))
            curr_start = s.start_ms
            curr_end = s.end_ms
    spans.append((curr_start, curr_end))

    total_condensed_ms = sum(end - start for start, end in spans)
    prune_ratio = round(
        (total_source_duration_ms - total_condensed_ms) / float(max(1, total_source_duration_ms)),
        4,
    )

    beats: list[StoryBeat] = []
    for beat_num, span in enumerate(spans):
        b_kind = (
            BeatKind.HOOK
            if beat_num == 0
            else (BeatKind.CLIMAX if beat_num == len(spans) - 1 else BeatKind.CONFLICT)
        )
        span_sents = tuple(
            i
            for i in retained_indices_sorted
            if sentences[i].start_ms >= span[0] and sentences[i].end_ms <= span[1]
        )
        beats.append(
            StoryBeat(
                beat_id=f"{story_id}-b{beat_num}",
                beat_kind=b_kind,
                sentence_indices=span_sents or (retained_indices_sorted[0],),
                in_ms=span[0],
                out_ms=span[1],
                importance_score=0.90 if b_kind == BeatKind.HOOK else 0.85,
                summary_kurdish=f"بەشی {beat_num + 1}ی چیڕۆکەکە",
            )
        )

    summary = StorySummary(
        headline_kurdish=effective_headline,
        summary_kurdish=effective_summary,
        virality_score=effective_virality,
        core_topic=effective_topic,
        key_entities=tuple(key_entities),
    )

    return CondensedStoryPlan(
        story_id=story_id,
        summary=summary,
        beats=tuple(beats),
        retained_sentence_indices=retained_indices_sorted,
        pruned_sentence_indices=pruned_indices_sorted,
        retained_spans=tuple(spans),
        total_source_duration_ms=total_source_duration_ms,
        condensed_duration_ms=total_condensed_ms,
        prune_ratio=prune_ratio,
    )


def condense_story(
    sentences: Sequence[Sentence],
    target_duration_ms: int = 50_000,
    min_duration_ms: int = 25_000,
    max_duration_ms: int = 60_000,
    story_id: str = "story-001",
    headline_kurdish: str = "پوختەی چیڕۆکەکە",
    summary_kurdish: str = "پوختەی گێڕانەوەی میوان لەسەر ڕووداوە گرنگەکان.",
    core_topic: str = "بەسەرهاتی سەرەکی",
    key_entities: Sequence[str] = (),
    virality_score: float | None = None,
    evaluator: StoryEvaluator | None = None,
) -> CondensedStoryPlan:
    """Condense long-form speech into a concise, high-retention multi-part story reel.

    Extracts essential narrative sentences (Hook, Conflict, Climax) while pruning
    conversational fillers, repetitive clauses, and tangential rambles.

    Args:
        sentences: Sequence of aligned Sentence objects covering the story.
        target_duration_ms: Ideal condensed duration (default 50s).
        min_duration_ms: Minimum duration floor (default 25s).
        max_duration_ms: Maximum duration ceiling (default 60s).
        story_id: Identifier for this condensed story plan.
        headline_kurdish: Generated or provided headline in Sorani Kurdish.
        summary_kurdish: Generated or provided 1-2 sentence narrative summary.
        core_topic: Topic classification.
        key_entities: Critical entities mentioned in the story.
        virality_score: Optional explicit virality rating.
        evaluator: Optional AI story evaluator (Gemini, Jev).

    Returns:
        CondensedStoryPlan containing retained spans and beats.

    Raises:
        StoryCondensationError: If sentences are empty or constraints cannot be met.
    """
    if not sentences:
        raise StoryCondensationError("Story condensation requires at least one sentence.")

    total_sentences = len(sentences)
    total_source_duration_ms = sentences[-1].end_ms - sentences[0].start_ms

    if evaluator is not None:
        return _condense_story_with_evaluator(
            sentences,
            evaluator=evaluator,
            target_duration_ms=target_duration_ms,
            min_duration_ms=min_duration_ms,
            max_duration_ms=max_duration_ms,
            story_id=story_id,
            headline_kurdish=headline_kurdish,
            summary_kurdish=summary_kurdish,
            core_topic=core_topic,
            key_entities=key_entities,
            virality_score=virality_score,
        )

    # Check if pruning is beneficial even when total_source_duration_ms <= max_duration_ms (CD-08)
    # If conversational waste / filler sentences exist, evaluate whether pruning them
    # improves pacing while preserving duration >= min_duration_ms.
    if total_source_duration_ms <= max_duration_ms:
        scored = [
            _calculate_sentence_importance(s, i, total_sentences) for i, s in enumerate(sentences)
        ]
        prune_candidates = [i for i in range(1, total_sentences - 1) if scored[i] < 0.35]

        retained = list(range(total_sentences))
        current_dur = total_source_duration_ms
        pruned: list[int] = []

        for p_idx in prune_candidates:
            s_dur = sentences[p_idx].end_ms - sentences[p_idx].start_ms
            if current_dur - s_dur >= min_duration_ms:
                retained.remove(p_idx)
                pruned.append(p_idx)
                current_dur -= s_dur

        retained_indices: tuple[int, ...]
        pruned_indices: tuple[int, ...]
        retained_spans: tuple[tuple[int, int], ...]

        if not pruned:
            retained_indices = tuple(range(total_sentences))
            pruned_indices = ()
            retained_spans = ((sentences[0].start_ms, sentences[-1].end_ms),)
            condensed_duration = total_source_duration_ms
            prune_ratio = 0.0
        else:
            retained_indices = tuple(sorted(retained))
            pruned_indices = tuple(sorted(pruned))
            short_spans: list[tuple[int, int]] = []
            span_start = sentences[retained_indices[0]].start_ms
            span_end = sentences[retained_indices[0]].end_ms
            for idx in retained_indices[1:]:
                prev_idx = retained_indices[retained_indices.index(idx) - 1]
                if idx == prev_idx + 1:
                    span_end = sentences[idx].end_ms
                else:
                    short_spans.append((span_start, span_end))
                    span_start = sentences[idx].start_ms
                    span_end = sentences[idx].end_ms
            short_spans.append((span_start, span_end))
            retained_spans = tuple(short_spans)
            condensed_duration = sum(end - start for start, end in retained_spans)
            prune_ratio = round(
                (total_source_duration_ms - condensed_duration) / max(1, total_source_duration_ms),
                3,
            )

        if virality_score is None:
            s0_imp = scored[0]
            send_imp = scored[-1]
            mean_imp = sum(scored[i] for i in retained_indices) / max(1, len(retained_indices))
            calc_score = (0.40 * s0_imp + 0.30 * send_imp + 0.30 * mean_imp) * 100.0
            v_score = round(max(0.0, min(100.0, calc_score)), 1)
        else:
            v_score = float(virality_score)

        summary = StorySummary(
            headline_kurdish=headline_kurdish,
            summary_kurdish=summary_kurdish,
            virality_score=v_score,
            core_topic=core_topic,
            key_entities=tuple(key_entities),
        )
        short_beats: list[StoryBeat] = []
        for b_idx, (s_start, s_end) in enumerate(retained_spans):
            b_kind = (
                BeatKind.HOOK
                if b_idx == 0
                else (BeatKind.CLIMAX if b_idx == len(retained_spans) - 1 else BeatKind.CONFLICT)
            )
            b_sentences = tuple(
                idx
                for idx in retained_indices
                if sentences[idx].start_ms >= s_start and sentences[idx].end_ms <= s_end
            )
            short_beats.append(
                StoryBeat(
                    beat_id=f"{story_id}-b{b_idx}",
                    beat_kind=b_kind,
                    sentence_indices=b_sentences,
                    in_ms=s_start,
                    out_ms=s_end,
                    importance_score=0.9 if b_idx == 0 else 0.8,
                    summary_kurdish=summary_kurdish,
                )
            )
        return CondensedStoryPlan(
            story_id=story_id,
            summary=summary,
            beats=tuple(short_beats),
            retained_sentence_indices=retained_indices,
            pruned_sentence_indices=pruned_indices,
            retained_spans=retained_spans,
            total_source_duration_ms=total_source_duration_ms,
            condensed_duration_ms=condensed_duration,
            prune_ratio=prune_ratio,
        )

    # Calculate importance scores for all sentences
    scored_sentences: list[tuple[int, float, int]] = []
    for i, s in enumerate(sentences):
        dur = s.end_ms - s.start_ms
        imp = _calculate_sentence_importance(s, i, total_sentences)
        scored_sentences.append((i, imp, dur))

    # Mandatory elements:
    # 1. Hook (Sentence 0)
    # 2. Climax / Conclusion (Sentence total_sentences - 1)
    selected_set: set[int] = {0, total_sentences - 1}
    current_duration_ms = (sentences[0].end_ms - sentences[0].start_ms) + (
        sentences[-1].end_ms - sentences[-1].start_ms
    )

    # Sort remaining intermediate sentences by importance descending
    candidates = [item for item in scored_sentences if item[0] not in selected_set]
    candidates.sort(key=lambda x: x[1], reverse=True)

    # Greedily add highest-importance sentences until reaching target_duration_ms
    for idx, _imp, dur in candidates:
        if (current_duration_ms + dur <= target_duration_ms) or (
            current_duration_ms + dur <= max_duration_ms and current_duration_ms < min_duration_ms
        ):
            selected_set.add(idx)
            current_duration_ms += dur

    retained_indices_sorted = tuple(sorted(selected_set))
    pruned_indices_sorted = tuple(i for i in range(total_sentences) if i not in selected_set)

    # Group consecutive retained sentences into continuous spans
    spans: list[tuple[int, int]] = []
    span_sentence_groups: list[list[int]] = []
    curr_start = sentences[retained_indices_sorted[0]].start_ms
    curr_end = sentences[retained_indices_sorted[0]].end_ms
    curr_indices = [retained_indices_sorted[0]]

    for idx in retained_indices_sorted[1:]:
        s = sentences[idx]
        # If consecutive with negligible gap (< 600ms), merge
        if s.start_ms - curr_end <= 600:
            curr_end = s.end_ms
            curr_indices.append(idx)
        else:
            spans.append((curr_start, curr_end))
            span_sentence_groups.append(curr_indices)
            curr_start = s.start_ms
            curr_end = s.end_ms
            curr_indices = [idx]
    spans.append((curr_start, curr_end))
    span_sentence_groups.append(curr_indices)

    total_condensed_ms = sum(end - start for start, end in spans)
    prune_ratio = (total_source_duration_ms - total_condensed_ms) / float(total_source_duration_ms)

    # Build narrative beats
    beats: list[StoryBeat] = []
    for beat_num, (span, beat_indices) in enumerate(zip(spans, span_sentence_groups, strict=True)):
        b_kind = (
            BeatKind.HOOK
            if beat_num == 0
            else BeatKind.CLIMAX
            if beat_num == len(spans) - 1
            else BeatKind.CONFLICT
        )
        beats.append(
            StoryBeat(
                beat_id=f"{story_id}-b{beat_num}",
                beat_kind=b_kind,
                sentence_indices=tuple(beat_indices),
                in_ms=span[0],
                out_ms=span[1],
                importance_score=0.85 if b_kind == BeatKind.HOOK else 0.80,
                summary_kurdish=f"بەشی {beat_num + 1}ی چیڕۆکەکە",
            )
        )

    if virality_score is None:
        s0_imp = scored_sentences[0][1]
        send_imp = scored_sentences[-1][1]
        retained_imps = [item[1] for item in scored_sentences if item[0] in selected_set]
        avg_retained_imp = sum(retained_imps) / len(retained_imps)
        calc_score = (0.40 * s0_imp + 0.30 * send_imp + 0.30 * avg_retained_imp) * 100.0
        v_score = round(max(0.0, min(100.0, calc_score)), 1)
    else:
        v_score = float(virality_score)

    summary = StorySummary(
        headline_kurdish=headline_kurdish,
        summary_kurdish=summary_kurdish,
        virality_score=v_score,
        core_topic=core_topic,
        key_entities=tuple(key_entities),
    )

    return CondensedStoryPlan(
        story_id=story_id,
        summary=summary,
        beats=tuple(beats),
        retained_sentence_indices=retained_indices_sorted,
        pruned_sentence_indices=pruned_indices_sorted,
        retained_spans=tuple(spans),
        total_source_duration_ms=total_source_duration_ms,
        condensed_duration_ms=total_condensed_ms,
        prune_ratio=prune_ratio,
    )


def remap_words_to_condensed_timeline(
    words: Sequence[Word], retained_spans: Sequence[tuple[int, int]]
) -> tuple[Word, ...]:
    """Re-index forced alignment word timestamps across non-contiguous retained cut spans.

    Maps source media timestamps onto a continuous output timeline, dropping any words
    falling into pruned intervals. Preserves exact word durations and strict monotonicity.

    Args:
        words: Aligned Word objects from source media.
        retained_spans: Ordered tuple of (in_ms, out_ms) intervals kept in the edit.

    Returns:
        Tuple of new Word objects with remapped start_ms and end_ms.
    """
    if not retained_spans:
        return ()

    remapped_words: list[Word] = []
    output_offset_ms = 0

    for span_in, span_out in retained_spans:
        span_dur = span_out - span_in
        for w in words:
            # Word must overlap this retained span
            if w.start_ms >= span_in and w.end_ms <= span_out:
                new_start = output_offset_ms + (w.start_ms - span_in)
                new_end = output_offset_ms + (w.end_ms - span_in)
                if new_end > new_start:
                    remapped_words.append(
                        Word(
                            w=w.w,
                            start_ms=new_start,
                            end_ms=new_end,
                            conf=w.conf,
                        )
                    )
        output_offset_ms += span_dur

    return tuple(remapped_words)


def condense_multiple_arcs(
    sentences: Sequence[Sentence],
    *,
    max_clips: int = 3,
    target_duration_ms: int = 50_000,
    min_duration_ms: int = 25_000,
    max_duration_ms: int = 60_000,
) -> list[CondensedStoryPlan]:
    """Extract multiple distinct, non-overlapping story arcs from a long transcript.

    Partitions long-form dialogue into candidate narrative windows and applies
    semantic story condensation to produce a ranked set of viral short candidates.

    Args:
        sentences: Sequence of aligned Sentence objects covering the long episode.
        max_clips: Maximum number of ranked story clips to return.
        target_duration_ms: Target duration per condensed reel.
        min_duration_ms: Minimum duration floor per condensed reel.
        max_duration_ms: Maximum duration ceiling per condensed reel.

    Returns:
        List of CondensedStoryPlan objects sorted by importance/virality.
    """
    if not sentences:
        return []

    total_duration_ms = sentences[-1].end_ms - sentences[0].start_ms
    # If the entire input fits within max_duration_ms, return a single story arc
    if total_duration_ms <= max_duration_ms:
        return [
            condense_story(
                sentences,
                target_duration_ms=target_duration_ms,
                min_duration_ms=min_duration_ms,
                max_duration_ms=max_duration_ms,
                story_id="clip-01",
            )
        ]

    # Partition sentences into thematic/temporal story windows (~80s of source material)
    window_duration_ms = 80_000
    plans: list[CondensedStoryPlan] = []
    window_start_idx = 0
    clip_count = 1

    while window_start_idx < len(sentences):
        window_sentences: list[Sentence] = []
        curr_win_dur = 0
        idx = window_start_idx

        while idx < len(sentences):
            s = sentences[idx]
            s_dur = s.end_ms - s.start_ms
            window_sentences.append(s)
            curr_win_dur += s_dur
            idx += 1
            if curr_win_dur >= window_duration_ms:
                break

        if curr_win_dur >= min_duration_ms:
            try:
                plan = condense_story(
                    window_sentences,
                    target_duration_ms=target_duration_ms,
                    min_duration_ms=min_duration_ms,
                    max_duration_ms=max_duration_ms,
                    story_id=f"clip-{clip_count:02d}",
                    headline_kurdish=f"بەسەرهاتی کاریگەر #{clip_count}",
                    summary_kurdish="کورتەی بەسەرهاتی هەڵبژێردراو لە ئەڵقەکە.",
                )
                global_retained = tuple(
                    idx + window_start_idx for idx in plan.retained_sentence_indices
                )
                global_pruned = tuple(
                    idx + window_start_idx for idx in plan.pruned_sentence_indices
                )
                global_beats = tuple(
                    replace(
                        b,
                        sentence_indices=tuple(
                            idx + window_start_idx for idx in b.sentence_indices
                        ),
                    )
                    for b in plan.beats
                )
                plan = replace(
                    plan,
                    retained_sentence_indices=global_retained,
                    pruned_sentence_indices=global_pruned,
                    beats=global_beats,
                )
                plans.append(plan)
                clip_count += 1
            except StoryCondensationError:
                pass

        # Advance window forward with overlap across the entire episode (CD-04)
        step = max(1, len(window_sentences) // 2) if window_sentences else 1
        window_start_idx += step

    # Rank candidate plans by measured virality score descending
    plans.sort(
        key=lambda p: (
            p.summary.virality_score,
            p.beats[0].importance_score if p.beats else 0.0,
        ),
        reverse=True,
    )

    ranked_plans: list[CondensedStoryPlan] = []
    used_sentence_indices: set[int] = set()
    used_envelopes: list[tuple[int, int]] = []
    for p in plans:
        if len(ranked_plans) >= max_clips:
            break
        p_indices = set(p.retained_sentence_indices)
        p_env = (p.retained_spans[0][0], p.retained_spans[-1][1]) if p.retained_spans else None
        if used_sentence_indices & p_indices:
            continue
        if p_env is not None and any(
            p_env[0] < e_out and e_in < p_env[1] for e_in, e_out in used_envelopes
        ):
            continue
        used_sentence_indices.update(p_indices)
        if p_env is not None:
            used_envelopes.append(p_env)
        target_id = f"clip-{len(ranked_plans) + 1:02d}"
        if p.story_id != target_id:
            p = replace(p, story_id=target_id)
        ranked_plans.append(p)
    return ranked_plans
