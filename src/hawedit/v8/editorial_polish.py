"""HawEdit V15 Contextual LLM Sorani Kurdish Editorial Polish & Visual Cue Synthesis.

Runs a single fast structured-JSON pass over an assembled reel transcript (80–150 words)
using the configured local LLM (LM Studio / OpenAI-compatible) or Gemini backend to produce:
1. A scroll-stopping, grammatically complete 3–6 word Sorani Kurdish ``hook_title_ckb``.
2. 1–2 grammatically complete Sorani ``insight_cards`` (never truncating on an ezafe modifier).
3. Conservative 1:1 Sorani ASR orthography ``word_repairs`` (never altering word count or timing).
4. 2–3 concrete English cinematic ``visual_cues`` timed near jump cuts for commercial-safe B-roll.

Strict fail-stop policy: refuses malformed/empty responses loudly; never silently fabricates
text when the selected backend is unreachable.
"""

from __future__ import annotations

import base64
import json
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from hawedit.credentials import GEMINI_API_KEY, read_credential
from hawedit.gemini import API_ROOT, extract_response_text
from hawedit.http_transport import (
    TRANSIENT_HTTP_STATUSES,
    call_with_transient_retry,
    is_transient_transport_error,
    validate_local_endpoint_url,
    validate_model_id,
)
from hawedit.transcripts import Word
from hawedit.v8.ckb_lexicon import CKB_WEAK_EDGE_WORDS
from hawedit.v8.director import (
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
from hawedit.v8.schema import VisualInterrupt, WordRepair, WordRepairOp
from hawedit.v8.story_editor import VisualCue

__all__ = [
    "COHERENCE_AUDIT_SCHEMA",
    "EDITORIAL_POLISH_CLEAN_SCHEMA",
    "EDITORIAL_POLISH_SCHEMA",
    "EditorialPolishError",
    "EditorialPolishResult",
    "audit_sorani_coherence_ckb",
    "detect_kurdish_asr_suspects",
    "has_unclosed_sorani_ezafe",
    "is_echo_or_weak_hook",
    "is_hallucinated_fused_echo_repair",
    "is_stronger_hook",
    "polish_clip_editorial_ckb",
    "repair_kurdish_spoken_numbers_and_compounds",
    "repair_kurdish_spoken_years",
    "should_keep_semantic_hook",
]

MAX_POLISH_RESPONSE_BYTES: Final[int] = 1 * 1024 * 1024
_RETRYABLE_GEMINI_STATUSES: Final[frozenset[int]] = TRANSIENT_HTTP_STATUSES | {0}
_KURDISH_SCRIPT_RE: Final[re.Pattern[str]] = re.compile(r"[\u0600-\u06FF\u0750-\u077F]")
_LATIN_SCRIPT_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z]")
_STRIP_EDGE: Final[str] = ".,،!؟?؛;:\"'«»()[] "
_UNSUPPORTED_DECORATIVE_CHARS: Final[str] = "\u2713\u2714"
_UNCLOSED_EZAFE_SUFFIXES: Final[tuple[str, ...]] = ("ییەکی", "یەکی", "ێکی", "ەکی")
_BAD_HOOK_ENDINGS: Final[frozenset[str]] = CKB_WEAK_EDGE_WORDS | frozenset(
    {"بۆ", "لە", "بە", "کە", "و", "یا", "یان", "ئەو", "ئەم", "ئەوەی", "یەکەم"}
)

Transport = Callable[[str, bytes | None, Mapping[str, str]], tuple[int, bytes]]


class EditorialPolishError(RuntimeError):
    """Raised when LLM editorial polish fails or returns invalid structured output."""


@dataclass(frozen=True, slots=True)
class EditorialPolishResult:
    """Validated Sorani editorial polish outputs for one assembled reel."""

    hook_title_ckb: str
    word_repairs: tuple[WordRepair, ...]
    insight_interrupts: tuple[VisualInterrupt, ...]
    visual_cues: tuple[VisualCue, ...]
    hook_synthesized: bool = False


EDITORIAL_POLISH_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "hook_title_ckb": {"type": "string"},
        "word_repairs": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "word_index": {"type": "integer"},
                    "end_word_index": {"type": "integer", "nullable": True},
                    "op": {"type": "string", "enum": ["replace", "merge", "split", "delete"]},
                    "original": {"type": "string"},
                    "repaired": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["word_index", "original", "repaired", "reason"],
            },
        },
        "insight_cards": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "anchor_word_idx": {"type": "integer"},
                    "card_type": {"type": "string"},
                    "kicker_ckb": {"type": "string"},
                    "headline_ckb": {"type": "string"},
                    "stat_hero": {"type": "string"},
                    "bullets_ckb": {"type": "array", "items": {"type": "string"}},
                },
                "required": [
                    "anchor_word_idx",
                    "card_type",
                    "kicker_ckb",
                    "headline_ckb",
                    "stat_hero",
                    "bullets_ckb",
                ],
            },
        },
        "visual_cues": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "anchor_word_idx": {"type": "integer"},
                    "query_en": {"type": "string"},
                    "layout": {"type": "string"},
                    "duration_ms": {"type": "integer"},
                },
                "required": ["anchor_word_idx", "query_en", "layout", "duration_ms"],
            },
        },
    },
    "required": ["hook_title_ckb", "word_repairs", "insight_cards", "visual_cues"],
}

EDITORIAL_POLISH_CLEAN_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "hook_title_ckb": {"type": "string"},
        "word_repairs": EDITORIAL_POLISH_SCHEMA["properties"]["word_repairs"],
    },
    "required": ["hook_title_ckb", "word_repairs"],
}

_POLISH_CLEAN_SYSTEM_PROMPT: Final[str] = (
    "You are a Top-1% Native Central Kurdish (Sorani, Arabic script) Copy-Editor & Viral Editor.\n"
    "You receive a short reel's numbered words `[idx] word`.\n"
    "Return ONE strict JSON object with ONLY 2 fields:\n"
    "1. `hook_title_ckb`: A scroll-stopping, bold, GRAMMATICALLY COMPLETE 3 to 6 word Sorani "
    "Kurdish title (<= 46 chars) capturing THIS clip's specific conflict, question, or core claim. "
    "Write ONE clean Sorani clause (never glue two separate spoken sentences together). Use "
    "authentic Sorani spelling and ezafe (ڕ، ڵ، ڤ، ێ، ۆ). NEVER echo the clip's opening words "
    "verbatim, NEVER start with conversational filler (`من مەبەستم`, `واتە`, `یانی`), NEVER "
    "output a generic 1-2 word topic label, and NEVER end on a dangling preposition or unclosed "
    "ezafe.\n"
    "2. `word_repairs`: 0 to 10 precise Sorani ASR spelling/loanword fixes for unmistakable "
    "speech-recognition corruptions (NEVER alter numeric tokens or valid colloquial Sorani like "
    "`ئەکا`, `ئەڵێم`, `یەعنی`, `هەنێ`). Supported `op` values (default `'replace'`):\n"
    "   - `'replace'`: 1:1 spelling/loanword fix (e.g. `مەستشانەی`->`مەسجانەی`, `جەگای`->`جێگای`, "
    "`دڵخۆشیە`->`دڵخۆشییە`, `ڕیستیک`->`ڕیستریکت`, `مۆدەڵە`->`مۆدێلە`).\n"
    "   - `'merge'` (with `end_word_index`): join 2-3 ASR-split pieces of ONE spoken word into "
    "one word (e.g. `کاڵکوڵەی`+`شنی`->`کاڵکوڵەیشنی`, `باخ`+`لاوەیە`->`پاقلاوەیە`, "
    "`پاراستا`+`مۆڵ`->`پەراسێتەمۆڵ`, `سەیدە`+`لە`+`1`->`سەیدەلییەک`, `خۆی`+`گیان`->`خۆیان`; "
    "`original` = space-separated source tokens).\n"
    "   - `'split'`: separate ONE ASR-glued token into 2-3 clean Sorani words (e.g. "
    "`دابەشیەکەین` -> `دابەشی ئەکەین`, `تێئەگەی` -> `تێ ئەگەی`).\n"
    "   - `'delete'` (`repaired` = `''`): remove ONLY an adjacent duplicate spoken stutter "
    "(e.g. second `ماددە` in `ماددە ماددە`). Pay special attention to `[idx*SUSPECT:...]` tags!\n"
    "NEVER output checkmark symbols, emojis, or line breaks in any string field.\n"
    "Respond with strict JSON ONLY."
)

_POLISH_SYSTEM_PROMPT: Final[str] = (
    "You are a Top-1% Native Central Kurdish (Sorani, Arabic script) Short-Form Viral Editor.\n"
    "You receive a short reel's numbered words `[idx] word` and its cut timestamps.\n"
    "Return ONE strict JSON object with 4 fields:\n"
    "1. `hook_title_ckb`: A scroll-stopping, bold, GRAMMATICALLY COMPLETE 3 to 6 word Sorani "
    "Kurdish title (<= 46 chars) capturing THIS clip's specific conflict, question, or core claim. "
    "Write ONE clean, cohesive Sorani clause (never glue two separate spoken sentences together). "
    "Use authentic native Sorani spelling and ezafe (ڕ، ڵ، ڤ، ێ، ۆ). NEVER echo the clip's "
    "opening words verbatim, NEVER start with conversational filler (`من مەبەستم`, `واتە`, "
    "`یانی`), NEVER output a generic 1-2 word topic label, and NEVER end on a dangling "
    "preposition or unclosed ezafe.\n"
    "2. `word_repairs`: 0 to 8 precise Sorani ASR fixes (`op`: `'replace'`, `'merge'` with "
    "`end_word_index` for split words like `باخ`+`لاوەیە`->`پاقلاوەیە`, "
    "`پاراستا`+`مۆڵ`->`پەراسێتەمۆڵ`, `سەیدە`+`لە`+`1`->`سەیدەلییەک`, `'split'` for glued "
    "words like `دابەشیەکەین`->`دابەشی ئەکەین`, or `'delete'` with `repaired: ''` ONLY for "
    "duplicate stutters like `ماددە ماددە`). Focus on `[idx*SUSPECT:...]` markers; NEVER invent "
    "facts or rewrite valid colloquial Sorani.\n"
    "3. `insight_cards`: 2 to 3 distinct, high-impact visual motion cards anchored between word 12 "
    "and word N-8, spaced >= 18 words apart, NEVER repeating `hook_title_ckb`:\n"
    "   - `card_type`: pick the BEST visual format for what THIS speaker is saying:\n"
    "     * 'vs' whenever the speaker contrasts two perspectives, cultures, numbers, or choices "
    "(put EXACTLY 2 short 2-3 word Sorani sides in `bullets_ckb`).\n"
    "     * 'checklist' whenever the speaker lists 2-3 concrete capabilities, actions, or steps "
    "(put 2-3 crisp 2-4 word Sorani items in `bullets_ckb`).\n"
    "     * 'timeline' whenever the speaker traces 2-4 chronological years, eras, or sequential "
    "milestones (put 2-4 crisp milestones like `'1969'`, `'2028'`, `'2050'` or short phase labels "
    "in `bullets_ckb`).\n"
    "     * 'stat' ONLY when highlighting ONE real spoken number/percentage/rank (must contain "
    "digits in `stat_hero`).\n"
    "     * 'insight' for a single bold complete 3-5 word Sorani takeaway (`bullets_ckb`: []).\n"
    "   - `kicker_ckb`: short 1-2 word Sorani badge label.\n"
    "   - `headline_ckb`: 2 to 5 COMPLETE Sorani words (<= 32 chars). NEVER copy garbled ASR "
    "non-words, filler phrases, or unclosed indefinite ezafe.\n"
    "   - `stat_hero`: compact numeric figure for 'stat' cards, else ''.\n"
    "   - STRICT: Every item in `bullets_ckb` MUST be 2 to 4 words (<= 26 chars, NEVER a full "
    "sentence!).\n"
    "4. `visual_cues`: 3 to 4 ORIGINAL, specific English visual B-roll descriptions (3-5 words) "
    "depicting concrete scenes or objects directly mentioned in THIS transcript (and responsive "
    "to on-screen visual context when provided), with `layout` = 'broll_pip' or 'broll_fullscreen' "
    "and `duration_ms` = 2400..3200.\n"
    "NEVER output checkmark symbols, emojis, or line breaks in any string field.\n"
    "Respond with strict JSON ONLY."
)


_DIGIT_RE: Final[re.Pattern[str]] = re.compile(r"[0-9\u0660-\u0669\u06F0-\u06F9]")
_ASCII_DIGIT_RE: Final[re.Pattern[str]] = re.compile(r"[0-9]")
_EASTERN_DIGIT_RE: Final[re.Pattern[str]] = re.compile(r"[\u0660-\u0669\u06F0-\u06F9]")
_INSIGHT_FILLER_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "با",
        "بڵێین",
        "بڵێم",
        "یانی",
        "یەعنی",
        "وەڵا",
        "وەڵڵا",
        "ئینجا",
        "ئاخر",
        "ئێستا",
        "ئەوەیە",
        "شناوە",
        "شناوەکەن",
        "بات",
        "باتەوە",
    }
)


_BAD_CARD_START_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "لەسەر",
        "لە",
        "بە",
        "بۆ",
        "بەسەر",
        "لەناو",
        "لەگەڵ",
        "بۆیە",
        "چونکە",
        "کە",
        "و",
        "یا",
        "یان",
        "دەکەن",
        "ئەکەن",
        "دەکات",
        "ئەکات",
        "دەبێت",
        "بکەن",
        "پێویستە",
    }
)
_INCOMPLETE_DIRECTIONAL_VERBS: Final[frozenset[str]] = frozenset(
    {"بچێتە", "بکاتە", "بهێنێتە", "بڕواتە", "دەچێتە", "ئەچێتە", "ئەیاتە", "دەداتە", "دەیاتە"}
)
_CLEAN_CARD_KICKERS: Final[frozenset[str]] = frozenset(
    {
        "خاڵی سەرەکی",
        "ئاماری گرنگ",
        "ئامار",
        "هۆکار",
        "هۆکاری سەرەکی",
        "چارەسەر",
        "مەترسی",
        "نهێنی",
        "ژمارە",
        "تایبەت",
        "ئاگاداری",
        "ئاگاداری گرنگ",
        "داهاتوو",
        "تواناکان",
        "بەراورد",
        "بۆچی گرنگە",
        "پوختە",
        "هەنگاوەکان",
        "جیاوازی",
        "خاڵە گرنگەکان",
        "ڕێڕەوی کات",
        "ڕاستی",
        "ڕاستی گرنگ",
        "دەرەنجام",
        "ئەنجام",
        "پێشبینی",
        "ئامۆژگاری",
        "کاریگەری",
        "پرسیار",
        "وەڵام",
        "مێژوو",
        "گۆڕانکاری",
        "داهێنان",
    }
)
_BANNED_GENERIC_KICKERS_CKB: Final[frozenset[str]] = frozenset({"تێبینی گرنگ"})
_CKB_INTERROGATIVE_TOKENS: Final[frozenset[str]] = frozenset({"چۆن", "بۆچی", "کێ", "کام", "ئایا"})
_EN_INTERROGATIVE_TOKENS: Final[frozenset[str]] = frozenset({"why", "how", "what", "who", "which"})
_AR_INTERROGATIVE_TOKENS: Final[frozenset[str]] = frozenset({"لماذا", "كيف", "هل", "من", "أي"})


def _normalize_mixed_digits(text: str) -> str:
    """Normalize Eastern/Persian digits -> ASCII only when both numeral scripts are mixed."""
    if _ASCII_DIGIT_RE.search(text) is not None and _EASTERN_DIGIT_RE.search(text) is not None:
        return text.translate(_ARABIC_TO_ASCII_DIGITS).replace("٪", "%")
    return text


def _clean_single_line(
    value: object,
    *,
    strip_edge: str = "",
    strip_wire_delims: bool = False,
    normalize_digits: bool = False,
) -> str:
    """Collapse newlines/whitespace, strip uncovered checkmarks, and unify mixed numeral scripts."""
    raw = str(value or "")
    for ch in _UNSUPPORTED_DECORATIVE_CHARS:
        raw = raw.replace(ch, "")
    if normalize_digits:
        raw = _normalize_mixed_digits(raw)
    if strip_wire_delims:
        raw = raw.replace(";;", " ").replace("|", " ")
    collapsed = " ".join(raw.split())
    return collapsed.strip(strip_edge) if strip_edge else collapsed


def _has_target_script(text: str, *, require_arabic_script: bool) -> bool:
    if require_arabic_script:
        return _KURDISH_SCRIPT_RE.search(text) is not None
    return _LATIN_SCRIPT_RE.search(text) is not None


def _normalize_card_kicker(
    kicker: str,
    card_type: str,
    garbled_originals: set[str],
    *,
    language: str = "ckb",
) -> str:
    """Guarantee a clean badge kicker in the target language (never a garbled ASR word)."""
    if language == "en":
        defaults = {
            "checklist": "Key Steps",
            "vs": "Comparison",
            "timeline": "Timeline",
            "stat": "Key Stat",
        }
        default_fallback = "Key Point"
        require_arabic = False
    elif language == "ar":
        defaults = {
            "checklist": "النقاط الأساسية",
            "vs": "مقارنة",
            "timeline": "التسلسل الزمني",
            "stat": "إحصائية مهمة",
        }
        default_fallback = "نقطة رئيسية"
        require_arabic = True
    else:
        defaults = {
            "checklist": "تواناکان",
            "vs": "بەراورد",
            "timeline": "ڕێڕەوی کات",
            "stat": "ئاماری گرنگ",
        }
        default_fallback = "خاڵی سەرەکی"
        require_arabic = True
    clean = _clean_single_line(
        kicker, strip_edge='"«» ', strip_wire_delims=True, normalize_digits=True
    )
    toks = [t.strip(_STRIP_EDGE) for t in clean.split() if t.strip(_STRIP_EDGE)]
    is_clean_ckb_phrase = (
        language == "ckb"
        and 2 <= len(toks) <= 3
        and not has_unclosed_sorani_ezafe(clean)
        and toks[0] not in _BAD_CARD_START_TOKENS
        and not (set(toks) & _INSIGHT_FILLER_TOKENS)
    )
    if (
        clean
        and clean not in _BANNED_GENERIC_KICKERS_CKB
        and _has_target_script(clean, require_arabic_script=require_arabic)
        and not _contains_broken_asr_token(clean, garbled_originals)
        and (
            (language == "ckb" and (clean in _CLEAN_CARD_KICKERS or is_clean_ckb_phrase))
            or (language != "ckb" and 1 <= len(toks) <= 3)
        )
    ):
        return clean[:24]
    return defaults.get(card_type, default_fallback)


def _is_clean_card_bullet(
    text: str,
    garbled_originals: set[str],
    *,
    require_arabic_script: bool = True,
    language: str = "ckb",
) -> bool:
    """Require complete 2..4 word phrases for checklist/VS cards (zero fragments)."""
    toks = [t.strip(_STRIP_EDGE) for t in text.split() if t.strip(_STRIP_EDGE)]
    if not (2 <= len(toks) <= 4) or len(text) > 30:
        return False
    if not _has_target_script(text, require_arabic_script=require_arabic_script):
        return False
    if _contains_broken_asr_token(text, garbled_originals):
        return False
    if language != "ckb":
        profile = get_language_profile(language)
        tail_key = toks[-1].lower() if not profile.is_rtl else toks[-1]
        return tail_key not in profile.dangling_conjunctions
    if toks[0] in _BAD_CARD_START_TOKENS or toks[-1] in _INCOMPLETE_DIRECTIONAL_VERBS:
        return False
    if has_unclosed_sorani_ezafe(text):
        return False
    return not (set(toks) & _INSIGHT_FILLER_TOKENS)


def has_unclosed_sorani_ezafe(phrase: str) -> bool:
    """Return True when ``phrase`` ends on an unclosed Sorani indefinite ezafe or particle."""
    tokens = [t.strip(_STRIP_EDGE) for t in phrase.strip().split() if t.strip(_STRIP_EDGE)]
    if not tokens:
        return True
    last = tokens[-1]
    if last in _BAD_HOOK_ENDINGS:
        return True
    return any(last.endswith(suf) and len(last) > len(suf) + 1 for suf in _UNCLOSED_EZAFE_SUFFIXES)


def _default_transport(timeout_s: float) -> Transport:
    from hawedit.v8._llm_http import make_bytes_http_transport

    return make_bytes_http_transport(
        timeout_s,
        max_response_bytes=MAX_POLISH_RESPONSE_BYTES,
        error_cls=EditorialPolishError,
        label="Polish",
        max_error_bytes=65_536,
        raise_on_network_error=True,
    )


def _call_polish_llm(
    user_prompt: str,
    *,
    backend: Literal["local-omni", "gemini"],
    model_id: str | None,
    base_url: str | None,
    transport: Transport | None,
    system_prompt: str = _POLISH_SYSTEM_PROMPT,
    schema: Mapping[str, Any] = EDITORIAL_POLISH_SCHEMA,
    max_tokens: int = 1600,
    audio_wav: Path | None = None,
    local_modality: str | None = None,
    gemini_thinking_budget: int = DEFAULT_GEMINI_THINKING_BUDGET,
) -> dict[str, Any]:
    audio_b64: str | None = None
    if audio_wav is not None:
        if not audio_wav.is_file() or audio_wav.stat().st_size == 0:
            raise EditorialPolishError(
                f"Audio proofreading requested but clip WAV is missing/empty: {audio_wav}"
            )
        if backend == "local-omni" and local_modality != "omni":
            raise EditorialPolishError(
                "--audio-proofread requires an audio-capable backend "
                "(--director gemini or --director local-omni --local-modality omni); "
                "refusing silent text-only fallback"
            )
        audio_b64 = base64.b64encode(audio_wav.read_bytes()).decode("ascii")

    if backend == "gemini":
        key = read_credential(GEMINI_API_KEY)
        if not key:
            raise EditorialPolishError(f"Missing {GEMINI_API_KEY} for Gemini editorial polish")
        tx = transport or _default_transport(
            DEFAULT_GEMINI_TEXT_TIMEOUT_S if audio_b64 is None else DEFAULT_GEMINI_TIMEOUT_S
        )
        try:
            mid = validate_model_id(model_id or DEFAULT_GEMINI_FAST_MODEL, label="model_id")
        except ValueError as exc:
            raise EditorialPolishError(str(exc)) from exc
        url = f"{API_ROOT}/models/{mid}:generateContent"
        gen_cfg: dict[str, Any] = {
            "temperature": 0.2,
            "responseMimeType": "application/json",
            "responseSchema": schema,
        }
        thinking_cfg = _gemini_thinking_config(mid, gemini_thinking_budget)
        if thinking_cfg is not None:
            gen_cfg["thinkingConfig"] = thinking_cfg
        # Do not clamp Gemini maxOutputTokens: thinking models spend that budget on internal
        # reasoning tokens first and truncate JSON mid-object at 512 tokens.
        parts: list[dict[str, Any]] = [{"text": user_prompt}]
        if audio_b64 is not None:
            parts.append({"inlineData": {"mimeType": "audio/wav", "data": audio_b64}})
        body = json.dumps(
            {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": parts}],
                "generationConfig": gen_cfg,
            },
            ensure_ascii=False,
        ).encode("utf-8")

        def _is_retryable_polish_exc(exc: Exception) -> bool:
            if is_transient_transport_error(exc):
                return True
            return (
                isinstance(exc, EditorialPolishError)
                and exc.__cause__ is not None
                and is_transient_transport_error(exc.__cause__)
            )

        try:
            status, raw = call_with_transient_retry(
                lambda: tx(url, body, {"x-goog-api-key": key}),
                is_retryable_result=lambda res: res[0] in _RETRYABLE_GEMINI_STATUSES,
                is_retryable_exc=_is_retryable_polish_exc,
                sleep_fn=(lambda _s: None) if transport is not None else time.sleep,
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise EditorialPolishError(f"Transport error calling {url}: {exc}") from exc
        if status != 200:
            detail = raw.decode("utf-8", errors="replace")[:300]
            raise EditorialPolishError(f"Gemini polish failed (HTTP {status}): {detail}")
        try:
            text = extract_response_text(raw.decode("utf-8"))
            parsed = json.loads(_strip_json_wrappers(text))
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise EditorialPolishError(f"Malformed Gemini polish JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise EditorialPolishError("Gemini polish returned non-object JSON")
        return parsed

    raw_url = (
        base_url.strip()
        if base_url and base_url.strip()
        else (os.environ.get(OMNI_URL_ENV, "").strip() or DEFAULT_OMNI_URL)
    )
    try:
        resolved_url = validate_local_endpoint_url(raw_url, label="EditorialPolish")
    except ValueError as exc:
        raise EditorialPolishError(str(exc)) from exc
    tx = transport or _default_transport(DEFAULT_OMNI_TIMEOUT_S)
    resolved_model = (
        model_id if model_id is not None else os.environ.get(OMNI_MODEL_ENV, "")
    ).strip()
    if not resolved_model:
        m_status, m_raw = tx(f"{resolved_url}/models", None, {})
        if m_status != 200:
            raise EditorialPolishError(
                f"Local LLM unavailable at {resolved_url}/models (HTTP {m_status})"
            )
        try:
            m_doc = json.loads(m_raw.decode("utf-8", errors="replace"))
            raw_models = m_doc.get("data") if isinstance(m_doc, Mapping) else None
            resolved_model = select_local_chat_model(raw_models, endpoint=f"{resolved_url}/models")
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise EditorialPolishError(
                f"Failed to select local chat model from {resolved_url}/models: {exc}"
            ) from exc
    strict_schema = _openai_strict_schema(schema)
    user_content: str | list[dict[str, Any]] = (
        [
            {"type": "text", "text": user_prompt},
            {"type": "input_audio", "input_audio": {"data": audio_b64, "format": "wav"}},
        ]
        if audio_b64 is not None
        else user_prompt
    )
    body = json.dumps(
        {
            "model": resolved_model,
            "temperature": 0.0,
            "max_tokens": max_tokens,
            "reasoning_effort": "none",
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "hawedit_editorial_polish",
                    "strict": True,
                    "schema": strict_schema,
                },
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")
    status, raw = tx(f"{resolved_url}/chat/completions", body, {})
    if status != 200:
        detail = raw.decode("utf-8", errors="replace")[:300]
        raise EditorialPolishError(f"Local editorial polish failed (HTTP {status}): {detail}")
    try:
        doc = json.loads(raw.decode("utf-8"))
        content = doc["choices"][0]["message"]["content"]
        parsed = json.loads(_strip_json_wrappers(str(content)))
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise EditorialPolishError(f"Malformed local editorial polish JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise EditorialPolishError("Local editorial polish returned non-object JSON")
    return parsed


_EMPHATIC_DOUBLES: Final[frozenset[str]] = frozenset(
    {"زۆر", "وردە", "کەم", "جار", "بەڵێ", "بەڵی", "نەخێر", "نا", "هێواش", "خێرا", "جیا"}
)
_SPLIT_SUFFIX_FRAGMENTS: Final[frozenset[str]] = frozenset(
    {
        "شنی",
        "شن",
        "یشن",
        "تین",
        "ینگ",
        "ەرە",
        "ەتی",
        "کەی",
        "ێشن",
        "مێنت",
        "لۆژی",
        "گرافی",
        "تڵ",
        "مۆڵ",
        "لاوەیە",
        "تم",
    }
)
_GLUED_VERBAL_SUBSTRS: Final[tuple[str, ...]] = (
    "یەکەین",
    "یئەکەین",
    "یەکات",
    "یئەکات",
    "یەکەم",
    "یئەکەم",
    "ئەگەی",
    "دەگەی",
    "ئەدەین",
    "ئەدات",
)


_DOUBLED_SORANI_MORPHEMES: Final[tuple[str, ...]] = ("ەکەک", "ێکێک", "انان")


def _edit_distance(source: str, target: str) -> int:
    """Exact Levenshtein character edit distance."""
    if source == target:
        return 0
    if not source:
        return len(target)
    if not target:
        return len(source)
    if len(source) < len(target):
        source, target = target, source
    prev = list(range(len(target) + 1))
    for i, sc in enumerate(source, start=1):
        cur = [i] + [0] * len(target)
        for j, tc in enumerate(target, start=1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (sc != tc))
        prev = cur
    return prev[-1]


def is_hallucinated_fused_echo_repair(
    original: str,
    repaired: str,
    prev_tokens: Sequence[str],
) -> bool:
    """Reject a replace repair that fuses the preceding 2 tokens while sharing <25% similarity."""
    orig_norm = original.strip(_STRIP_EDGE).replace("\u200c", "")
    rep_norm = repaired.strip(_STRIP_EDGE).replace("\u200c", "")
    if not orig_norm or not rep_norm or orig_norm == rep_norm:
        return False
    clean_prev = [
        tok.strip(_STRIP_EDGE).replace("\u200c", "")
        for tok in prev_tokens
        if tok.strip(_STRIP_EDGE).replace("\u200c", "")
    ]
    if len(clean_prev) < 2:
        return False
    fused = f"{clean_prev[-2]}{clean_prev[-1]}"
    if len(fused) < 4:
        return False
    fused_dist = _edit_distance(rep_norm, fused)
    fused_sim = 1.0 - (fused_dist / float(max(len(rep_norm), len(fused))))
    spans_into_second = len(rep_norm) >= len(clean_prev[-2]) + min(2, len(clean_prev[-1]))
    fuses_prev_two = (
        rep_norm == fused
        or (
            len(fused) >= 5
            and (rep_norm.startswith(fused) or (spans_into_second and fused.startswith(rep_norm)))
        )
        or fused_sim >= 0.85
    )
    if not fuses_prev_two:
        return False
    orig_dist = _edit_distance(orig_norm, rep_norm)
    sim_orig = 1.0 - (orig_dist / float(len(orig_norm)))
    sim_max = 1.0 - (orig_dist / float(max(len(orig_norm), len(rep_norm))))
    return sim_orig < 0.25 or sim_max < 0.25


def detect_kurdish_asr_suspects(
    words: Sequence[Word],
    *,
    low_conf_threshold: float = 0.65,
) -> dict[int, tuple[str, ...]]:
    """Scale-adaptive confidence-gated local pre-scanner flagging high-risk Sorani ASR tokens.

    Adapts the Cactus Hybrid escalation pattern natively in pure Python: clean high-confidence
    tokens stay untouched while relatively low-confidence, stuttered, split-loanword, and
    glued-verb spans are flagged for audio-grounded proofread inspection without flooding prompts
    on uncalibrated or lower-scale CTC recordings.
    """
    suspects: dict[int, list[str]] = {}
    if not words:
        return {}

    # Calibrate the low-confidence cutoff against this clip's distribution so pre-fix blank=1
    # transcripts (median ~0.005) and fast Sorani podcasts (median ~0.45) never tag >60% of tokens.
    sorted_confs = sorted(w.conf for w in words)
    n_words = len(sorted_confs)
    clip_med = sorted_confs[n_words // 2]
    p15 = sorted_confs[int(n_words * 0.15)]
    p20 = sorted_confs[int(n_words * 0.20)]
    if clip_med < 0.05:
        eff_low_conf = 0.0
    elif clip_med < low_conf_threshold:
        eff_low_conf = min(low_conf_threshold, 0.45 * clip_med, p15)
    elif (
        n_words >= 12
        and sum(1 for c in sorted_confs if c < low_conf_threshold) / float(n_words) > 0.25
    ):
        eff_low_conf = min(low_conf_threshold, p20)
    else:
        eff_low_conf = low_conf_threshold

    def _add(idx: int, tag: str) -> None:
        bucket = suspects.setdefault(idx, [])
        if tag not in bucket:
            bucket.append(tag)

    for idx, w in enumerate(words):
        tok = w.w.strip(_STRIP_EDGE)
        if not tok:
            continue
        if eff_low_conf > 0.0 and w.conf < eff_low_conf:
            _add(idx, f"low_conf:{w.conf:.2f}")
        if idx > 0:
            prev_tok = words[idx - 1].w.strip(_STRIP_EDGE)
            if tok == prev_tok and tok not in _EMPHATIC_DOUBLES:
                _add(idx, "stutter-delete")
            if tok in _SPLIT_SUFFIX_FRAGMENTS and len(prev_tok) >= 4:
                _add(idx - 1, "merge-candidate")
                _add(idx, "merge-candidate")
        if len(tok) >= 6 and any(
            sub in tok and not tok.startswith(sub) for sub in _GLUED_VERBAL_SUBSTRS
        ):
            _add(idx, "split-candidate")
        if any(sub in tok for sub in _DOUBLED_SORANI_MORPHEMES):
            _add(idx, "doubled-morpheme")
        if tok == "لەدایکە":
            _add(idx, "split-candidate")
    return {k: tuple(v) for k, v in suspects.items()}


def _is_safe_single_word_repair(
    original: str,
    repaired: str,
    *,
    require_arabic_script: bool = True,
    prev_tokens: Sequence[str] = (),
) -> bool:
    """Reject multi-word expansions, wrong-script hallucinations, or wild rewrites."""
    orig = original.strip()
    rep = repaired.strip()
    if not orig or not rep or orig == rep:
        return False
    if any(ch.isspace() for ch in rep):
        return False
    if len(rep) > max(24, len(orig) * 2 + 4):
        return False
    if not _has_target_script(rep, require_arabic_script=require_arabic_script):
        return False
    if prev_tokens and is_hallucinated_fused_echo_repair(orig, rep, prev_tokens):
        return False
    if require_arabic_script:
        # Never strip or rewrite valid Sorani grammatical endings ('ێکی', 'ییە', 'ەکا').
        for suf in ("ێکی", "ییە", "ەکا"):
            if orig.endswith(suf) and not rep.endswith(suf) and rep.startswith(orig[: -len(suf)]):
                return False
    # Never alter numeric tokens.
    return any(ch.isdecimal() for ch in orig) == any(ch.isdecimal() for ch in rep)


_SPOKEN_YEAR_OFFSET_CKB: Final[dict[str, int]] = {
    "دە": 10,
    "بیست": 20,
    "سی": 30,
    "چل": 40,
    "پەنجا": 50,
    "پەنجە": 50,
    "شەست": 60,
    "حەفتا": 70,
    "هەشتا": 80,
    "نەوەد": 90,
}
_FOUR_DIGIT_YEAR_RE: Final[re.Pattern[str]] = re.compile(r"^(?:19|20)\d{2}$")
_ARABIC_TO_ASCII_DIGITS: Final[dict[int, int]] = str.maketrans(
    "٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789"
)


_YEAR_BOUNDARY_PUNCT: Final[tuple[str, ...]] = (
    ".",
    "!",
    "؟",
    "?",
    "؛",
    ";",
    "،",
    ",",
    "۔",
    "…",
)


def repair_kurdish_spoken_years(words: Sequence[Word]) -> tuple[WordRepair, ...]:
    """Deterministically merge spoken Sorani year triples like ``2000 و 30`` -> ``2030``."""
    repairs: list[WordRepair] = []
    i = 0
    n = len(words)
    while i + 2 < n:
        raw0 = words[i].w.rstrip().rstrip("\"'»”’)]")
        raw1 = words[i + 1].w.rstrip().rstrip("\"'»”’)]")
        if raw0.endswith(_YEAR_BOUNDARY_PUNCT) or raw1.endswith(_YEAR_BOUNDARY_PUNCT):
            i += 1
            continue
        t0 = words[i].w.strip(_STRIP_EDGE).translate(_ARABIC_TO_ASCII_DIGITS)
        t1 = words[i + 1].w.strip(_STRIP_EDGE)
        t2_raw = words[i + 2].w.strip(_STRIP_EDGE)
        t2_norm = t2_raw.translate(_ARABIC_TO_ASCII_DIGITS)
        if t0 in ("1900", "2000") and t1 == "و":
            offset: int | None = None
            if t2_norm.isdecimal() and 1 <= int(t2_norm) <= 99:
                offset = int(t2_norm)
            elif t2_raw in _SPOKEN_YEAR_OFFSET_CKB:
                offset = _SPOKEN_YEAR_OFFSET_CKB[t2_raw]
            if offset is not None:
                year_str = str(int(t0) + offset)
                repairs.append(
                    WordRepair(
                        word_index=i,
                        end_word_index=i + 2,
                        op="merge",
                        original=f"{words[i].w} {words[i + 1].w} {words[i + 2].w}",
                        repaired=year_str,
                        reason="deterministic Sorani spoken-year merge (D-424)",
                    )
                )
                i += 3
                continue
        i += 1
    return tuple(repairs)


_SPOKEN_UNITS_CKB: Final[dict[str, int]] = {
    "یەک": 1,
    "دوو": 2,
    "سێ": 3,
    "چوار": 4,
    "پێنج": 5,
    "شەش": 6,
    "حەوت": 7,
    "هەشت": 8,
    "نۆ": 9,
}
_SPOKEN_TEENS_CKB: Final[dict[str, int]] = {
    "یازدە": 11,
    "دوازدە": 12,
    "سێزدە": 13,
    "چواردە": 14,
    "پازدە": 15,
    "شازدە": 16,
    "حەڤدە": 17,
    "هەژدە": 18,
    "نۆزدە": 19,
}
_SPOKEN_HUNDRED_MARKERS: Final[frozenset[str]] = frozenset({"سەد", "سەو", "سەدو", "سەدوو"})
_SPOKEN_NUM_WORDS_ALL: Final[frozenset[str]] = (
    frozenset(_SPOKEN_YEAR_OFFSET_CKB)
    | frozenset(_SPOKEN_UNITS_CKB)
    | frozenset(_SPOKEN_TEENS_CKB)
    | _SPOKEN_HUNDRED_MARKERS
    | frozenset({"هەزار"})
)
_CLEAN_NUMERIC_MERGE_RE: Final[re.Pattern[str]] = re.compile(r"^\d{1,6}(?:\.\d+)?%?$")
_SPLIT_LOANWORD_BIGRAMS_CKB: Final[dict[tuple[str, str], str]] = {
    ("سەپتای", "تڵ"): "سەبتایتڵ",
    ("سەبتای", "تڵ"): "سەبتایتڵ",
    ("پاراستا", "مۆڵ"): "پەراسێتەمۆڵ",
    ("پەراسیتا", "مۆڵ"): "پەراسێتەمۆڵ",
    ("ئاپلیکەی", "شن"): "ئەپلیکەیشن",
    ("ئەپلیکەی", "شن"): "ئەپلیکەیشن",
    ("ئەلگۆری", "تم"): "ئەلگۆریتم",
    ("باخ", "لاوەیە"): "پاقلاوەیە",
    ("باخ", "لاوە"): "پاقلاوە",
    ("تەکنەلۆ", "ژیا"): "تەکنەلۆژیا",
    ("تەکنەلۆ", "جی"): "تەکنەلۆژی",
    ("دەست", "کرد"): "دەستکرد",
    ("دەست", "کردا"): "دەستکردا",
    ("دەست", "کردی"): "دەستکردی",
    ("دەست", "کردەکان"): "دەستکردەکان",
    ("دەست", "کردەکانی"): "دەستکردەکانی",
}


def _parse_sorani_small_int(raw: str) -> int | None:
    norm = raw.translate(_ARABIC_TO_ASCII_DIGITS)
    if norm.isdecimal():
        val = int(norm)
        return val if 1 <= val <= 99 else None
    if raw in _SPOKEN_YEAR_OFFSET_CKB:
        return _SPOKEN_YEAR_OFFSET_CKB[raw]
    if raw in _SPOKEN_TEENS_CKB:
        return _SPOKEN_TEENS_CKB[raw]
    if raw in _SPOKEN_UNITS_CKB:
        return _SPOKEN_UNITS_CKB[raw]
    return None


_SPOKEN_TENS_20_90_CKB: Final[dict[str, int]] = {
    "بیست": 20,
    "سی": 30,
    "چل": 40,
    "پەنجا": 50,
    "شەست": 60,
    "حەفتا": 70,
    "هەشتا": 80,
    "نەوەد": 90,
}


def repair_kurdish_spoken_numbers_and_compounds(words: Sequence[Word]) -> tuple[WordRepair, ...]:
    """Deterministically merge spoken Sorani compound numbers & split loanwords (D-425).

    Emits ``<= 3``-token ``WordRepair(op="merge")`` operations preserving monotonic CTC spans:
    - ``2 سەو پەنجا`` -> ``250``, ``سەد و پەنجا`` -> ``150``, ``چل و پێنج`` -> ``45``
    - ``سەپتای تڵ`` -> ``سەبتایتڵ``, ``پاراستا مۆڵ`` -> ``پەراسێتەمۆڵ``
    - ``ئاپلیکەی شن`` -> ``ئەپلیکەیشن``
    """
    repairs: list[WordRepair] = []
    i = 0
    n = len(words)
    while i < n:
        t0_raw = words[i].w.strip(_STRIP_EDGE)
        t0_num = t0_raw.translate(_ARABIC_TO_ASCII_DIGITS)
        # 1. 3-token spoken compound numbers: "<1..9> سەو/سەد/سەدو <tens/units>" -> e.g. "250"
        if i + 2 < n:
            t1_raw = words[i + 1].w.strip(_STRIP_EDGE)
            t2_raw = words[i + 2].w.strip(_STRIP_EDGE)
            hundreds_digit: int | None = None
            if t0_num.isdecimal() and 1 <= int(t0_num) <= 9:
                hundreds_digit = int(t0_num)
            elif t0_raw in _SPOKEN_UNITS_CKB:
                hundreds_digit = _SPOKEN_UNITS_CKB[t0_raw]
            if hundreds_digit is not None and t1_raw in _SPOKEN_HUNDRED_MARKERS:
                rem = _parse_sorani_small_int(t2_raw)
                if rem is not None:
                    repairs.append(
                        WordRepair(
                            word_index=i,
                            end_word_index=i + 2,
                            op="merge",
                            original=f"{words[i].w} {words[i + 1].w} {words[i + 2].w}",
                            repaired=str(hundreds_digit * 100 + rem),
                            reason="deterministic Sorani compound-hundreds merge (D-425)",
                        )
                    )
                    i += 3
                    continue
            # "سەد و <1..99>" -> "150", "<20..90> و <1..9>" -> "45"
            if t1_raw == "و":
                if t0_raw == "سەد":
                    # Never corrupt 4-token "دوو سەد و پەنجا" into "دوو 150": skip when preceded
                    # by a hundreds multiplier (1..9 / یەک..نۆ).
                    prev_is_mult = False
                    if i > 0:
                        prev_raw = words[i - 1].w.strip(_STRIP_EDGE)
                        prev_num = prev_raw.translate(_ARABIC_TO_ASCII_DIGITS)
                        prev_is_mult = (
                            prev_num.isdecimal() and 1 <= int(prev_num) <= 9
                        ) or prev_raw in _SPOKEN_UNITS_CKB
                    rem = None if prev_is_mult else _parse_sorani_small_int(t2_raw)
                    if rem is not None:
                        repairs.append(
                            WordRepair(
                                word_index=i,
                                end_word_index=i + 2,
                                op="merge",
                                original=f"{words[i].w} {words[i + 1].w} {words[i + 2].w}",
                                repaired=str(100 + rem),
                                reason="deterministic Sorani hundred-plus merge (D-425)",
                            )
                        )
                        i += 3
                        continue
                elif t0_raw in _SPOKEN_TENS_20_90_CKB:
                    unit_val: int | None = None
                    t2_num = t2_raw.translate(_ARABIC_TO_ASCII_DIGITS)
                    if t2_raw in _SPOKEN_UNITS_CKB:
                        unit_val = _SPOKEN_UNITS_CKB[t2_raw]
                    elif t2_num.isdecimal() and 1 <= int(t2_num) <= 9:
                        unit_val = int(t2_num)
                    if unit_val is not None:
                        repairs.append(
                            WordRepair(
                                word_index=i,
                                end_word_index=i + 2,
                                op="merge",
                                original=f"{words[i].w} {words[i + 1].w} {words[i + 2].w}",
                                repaired=str(_SPOKEN_TENS_20_90_CKB[t0_raw] + unit_val),
                                reason="deterministic Sorani tens-plus-units merge (D-425)",
                            )
                        )
                        i += 3
                        continue
        # 2. High-precision 2-token split loanword merges.
        if i + 1 < n:
            t1_raw = words[i + 1].w.strip(_STRIP_EDGE)
            merged_word = _SPLIT_LOANWORD_BIGRAMS_CKB.get((t0_raw, t1_raw))
            if merged_word is not None:
                repairs.append(
                    WordRepair(
                        word_index=i,
                        end_word_index=i + 1,
                        op="merge",
                        original=f"{words[i].w} {words[i + 1].w}",
                        repaired=merged_word,
                        reason="deterministic Sorani split-loanword merge (D-425)",
                    )
                )
                i += 2
                continue
        i += 1
    return tuple(repairs)


COHERENCE_AUDIT_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "word_repairs": EDITORIAL_POLISH_SCHEMA["properties"]["word_repairs"],
    },
    "required": ["word_repairs"],
}

_COHERENCE_SYSTEM_PROMPT: Final[str] = (
    "You are a fast Native Central Kurdish (Sorani, Arabic script) Subtitle Copy-Editor.\n"
    "You receive an ALREADY-REPAIRED short clip's numbered words `[idx] word`.\n"
    "Return ONE strict JSON object `{word_repairs: [...]}` with ONLY 0 to 6 high-confidence "
    "residual fixes (op: 'replace', 'merge' with end_word_index <= word_index+2, or 'split').\n"
    "ONLY fix obvious leftover ASR artifacts:\n"
    "- Orphan split loanword/compound syllables (e.g. `سەپتای`+`تڵ`->`سەبتایتڵ`, "
    "`ئاپلیکەی`+`شن`->`ئەپلیکەیشن`, `باخ`+`لاوەیە`->`پاقلاوەیە`)\n"
    "- Broken spoken numbers (e.g. `2`+`سەو`+`پەنجا`->`250`)\n"
    "- Obvious glued verbal tokens (`دابەشیەکەین`->`دابەشی ئەکەین`)\n"
    "NEVER delete words, NEVER rephrase valid colloquial Sorani, NEVER invent facts.\n"
    'If the transcript is already clean, return `{"word_repairs": []}`.\n'
    "Respond with strict JSON ONLY."
)


def audit_sorani_coherence_ckb(
    words: Sequence[Word],
    *,
    backend: Literal["gemini"] = "gemini",
    model_id: str | None = None,
    transport: Transport | None = None,
) -> tuple[WordRepair, ...]:
    """Run a slim ~1.5 s post-repair Sorani coherence sweep (``thinkingBudget=0``, D-425)."""
    if not words:
        return ()
    if backend != "gemini":
        raise EditorialPolishError(f"Unsupported coherence audit backend: {backend!r}")
    suspects = detect_kurdish_asr_suspects(words)
    numbered = " ".join(
        f"[{idx}*SUSPECT:{','.join(suspects[idx])}]{w.w}" if idx in suspects else f"[{idx}]{w.w}"
        for idx, w in enumerate(words)
    )
    user_prompt = f"Post-repair Sorani clip transcript ({len(words)} words):\n{numbered}\n"
    payload = _call_polish_llm(
        user_prompt,
        backend="gemini",
        model_id=model_id or DEFAULT_GEMINI_FAST_MODEL,
        base_url=None,
        transport=transport,
        system_prompt=_COHERENCE_SYSTEM_PROMPT,
        schema=COHERENCE_AUDIT_SCHEMA,
        max_tokens=384,
        gemini_thinking_budget=0,
    )
    raw_repairs = payload.get("word_repairs")
    if not isinstance(raw_repairs, list):
        return ()
    repairs: list[WordRepair] = []
    seen_indices: set[int] = set()
    for item in raw_repairs:
        if len(repairs) >= 6 or not isinstance(item, Mapping):
            continue
        widx = item.get("word_index")
        if type(widx) is not int or not (0 <= widx < len(words)):
            continue
        raw_op = _clean_single_line(item.get("op") or "replace").lower()
        if raw_op not in ("replace", "merge", "split"):
            continue
        op: WordRepairOp = raw_op  # type: ignore[assignment]
        raw_end = item.get("end_word_index")
        end_idx: int | None = raw_end if type(raw_end) is int else None
        if op != "merge":
            end_idx = None
        span_end = end_idx if end_idx is not None else widx
        if span_end < widx or span_end >= len(words):
            continue
        if any(i in seen_indices for i in range(widx, span_end + 1)):
            continue
        rep = _clean_single_line(item.get("repaired"))
        reason = _clean_single_line(item.get("reason") or "Sorani coherence audit")[:120]
        if not _is_safe_multi_token_repair(
            words,
            op=op,
            word_index=widx,
            end_word_index=end_idx,
            repaired=rep,
        ):
            continue
        orig_span = " ".join(words[i].w for i in range(widx, span_end + 1))
        repairs.append(
            WordRepair(
                word_index=widx,
                end_word_index=end_idx,
                op=op,
                original=orig_span,
                repaired=rep,
                reason=reason or "Sorani coherence audit (D-425)",
            )
        )
        seen_indices.update(range(widx, span_end + 1))
    repairs.sort(key=lambda r: r.word_index)
    return tuple(repairs)


def _is_safe_multi_token_repair(
    words: Sequence[Word],
    *,
    op: WordRepairOp,
    word_index: int,
    end_word_index: int | None,
    repaired: str,
    require_arabic_script: bool = True,
) -> bool:
    """Validate replace/merge/split/delete repairs while protecting grammar & numbers."""
    if op == "replace":
        prev_toks = tuple(words[k].w for k in range(max(0, word_index - 2), word_index))
        return end_word_index is None and _is_safe_single_word_repair(
            words[word_index].w,
            repaired,
            require_arabic_script=require_arabic_script,
            prev_tokens=prev_toks,
        )
    if op == "merge":
        if end_word_index is None or not (word_index < end_word_index <= word_index + 2):
            return False
        if end_word_index >= len(words):
            return False
        rep = repaired.strip()
        if not rep or any(ch.isspace() for ch in rep):
            return False
        span_toks = [words[i].w.strip() for i in range(word_index, end_word_index + 1)]
        orig_joined = "".join(span_toks)
        if len(rep) > max(28, len(orig_joined) + 8):
            return False
        # Allow clean year & compound-number merges (e.g. "2000 و 30" -> "2030", "250").
        rep_ascii = rep.translate(_ARABIC_TO_ASCII_DIGITS)
        if _FOUR_DIGIT_YEAR_RE.match(rep_ascii) or _CLEAN_NUMERIC_MERGE_RE.match(rep_ascii):
            return any(
                t.strip(_STRIP_EDGE).translate(_ARABIC_TO_ASCII_DIGITS).isdecimal()
                or t.strip(_STRIP_EDGE) in _SPOKEN_NUM_WORDS_ALL
                for t in span_toks
            )
        if not _has_target_script(rep, require_arabic_script=require_arabic_script):
            return False
        # Allow merging ASR digit-split Kurdish words like "سەیدە لە 1" -> "سەیدەلییەک"
        # where ASR hallucinated a bare "1" for the Sorani suffix "یەک".
        has_non_one_digit = any(
            ch.isdecimal()
            for tok in span_toks
            if tok.strip(_STRIP_EDGE).translate(_ARABIC_TO_ASCII_DIGITS) != "1"
            for ch in tok
        )
        return has_non_one_digit == any(ch.isdecimal() for ch in rep)
    if op == "split":
        if end_word_index is not None:
            return False
        orig = words[word_index].w.strip()
        parts = [p for p in repaired.strip().split() if p]
        if not (2 <= len(parts) <= 3):
            return False
        if any(
            not _has_target_script(p, require_arabic_script=require_arabic_script) for p in parts
        ):
            return False
        joined_rep = "".join(parts)
        if len(joined_rep) > max(28, len(orig) + 8):
            return False
        return any(ch.isdecimal() for ch in orig) == any(ch.isdecimal() for ch in joined_rep)
    if op == "delete":
        if end_word_index is not None or repaired != "":
            return False
        tok = words[word_index].w.strip(_STRIP_EDGE)
        if not tok or any(ch.isdecimal() for ch in tok):
            return False
        prev_same = (
            word_index > 0
            and words[word_index - 1].w.strip(_STRIP_EDGE) == tok
            and tok not in _EMPHATIC_DOUBLES
        )
        next_same = (
            word_index + 1 < len(words)
            and words[word_index + 1].w.strip(_STRIP_EDGE) == tok
            and tok not in _EMPHATIC_DOUBLES
        )
        return prev_same or next_same
    return False


_HOOK_STEM_SUFFIXES: Final[tuple[str, ...]] = (
    "ەکانمان",
    "ەکانتان",
    "ەکانیان",
    "ییەکان",
    "ییەکە",
    "ییەکی",
    "ەکانی",
    "ەکان",
    "ەکەی",
    "ەکەم",
    "ەکەت",
    "ەکە",
    "یەکان",
    "یەکە",
    "ێکی",
    "ێک",
    "ییە",
    "یە",
    "یش",
    "ەوە",
    "ان",
    "دا",
    "یا",
    "ە",
    "ی",
)


def _sorani_hook_stem(tok: str) -> str:
    norm = tok.strip(_STRIP_EDGE).translate(_ARABIC_TO_ASCII_DIGITS)
    if len(norm) < 3:
        return norm
    for suf in _HOOK_STEM_SUFFIXES:
        if norm.endswith(suf) and len(norm) - len(suf) >= 3:
            return norm[: -len(suf)]
    return norm


_HOOK_FRAGMENT_STARTERS_BY_LANG: Final[dict[str, frozenset[str]]] = {
    "ckb": frozenset(
        {"و", "کە", "بەڵام", "چونکە", "بۆیە", "بەهۆی", "بێ", "بێت", "لە", "بە", "بۆ", "یا", "یان"}
    ),
    "en": frozenset(
        {"and", "but", "so", "or", "because", "that", "which", "of", "to", "for", "with", "from"}
    ),
    "ar": frozenset({"و", "أو", "لكن", "ولكن", "لأن", "أن", "إن", "بسبب"}),
}
_CROSS_SCRIPT_EN_ECHO_PREFIXES: Final[tuple[str, ...]] = ("i mean", "so basically")


def _ordered_token_lcs_len(a: Sequence[str], b: Sequence[str]) -> int:
    """Length of the longest common subsequence of two short token lists."""
    if not a or not b:
        return 0
    prev = [0] * (len(b) + 1)
    for tok_a in a:
        curr = [0] * (len(b) + 1)
        for j, tok_b in enumerate(b, start=1):
            curr[j] = prev[j - 1] + 1 if tok_a == tok_b else max(prev[j], curr[j - 1])
        prev = curr
    return prev[-1]


_CKB_ECHO_KEY_MAP: Final[dict[int, int]] = str.maketrans("كيى", "کیی")


def _norm_echo_token(raw_tok: str, *, casefold: bool, fold_ckb: bool = False) -> str:
    cleaned = raw_tok.strip(_STRIP_EDGE + "-–—").translate(_ARABIC_TO_ASCII_DIGITS)
    if fold_ckb:
        if cleaned.startswith("\u0647\u200c"):
            cleaned = "هە" + cleaned[2:]
        cleaned = cleaned.replace("\u0647\u200c", "ە").translate(_CKB_ECHO_KEY_MAP)
    return cleaned.lower() if casefold else cleaned


def is_echo_or_weak_hook(
    hook_text: str,
    opening_words: Sequence[Word | str],
    *,
    language: str = "ckb",
) -> tuple[bool, str]:
    """Return ``(True, reason)`` if ``hook_text`` echoes the opening or is a weak/flat fragment.

    Rejects:
    - Empty or 1-word hooks.
    - Conversational clarification prefixes (``من مەبەستم``, ``واتە``, ``یانی``, ``I mean``,
      ``So basically``, etc.).
    - Flat/dangling fragments (bare conjunction/preposition edge or unclosed Sorani ezafe).
    - ``>= 0.70`` ordered token overlap against ``opening_words[:6]``.
    """
    raw = " ".join(str(hook_text or "").split()).strip()
    if not isinstance(language, str):
        raise ValueError(f"Unsupported language: {language!r}")
    lang_key = language.strip().lower()
    if lang_key == "auto":
        source_for_detect: Sequence[Word | str] = opening_words if opening_words else (raw,)
        resolved_lang: str = detect_transcript_language(source_for_detect)
    else:
        resolved_lang = lang_key
    profile = get_language_profile(resolved_lang)
    fold_ckb = profile.code == "ckb"
    casefold = not profile.is_rtl or _LATIN_SCRIPT_RE.search(raw) is not None

    hook_tokens = [
        t for p in raw.split() if (t := _norm_echo_token(p, casefold=casefold, fold_ckb=fold_ckb))
    ]
    if not hook_tokens:
        return True, "empty_hook"
    if len(hook_tokens) < 2:
        return True, "too_short_fragment"
    if len(hook_tokens) > 9:
        return True, "too_long_hook"

    prefixes_to_check: tuple[str, ...] = profile.echo_conversational_prefixes
    if profile.code != "en" and _LATIN_SCRIPT_RE.search(raw) is not None:
        prefixes_to_check = (*prefixes_to_check, *_CROSS_SCRIPT_EN_ECHO_PREFIXES)
    for pref in prefixes_to_check:
        pref_toks = [
            t
            for p in pref.split()
            if (t := _norm_echo_token(p, casefold=casefold, fold_ckb=fold_ckb))
        ]
        if pref_toks and hook_tokens[: len(pref_toks)] == pref_toks:
            return True, f"conversational_prefix:{pref}"

    bad_starts = _HOOK_FRAGMENT_STARTERS_BY_LANG.get(profile.code, frozenset())
    is_ckb_from_to_arc = (
        profile.code == "ckb"
        and hook_tokens[0] == "لە"
        and len(hook_tokens) >= 4
        and bool(set(hook_tokens[2:]) & {"بۆ", "تا"})
    )
    is_en_from_to_arc = (
        profile.code == "en"
        and hook_tokens[0] == "from"
        and len(hook_tokens) >= 4
        and "to" in hook_tokens[2:-1]
    )
    if hook_tokens[0] in bad_starts and not is_ckb_from_to_arc and not is_en_from_to_arc:
        return True, f"weak_fragment_start:{hook_tokens[0]}"

    if hook_tokens[-1] in profile.dangling_conjunctions:
        return True, f"dangling_ending:{hook_tokens[-1]}"
    if profile.code == "ckb":
        if has_unclosed_sorani_ezafe(raw):
            return True, "unclosed_ezafe_fragment"
        has_interrogative = any(t in _CKB_INTERROGATIVE_TOKENS for t in hook_tokens)
        has_qmark = ("؟" in raw) or ("?" in raw)
        has_exclaim = "!" in raw
        # Exclamatory >=5-word how-to curiosity hooks ('چۆن ...!') stay valid;
        # unpunctuated interrogative questions or <=4-word fragments are weak.
        if (
            has_interrogative
            and not has_qmark
            and not (has_exclaim and len(hook_tokens) >= 5 and hook_tokens[0] == "چۆن")
        ):
            return True, "unpunctuated_interrogative_hook"

    open_tokens: list[str] = []
    for item in opening_words[:6]:
        w_str = item.w if isinstance(item, Word) else str(item)
        for piece in w_str.split():
            tok = _norm_echo_token(piece, casefold=casefold, fold_ckb=fold_ckb)
            if tok:
                open_tokens.append(tok)
    if len(open_tokens) >= 2:
        lcs_len = _ordered_token_lcs_len(hook_tokens, open_tokens)
        overlap_ratio = lcs_len / float(len(hook_tokens))
        if overlap_ratio >= 0.70:
            return True, f"verbatim_opening_echo:{overlap_ratio:.2f}"

    return False, ""


def _hook_strength_score(hook_text: str, *, language: str = "ckb") -> int:
    """Heuristic richness score comparing two already-valid hook candidates."""
    raw = " ".join(str(hook_text or "").split()).strip()
    if not raw:
        return -10
    if not isinstance(language, str):
        raise ValueError(f"Unsupported language: {language!r}")
    lang_key = language.strip().lower()
    resolved_lang = detect_transcript_language((raw,)) if lang_key == "auto" else lang_key
    profile = get_language_profile(resolved_lang)
    fold_ckb = profile.code == "ckb"
    casefold = not profile.is_rtl or _LATIN_SCRIPT_RE.search(raw) is not None
    toks = [
        t for p in raw.split() if (t := _norm_echo_token(p, casefold=casefold, fold_ckb=fold_ckb))
    ]
    n_toks = len(toks)
    if n_toks < 2:
        return -10
    score = 0
    if 5 <= n_toks <= 7:
        score += 4
    elif n_toks == 4:
        score += 2
    elif n_toks == 3:
        score += 1

    has_qmark = ("؟" in raw) or ("?" in raw)
    has_exclaim = "!" in raw
    has_curiosity_punct = has_qmark or has_exclaim
    if has_curiosity_punct:
        score += 3

    if profile.code == "ckb":
        has_qword = any(t in _CKB_INTERROGATIVE_TOKENS for t in toks)
        has_contrast = (toks[0] == "لە" and bool(set(toks[2:]) & {"بۆ", "تا"})) or ("وەک" in toks)
    elif profile.code == "en":
        has_qword = any(t in _EN_INTERROGATIVE_TOKENS for t in toks)
        has_contrast = (toks[0] == "from" and "to" in toks[2:]) or ("vs" in toks)
    else:
        has_qword = any(t in _AR_INTERROGATIVE_TOKENS for t in toks)
        has_contrast = (toks[0] == "من" and "إلى" in toks[2:]) or ("مثل" in toks)

    if has_qword and has_curiosity_punct:
        score += 2
    if has_contrast:
        score += 2
    if _DIGIT_RE.search(raw) is not None:
        score += 1
    content_words = sum(1 for t in toks if len(t) >= 4)
    score += min(3, content_words)
    if n_toks <= 4 and not has_curiosity_punct:
        score -= 2
    return score


def is_stronger_hook(candidate: str, baseline: str, *, language: str = "ckb") -> bool:
    """Return True when ``candidate`` is a valid, strictly stronger hook than ``baseline``."""
    cand_clean = _clean_single_line(candidate, strip_edge='"«»', normalize_digits=True)
    base_clean = _clean_single_line(baseline, strip_edge='"«»', normalize_digits=True)
    if not cand_clean:
        return False
    cand_bad, _ = is_echo_or_weak_hook(cand_clean, (), language=language)
    if cand_bad:
        return False
    if not base_clean:
        return True
    base_bad, _ = is_echo_or_weak_hook(base_clean, (), language=language)
    if base_bad:
        return True
    return _hook_strength_score(cand_clean, language=language) > _hook_strength_score(
        base_clean, language=language
    )


def should_keep_semantic_hook(
    semantic_hook: str,
    polish_hook: str,
    opening_words: Sequence[Word | str],
    *,
    language: str = "ckb",
) -> bool:
    """Return True when a validated Story Architect hook should NOT be overwritten by polish.

    Prevents a weaker 3-4 word flat polish hook (e.g. ``'کەت و ئێدیت چۆن کراوە'``) from
    overwriting a richer validated 5-7 word curiosity-gap Story Architect hook
    (e.g. ``'لە مەقەس و شریتەوە بۆ مۆبایل!'``).
    """
    sem_clean = _clean_single_line(semantic_hook, strip_edge='"«»', normalize_digits=True)
    if not sem_clean or len(sem_clean.split()) < 3:
        return False
    if not isinstance(language, str):
        raise ValueError(f"Unsupported language: {language!r}")
    lang_key = language.strip().lower()
    resolved_lang = (
        detect_transcript_language(opening_words if opening_words else (sem_clean,))
        if lang_key == "auto"
        else lang_key
    )
    profile = get_language_profile(resolved_lang)
    eff_lang = profile.code
    sem_bad, _ = is_echo_or_weak_hook(sem_clean, opening_words, language=eff_lang)
    if sem_bad:
        return False
    pol_clean = _clean_single_line(polish_hook, strip_edge='"«»', normalize_digits=True)
    if not pol_clean or not (3 <= len(pol_clean.split()) <= 7):
        return True
    pol_bad, _ = is_echo_or_weak_hook(pol_clean, opening_words, language=eff_lang)
    if pol_bad:
        return True
    return not is_stronger_hook(pol_clean, sem_clean, language=eff_lang)


def _polish_system_prompt_for_language(profile: LanguageProfile, *, clean_mode: bool) -> str:
    if profile.code == "ckb":
        return _POLISH_CLEAN_SYSTEM_PROMPT if clean_mode else _POLISH_SYSTEM_PROMPT
    lang_name = "English" if profile.code == "en" else "Arabic"
    if clean_mode:
        return (
            f"You are a Top-1% Native {lang_name} Copy-Editor & Viral Short-Form Editor.\n"
            "You receive a short reel's numbered words `[idx] word`.\n"
            "Return ONE strict JSON object with ONLY 2 fields:\n"
            f"1. `hook_title_ckb`: {profile.hook_instruction_block}\n"
            f"2. `word_repairs`: 0 to 10 precise {lang_name} ASR spelling fixes (`replace`, "
            "`merge`, `split`, or `delete` for duplicate stutters). NEVER alter numeric tokens.\n"
            "NEVER output checkmark symbols, emojis, or line breaks in any string field.\n"
            "Respond with strict JSON ONLY."
        )
    return (
        f"You are a Top-1% Native {lang_name} Short-Form Viral Editor.\n"
        "You receive a short reel's numbered words `[idx] word` and its cut timestamps.\n"
        "Return ONE strict JSON object with 4 fields:\n"
        f"1. `hook_title_ckb`: {profile.hook_instruction_block}\n"
        f"2. `word_repairs`: 0 to 8 precise {lang_name} ASR fixes (`replace`, `merge`, "
        "`split`, `delete`). NEVER alter numeric tokens or invent facts.\n"
        f"3. `insight_cards`: 2 to 3 distinct {lang_name} motion cards (`vs`, `checklist`, "
        "`timeline`, `stat`, `insight`) spaced >= 18 words apart, NEVER repeating the hook.\n"
        "4. `visual_cues`: 3 to 4 specific English B-roll scene descriptions (3-5 words).\n"
        "NEVER output checkmark symbols, emojis, or line breaks in any string field.\n"
        "Respond with strict JSON ONLY."
    )


def _is_topically_grounded_hook(
    hook_ckb: str,
    words: Sequence[Word],
    *,
    extra_tokens: Sequence[str] = (),
    language: str = "ckb",
) -> bool:
    """Ensure a synthesized hook shares >= 2 substantive stems with the clip transcript."""
    profile = get_language_profile(language)
    casefold = not profile.is_rtl
    stop_endings = _BAD_HOOK_ENDINGS if profile.code == "ckb" else profile.dangling_conjunctions
    clip_stems: set[str] = set()

    def _index_token(raw_tok: str) -> None:
        tok = raw_tok.strip(_STRIP_EDGE).translate(_ARABIC_TO_ASCII_DIGITS)
        if casefold:
            tok = tok.lower()
        if len(tok) >= 3 and tok not in stop_endings:
            clip_stems.add(tok)
            if profile.code == "ckb":
                stem = _sorani_hook_stem(tok)
                if len(stem) >= 3:
                    clip_stems.add(stem)
            if len(tok) >= 4:
                clip_stems.add(tok[:4])

    for w in words:
        for part in w.w.split():
            _index_token(part)
    for extra in extra_tokens:
        for part in extra.split():
            _index_token(part)
    if not clip_stems:
        return True
    substantive = [
        tok
        for raw_t in hook_ckb.split()
        if len(
            tok := (
                raw_t.strip(_STRIP_EDGE).translate(_ARABIC_TO_ASCII_DIGITS).lower()
                if casefold
                else raw_t.strip(_STRIP_EDGE).translate(_ARABIC_TO_ASCII_DIGITS)
            )
        )
        >= 3
        and tok not in stop_endings
    ]
    if not substantive:
        return False
    matched = 0
    for tok in substantive:
        stem = _sorani_hook_stem(tok) if profile.code == "ckb" else tok
        if (
            tok in clip_stems
            or (len(stem) >= 3 and stem in clip_stems)
            or (len(tok) >= 4 and tok[:4] in clip_stems)
        ):
            matched += 1
    return matched >= min(2, len(substantive))


def _contains_broken_asr_token(text: str, repaired_originals: set[str]) -> bool:
    """Return True if ``text`` copies a raw ASR token that was just flagged as garbled."""
    if not repaired_originals:
        return False
    return any(tok.strip(_STRIP_EDGE) in repaired_originals for tok in text.split())


def polish_clip_editorial_ckb(
    words: Sequence[Word],
    *,
    duration_ms: int,
    backend: Literal["local-omni", "gemini"],
    cut_times_ms: Sequence[int] = (),
    current_hook_ckb: str = "",
    model_id: str | None = None,
    base_url: str | None = None,
    transport: Transport | None = None,
    include_cards: bool = True,
    include_visual_cues: bool = True,
    audio_wav: Path | None = None,
    local_modality: str | None = None,
    visual_context: Sequence[str] = (),
    language: str = "ckb",
) -> EditorialPolishResult:
    """Synthesize a curiosity-gap hook, ASR fixes, and visual-grounded cards/B-roll cues."""
    if not words or duration_ms <= 0:
        raise EditorialPolishError("Cannot polish an empty clip transcript")
    if not isinstance(language, str):
        raise ValueError(f"Unsupported language: {language!r}")
    lang_key = language.strip().lower()
    resolved_lang = detect_transcript_language(words) if lang_key == "auto" else lang_key
    profile = get_language_profile(resolved_lang)
    lang_label = (
        "Sorani" if profile.code == "ckb" else ("English" if profile.code == "en" else "Arabic")
    )

    clean_mode = not include_cards and not include_visual_cues
    suspects = detect_kurdish_asr_suspects(words) if profile.code == "ckb" else {}
    numbered = " ".join(
        f"[{idx}*SUSPECT:{','.join(suspects[idx])}]{w.w}" if idx in suspects else f"[{idx}]{w.w}"
        for idx, w in enumerate(words)
    )
    draft_line = (
        f"Draft hook title: {current_hook_ckb.strip()}\n"
        if len(current_hook_ckb.strip().split()) >= 3
        else ""
    )
    visual_line = (
        "On-screen visual context (VideoChat3/TimeLens2/Mirage):\n"
        + "\n".join(f"- {ln.strip()}" for ln in visual_context[:8] if ln.strip())
        + "\n"
        if visual_context
        else ""
    )
    audio_note = (
        f"Listen carefully to the attached {lang_label} clip WAV audio and correct misheard ASR "
        "tokens (using replace, merge, split, or stutter delete).\n"
        if audio_wav is not None
        else ""
    )
    if clean_mode:
        user_prompt = (
            f"Clip duration: {duration_ms / 1000.0:.1f}s\n"
            f"{draft_line}"
            f"{visual_line}"
            f"{audio_note}"
            f"Numbered {lang_label} transcript ({len(words)} words):\n{numbered}\n"
        )
    else:
        cuts_str = ", ".join(f"{ms / 1000.0:.1f}s" for ms in cut_times_ms[:6]) or "none"
        user_prompt = (
            f"Clip duration: {duration_ms / 1000.0:.1f}s | Semantic jump cuts: {cuts_str}\n"
            f"{draft_line}"
            f"{visual_line}"
            f"{audio_note}"
            f"Numbered {lang_label} transcript ({len(words)} words):\n{numbered}\n"
        )
    payload = _call_polish_llm(
        user_prompt,
        backend=backend,
        model_id=model_id,
        base_url=base_url,
        transport=transport,
        system_prompt=_polish_system_prompt_for_language(profile, clean_mode=clean_mode),
        schema=EDITORIAL_POLISH_CLEAN_SCHEMA if clean_mode else EDITORIAL_POLISH_SCHEMA,
        max_tokens=512 if clean_mode else 1600,
        audio_wav=audio_wav,
        local_modality=local_modality,
    )

    # 1. Validate replace/merge/split/delete ASR repairs first so hook/cards never copy garbles.
    max_repairs = max(10 if clean_mode else 8, min(24, len(words) // 20))
    repairs: list[WordRepair] = []
    seen_indices: set[int] = set()
    raw_repairs = payload.get("word_repairs")
    if isinstance(raw_repairs, list):
        for item in raw_repairs:
            if len(repairs) >= max_repairs or not isinstance(item, Mapping):
                continue
            widx = item.get("word_index")
            if type(widx) is not int or not (0 <= widx < len(words)):
                continue
            raw_op = _clean_single_line(item.get("op") or "replace").lower()
            if raw_op not in ("replace", "merge", "split", "delete"):
                continue
            op: WordRepairOp = raw_op  # type: ignore[assignment]
            raw_end = item.get("end_word_index")
            end_widx: int | None = raw_end if type(raw_end) is int else None
            span_end = end_widx if (op == "merge" and end_widx is not None) else widx
            if span_end >= len(words) or any(k in seen_indices for k in range(widx, span_end + 1)):
                continue
            orig_expected = " ".join(words[k].w for k in range(widx, span_end + 1))
            orig_compact = "".join(words[k].w.strip() for k in range(widx, span_end + 1))
            orig_claimed = _clean_single_line(item.get("original"))
            rep = "" if op == "delete" else _clean_single_line(item.get("repaired"))
            reason = _clean_single_line(item.get("reason") or "asr_polish")[:120]
            if orig_claimed:
                claimed_norm = orig_claimed.strip(_STRIP_EDGE)
                if claimed_norm != orig_expected.strip(_STRIP_EDGE) and (
                    op != "merge"
                    or claimed_norm.replace(" ", "") != orig_compact.strip(_STRIP_EDGE)
                ):
                    continue
            if not _is_safe_multi_token_repair(
                words,
                op=op,
                word_index=widx,
                end_word_index=end_widx if op == "merge" else None,
                repaired=rep,
                require_arabic_script=profile.requires_arabic_script,
            ):
                continue
            seen_indices.update(range(widx, span_end + 1))
            repairs.append(
                WordRepair(
                    word_index=widx,
                    original=orig_expected,
                    repaired=rep,
                    reason=reason or "asr_polish",
                    end_word_index=end_widx if op == "merge" else None,
                    op=op,
                )
            )
    garbled_originals = {
        tok.strip(_STRIP_EDGE)
        for r in repairs
        for tok in r.original.split()
        if tok.strip(_STRIP_EDGE)
    }

    # 2. Validate hook_title_ckb (grammatically complete, 3..7 words, topically grounded)
    raw_hook = _clean_single_line(
        payload.get("hook_title_ckb"), strip_edge='"«»', normalize_digits=True
    )
    repaired_extra_tokens = tuple(
        part for r in repairs if r.repaired for part in r.repaired.split()
    )
    hook_tokens = raw_hook.split()
    hook_clean_toks = [t.strip(_STRIP_EDGE) for t in hook_tokens if t.strip(_STRIP_EDGE)]
    # Reject 2-sentence stitches, clipped AI starts ("ئایەکە"), garbled loanwords, or weak modals.
    has_clipped_or_garbled_hook = bool(
        (hook_clean_toks and hook_clean_toks[0] in {"ئایەکە", "ئایەکان"})
        or ("مۆدەڵە" in hook_clean_toks)
    )
    is_clause_stitch = has_clipped_or_garbled_hook or (
        len(current_hook_ckb.strip().split()) >= 3
        and (
            (
                len(hook_clean_toks) >= 4
                and hook_clean_toks[0] in {"ئەبمە", "دەبمە", "ئەکەم", "دەکەم", "ئەڵێم", "دەڵێم"}
                and bool(set(hook_clean_toks[2:]) & {"ئەو", "ئەم", "ئەوەی"})
            )
            or (
                hook_clean_toks
                and hook_clean_toks[0] in {"ئەتوانێ", "دەتوانێ", "ئەتوانێت", "دەتوانێت"}
                and bool(set(hook_clean_toks) & {"بات", "باتەوە"})
            )
        )
    )
    hook_is_echo, _echo_reason = is_echo_or_weak_hook(raw_hook, words[:6], language=profile.code)
    keep_current = bool(current_hook_ckb.strip()) and should_keep_semantic_hook(
        current_hook_ckb, raw_hook, words[:6], language=profile.code
    )
    hook_synthesized = False
    if (
        raw_hook
        and not keep_current
        and not is_clause_stitch
        and not hook_is_echo
        and _has_target_script(raw_hook, require_arabic_script=profile.requires_arabic_script)
        and 3 <= len(hook_tokens) <= 7
        and len(raw_hook) <= 52
        and (profile.code != "ckb" or not has_unclosed_sorani_ezafe(raw_hook))
        and not _contains_broken_asr_token(raw_hook, garbled_originals)
        and _is_topically_grounded_hook(
            raw_hook, words, extra_tokens=repaired_extra_tokens, language=profile.code
        )
    ):
        clean_hook = raw_hook
        hook_synthesized = True
    else:
        clean_hook = _clean_single_line(current_hook_ckb, normalize_digits=True)
    hook_token_set = {t.strip(_STRIP_EDGE) for t in clean_hook.split() if t.strip(_STRIP_EDGE)}

    # 3. Validate grammatically complete Sorani insight / stat / checklist / VS motion cards
    interrupts: list[VisualInterrupt] = []
    accepted_card_toks: list[set[str]] = []
    raw_cards = payload.get("insight_cards")
    if include_cards and isinstance(raw_cards, list):
        for card in raw_cards:
            if len(interrupts) >= 3 or not isinstance(card, Mapping):
                continue
            aidx = card.get("anchor_word_idx")
            if type(aidx) is not int or not (0 <= aidx < len(words)):
                continue
            card_type = _clean_single_line(card.get("card_type") or "insight").lower()
            raw_kicker = _clean_single_line(
                card.get("kicker_ckb"), strip_wire_delims=True, normalize_digits=True
            )[:24]
            headline = _clean_single_line(
                card.get("headline_ckb"),
                strip_edge='"«»',
                strip_wire_delims=True,
                normalize_digits=True,
            )
            stat_hero = _clean_single_line(
                card.get("stat_hero"), strip_wire_delims=True, normalize_digits=True
            )[:16]
            raw_bullets = card.get("bullets_ckb")
            clean_bullets: list[str] = []
            if isinstance(raw_bullets, list):
                for b in raw_bullets:
                    bt = _clean_single_line(
                        b, strip_edge='"«»•- ', strip_wire_delims=True, normalize_digits=True
                    )
                    if bt and _is_clean_card_bullet(
                        bt,
                        garbled_originals,
                        require_arabic_script=profile.requires_arabic_script,
                        language=profile.code,
                    ):
                        clean_bullets.append(bt)

            # A 'stat' card MUST carry a genuine numeric figure; never badge plain prose as a stat.
            if stat_hero and _DIGIT_RE.search(stat_hero) is None:
                stat_hero = ""
            if card_type == "stat" and not stat_hero:
                card_type = "insight"

            s_ms = max(4_200, words[aidx].start_ms)
            card_dur = 3_400 if card_type in ("checklist", "vs", "timeline") else 2_700
            e_ms = min(duration_ms - 2_600, s_ms + card_dur)
            if e_ms - s_ms < 1_800:
                continue
            if any(abs(s_ms - ex.start_ms) < 7_500 for ex in interrupts):
                continue

            text_ckb = ""
            card_toks: set[str] = set()
            if card_type == "checklist" and len(clean_bullets) >= 2:
                title_part = _normalize_card_kicker(
                    raw_kicker, "checklist", garbled_originals, language=profile.code
                )
                text_ckb = f"LIST:{title_part} | " + " ;; ".join(clean_bullets[:3])
                card_toks = {
                    t.strip(_STRIP_EDGE)
                    for b in clean_bullets[:3]
                    for t in b.split()
                    if t.strip(_STRIP_EDGE)
                }
            elif card_type == "vs" and len(clean_bullets) >= 2:
                title_part = _normalize_card_kicker(
                    raw_kicker, "vs", garbled_originals, language=profile.code
                )
                text_ckb = f"VS:{title_part} | {clean_bullets[0]} ;; {clean_bullets[1]}"
                card_toks = {
                    t.strip(_STRIP_EDGE)
                    for b in clean_bullets[:2]
                    for t in b.split()
                    if t.strip(_STRIP_EDGE)
                }
            elif card_type == "timeline":
                raw_milestones = raw_bullets if isinstance(raw_bullets, list) else []
                clean_milestones: list[str] = []
                for rm in raw_milestones[:4]:
                    cm = _clean_single_line(
                        rm, strip_edge='"«» ', strip_wire_delims=True, normalize_digits=True
                    )
                    toks_m = [t.strip(_STRIP_EDGE) for t in cm.split() if t.strip(_STRIP_EDGE)]
                    if (
                        cm
                        and 1 <= len(toks_m) <= 4
                        and len(cm) <= 24
                        and (
                            _DIGIT_RE.search(cm) is not None
                            or _has_target_script(
                                cm, require_arabic_script=profile.requires_arabic_script
                            )
                        )
                        and not _contains_broken_asr_token(cm, garbled_originals)
                    ):
                        clean_milestones.append(cm)
                if len(clean_milestones) >= 2:
                    title_part = _normalize_card_kicker(
                        raw_kicker, "timeline", garbled_originals, language=profile.code
                    )
                    text_ckb = f"TIMELINE:{title_part} | " + " ;; ".join(clean_milestones[:4])
                    card_toks = {
                        t.strip(_STRIP_EDGE)
                        for m in clean_milestones[:4]
                        for t in m.split()
                        if t.strip(_STRIP_EDGE)
                    }
            if not text_ckb:
                hl_tok_list = [
                    t.strip(_STRIP_EDGE) for t in headline.split() if t.strip(_STRIP_EDGE)
                ]
                hl_toks = set(hl_tok_list)
                duplicates_hook = (
                    bool(hl_toks)
                    and bool(hook_token_set)
                    and len(hl_toks & hook_token_set) / float(len(hl_toks)) >= 0.80
                )
                if (
                    not headline
                    or not _has_target_script(
                        headline, require_arabic_script=profile.requires_arabic_script
                    )
                    or len(headline) > 36
                    or (not stat_hero and len(headline) < 12)
                    or (profile.code == "ckb" and has_unclosed_sorani_ezafe(headline))
                    or _contains_broken_asr_token(headline, garbled_originals)
                    or (profile.code == "ckb" and bool(hl_toks & _INSIGHT_FILLER_TOKENS))
                    or (profile.code == "ckb" and bool(hl_toks & _INCOMPLETE_DIRECTIONAL_VERBS))
                    or (
                        profile.code == "ckb"
                        and bool(hl_tok_list)
                        and hl_tok_list[0] in _BAD_CARD_START_TOKENS
                    )
                    or (duplicates_hook and not stat_hero)
                ):
                    continue
                # When a rejected vs/checklist demotes to plain insight, never keep a vs/list badge.
                eff_type = "stat" if stat_hero else "insight"
                eff_raw_kicker = "" if card_type in ("vs", "checklist") else raw_kicker
                kicker = _normalize_card_kicker(
                    eff_raw_kicker, eff_type, garbled_originals, language=profile.code
                )
                if (
                    profile.code == "ckb"
                    and not stat_hero
                    and any(m in kicker for m in ("ئامار", "ژمارە", "ڕێژە"))
                ):
                    kicker = "خاڵی سەرەکی"
                if profile.code == "ckb" and not stat_hero and kicker == "خاڵی سەرەکی":
                    from hawedit.v8.broll import _derive_kurdish_insight_kicker

                    # On insight cards whose kicker defaulted to generic, derive from headline +
                    # hook; on demoted stat cards, derive from headline only (preserves clean
                    # neutral fallback behavior).
                    ctx_src = (
                        f"{headline} {clean_hook}"
                        if (
                            card_type == "insight"
                            and raw_kicker in ("", "خاڵی سەرەکی", "تێبینی گرنگ")
                        )
                        else headline
                    )
                    cand_toks = [
                        t.strip(_STRIP_EDGE) for t in ctx_src.split() if t.strip(_STRIP_EDGE)
                    ]
                    topical = _derive_kurdish_insight_kicker(cand_toks)
                    if topical != "خاڵی سەرەکی" and not any(
                        m in topical for m in ("ئامار", "ژمارە", "ڕێژە")
                    ):
                        kicker = topical
                text_ckb = f"{stat_hero} | {headline}" if stat_hero else f"{kicker} | {headline}"
                card_toks = hl_toks

            text_ckb = _normalize_mixed_digits(text_ckb)
            # Refuse duplicate or near-duplicate cards in the same reel.
            if card_toks and any(
                len(card_toks & prev) / float(len(card_toks)) >= 0.75 for prev in accepted_card_toks
            ):
                continue
            accepted_card_toks.append(card_toks)
            interrupts.append(
                VisualInterrupt(
                    start_ms=s_ms,
                    end_ms=e_ms,
                    text_ckb=text_ckb,
                    position="chest",
                )
            )
    interrupts.sort(key=lambda vi: vi.start_ms)

    # 4. Validate concrete English visual cues for commercial-safe B-roll
    cues: list[VisualCue] = []
    raw_cues = payload.get("visual_cues")
    if include_visual_cues and isinstance(raw_cues, list):
        for vc in raw_cues:
            if len(cues) >= 4 or not isinstance(vc, Mapping):
                continue
            aidx = vc.get("anchor_word_idx")
            q_en = _clean_single_line(vc.get("query_en"))
            layout_raw = _clean_single_line(vc.get("layout") or "broll_pip")
            dur_raw = vc.get("duration_ms", 2600)
            if type(aidx) is not int or not (0 <= aidx < len(words)):
                continue
            if not q_en or len(q_en) < 4 or len(q_en) > 80:
                continue
            if words[aidx].start_ms < 4_000 or words[aidx].start_ms > duration_ms - 3_500:
                continue
            if any(
                abs(words[aidx].start_ms - words[c.anchor_word_idx].start_ms) < 5_500 for c in cues
            ):
                continue
            layout: Literal["broll_pip", "broll_fullscreen", "stat_card"] = (
                "broll_fullscreen"
                if layout_raw in ("broll_fullscreen", "fullscreen")
                else "broll_pip"
            )
            dur_ms = max(2_000, min(3_400, int(dur_raw) if type(dur_raw) is int else 2_600))
            cues.append(
                VisualCue(
                    anchor_word_idx=aidx,
                    duration_ms=dur_ms,
                    layout=layout,
                    query_en=q_en,
                )
            )

    return EditorialPolishResult(
        hook_title_ckb=clean_hook,
        word_repairs=tuple(repairs),
        insight_interrupts=tuple(interrupts),
        visual_cues=tuple(cues),
        hook_synthesized=hook_synthesized,
    )
