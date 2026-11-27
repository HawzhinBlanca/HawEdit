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

import json
import os
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

from hawedit.credentials import GEMINI_API_KEY, read_credential
from hawedit.gemini import API_ROOT, extract_response_text
from hawedit.http_transport import open_without_redirects
from hawedit.transcripts import Word
from hawedit.v8.ckb_lexicon import CKB_WEAK_EDGE_WORDS
from hawedit.v8.director import (
    DEFAULT_GEMINI_DIRECTOR_MODEL,
    DEFAULT_GEMINI_TIMEOUT_S,
    DEFAULT_OMNI_TIMEOUT_S,
    DEFAULT_OMNI_URL,
    OMNI_MODEL_ENV,
    OMNI_URL_ENV,
    _openai_strict_schema,
    _strip_json_wrappers,
    select_local_chat_model,
)
from hawedit.v8.schema import VisualInterrupt, WordRepair
from hawedit.v8.story_editor import VisualCue

__all__ = [
    "EDITORIAL_POLISH_SCHEMA",
    "EditorialPolishError",
    "EditorialPolishResult",
    "has_unclosed_sorani_ezafe",
    "polish_clip_editorial_ckb",
]

MAX_POLISH_RESPONSE_BYTES: Final[int] = 1 * 1024 * 1024
_KURDISH_SCRIPT_RE: Final[re.Pattern[str]] = re.compile(r"[\u0600-\u06FF\u0750-\u077F]")
_STRIP_EDGE: Final[str] = ".,،!؟?؛;:\"'«»()[] "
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

_POLISH_SYSTEM_PROMPT: Final[str] = (
    "You are a Senior Native Central Kurdish (Sorani, Arabic script) Short-Form Video Editor.\n"
    "You receive a short reel's numbered words `[idx] word` and its cut timestamps.\n"
    "Return ONE strict JSON object with 4 fields:\n"
    "1. `hook_title_ckb`: A punchy, scroll-stopping, GRAMMATICALLY COMPLETE Sorani Kurdish title "
    "(3 to 6 words, <= 44 chars) summarizing the reel's core question, claim, or shock. "
    "Use authentic Sorani spelling (ڕ، ڵ، ڤ، ێ، ۆ). NEVER copy a broken conversational fragment "
    "(like 'چی و چین یەکەم دانە چییە') and NEVER end on a dangling preposition or ezafe.\n"
    "2. `word_repairs`: At most 6 CONSERVATIVE 1:1 Sorani ASR spelling fixes ONLY when a token "
    "is an unmistakable speech-recognition corruption (garbled non-word or broken Kurdish letter "
    "like 'بکاتن'->'بکات', 'ساڵۆنێکای'->'ساڵۆنێکدا', 'عەیادەیەکای'->'عەیادەیەکدا', "
    "'شناوەکەن'->'ناو بنووسن' only if single word, otherwise skip!). "
    "STRICT RULE: `repaired` MUST be ONE single Sorani word (no spaces) matching the spoken word's "
    "meaning, NEVER invent new facts, NEVER rewrite normal valid colloquial Sorani words.\n"
    "3. `insight_cards`: 1 to 2 punchy, GRAMMATICALLY COMPLETE Sorani visual motion cards "
    "anchored after word index >= 14 and before the last 8 words, spaced >= 22 words apart:\n"
    "   - `card_type`: choose the BEST visual format for what the speaker is saying:\n"
    "     * 'checklist' when the speaker lists 2–3 concrete capabilities/steps/tips (put 2–3 "
    "short 2–4 word Sorani items in `bullets_ckb`, e.g. ['وەڵامدانەوەی خێرا', 'دانانی مەوعید', "
    "'دەرهێنانی داتای درایڤ']).\n"
    "     * 'vs' when the speaker contrasts two numbers or opposing sides (put EXACTLY 2 short "
    "Sorani sides in `bullets_ckb`, e.g. ['٢٠٪ نوخبەی کارا', '٨٠٪ دیکەی کۆمەڵگا']).\n"
    "     * 'stat' when highlighting ONE striking number/percentage/rank (put it in `stat_hero`).\n"
    "     * 'insight' for a single bold key takeaway (`bullets_ckb`: []).\n"
    "   - `kicker_ckb`: short 1–2 word label "
    "(e.g. 'خاڵی سەرەکی', 'ئاماری گرنگ', 'تواناکان', 'بەراورد').\n"
    "   - `headline_ckb`: 2 to 5 COMPLETE Sorani words (<= 32 chars). NEVER copy garbled ASR "
    "non-words and NEVER end on an unclosed indefinite ezafe ('پێویستییەکی', 'ڕێژەیەکی').\n"
    "   - `stat_hero`: compact figure ('15–20%', '#1', '80%') for 'stat' cards, else ''.\n"
    "4. `visual_cues`: 2 to 3 concrete, filmable English B-roll photo/video search queries "
    "(3–5 words, e.g. 'modern medical clinic reception desk', 'galaxy stars night sky telescope', "
    "'chef cooking spices cast iron pan') anchored near spoken visual concepts or cut transitions, "
    "with `layout` = 'broll_pip' or 'broll_fullscreen' and `duration_ms` = 2400..3000.\n"
    "Respond with JSON ONLY."
)


_DIGIT_RE: Final[re.Pattern[str]] = re.compile(r"[0-9\u0660-\u0669\u06F0-\u06F9]")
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
    }
)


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
    def _send(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, bytes]:
        req_headers = {"Content-Type": "application/json"}
        req_headers.update(headers)
        req = urllib.request.Request(
            url,
            data=body,
            headers=req_headers,
            method="POST" if body is not None else "GET",
        )
        try:
            with open_without_redirects(req, timeout=timeout_s) as resp:
                raw = resp.read(MAX_POLISH_RESPONSE_BYTES + 1)
                if len(raw) > MAX_POLISH_RESPONSE_BYTES:
                    raise EditorialPolishError(f"Polish response exceeded max bytes from {url}")
                return int(resp.status), raw
        except urllib.error.HTTPError as exc:
            try:
                err_raw = exc.read(65_536)
            except OSError:
                err_raw = b""
            return int(exc.code), err_raw
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise EditorialPolishError(f"Transport error calling {url}: {exc}") from exc

    return _send


def _call_polish_llm(
    user_prompt: str,
    *,
    backend: Literal["local-omni", "gemini"],
    model_id: str | None,
    base_url: str | None,
    transport: Transport | None,
) -> dict[str, Any]:
    if backend == "gemini":
        key = read_credential(GEMINI_API_KEY)
        if not key:
            raise EditorialPolishError(f"Missing {GEMINI_API_KEY} for Gemini editorial polish")
        tx = transport or _default_transport(DEFAULT_GEMINI_TIMEOUT_S)
        mid = (model_id or DEFAULT_GEMINI_DIRECTOR_MODEL).strip()
        url = f"{API_ROOT}/models/{mid}:generateContent"
        body = json.dumps(
            {
                "systemInstruction": {"parts": [{"text": _POLISH_SYSTEM_PROMPT}]},
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": {
                    "temperature": 0.2,
                    "responseMimeType": "application/json",
                    "responseSchema": EDITORIAL_POLISH_SCHEMA,
                },
            },
            ensure_ascii=False,
        ).encode("utf-8")
        status, raw = tx(url, body, {"x-goog-api-key": key})
        if status != 200:
            detail = raw.decode("utf-8", errors="replace")[:300]
            raise EditorialPolishError(f"Gemini polish failed (HTTP {status}): {detail}")
        try:
            envelope = json.loads(raw.decode("utf-8"))
            text = extract_response_text(envelope)
            parsed = json.loads(_strip_json_wrappers(text))
        except (ValueError, KeyError, TypeError) as exc:
            raise EditorialPolishError(f"Malformed Gemini polish JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise EditorialPolishError("Gemini polish returned non-object JSON")
        return parsed

    resolved_url = (
        base_url.strip()
        if base_url and base_url.strip()
        else (os.environ.get(OMNI_URL_ENV, "").strip() or DEFAULT_OMNI_URL)
    ).rstrip("/")
    tx = transport or _default_transport(min(DEFAULT_OMNI_TIMEOUT_S, 90.0))
    resolved_model = (
        model_id if model_id is not None else os.environ.get(OMNI_MODEL_ENV, "")
    ).strip()
    if not resolved_model:
        m_status, m_raw = tx(f"{resolved_url}/models", None, {})
        if m_status != 200:
            raise EditorialPolishError(
                f"Local LLM unavailable at {resolved_url}/models (HTTP {m_status})"
            )
        m_doc = json.loads(m_raw.decode("utf-8", errors="replace"))
        resolved_model = select_local_chat_model(
            m_doc.get("data"), endpoint=f"{resolved_url}/models"
        )
    strict_schema = _openai_strict_schema(EDITORIAL_POLISH_SCHEMA)
    body = json.dumps(
        {
            "model": resolved_model,
            "temperature": 0.0,
            "max_tokens": 1600,
            "reasoning_effort": "none",
            "messages": [
                {"role": "system", "content": _POLISH_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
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
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise EditorialPolishError(f"Malformed local editorial polish JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise EditorialPolishError("Local editorial polish returned non-object JSON")
    return parsed


def _is_safe_single_word_repair(original: str, repaired: str) -> bool:
    """Reject multi-word expansions, non-Kurdish hallucinations, or wild rewrites."""
    orig = original.strip()
    rep = repaired.strip()
    if not orig or not rep or orig == rep:
        return False
    if any(ch.isspace() for ch in rep):
        return False
    if len(rep) > max(24, len(orig) * 2 + 4):
        return False
    if _KURDISH_SCRIPT_RE.search(rep) is None:
        return False
    # Never alter numeric tokens.
    return any(ch.isdigit() for ch in orig) == any(ch.isdigit() for ch in rep)


def _is_topically_grounded_hook(hook_ckb: str, words: Sequence[Word]) -> bool:
    """Ensure a synthesized Sorani hook shares at least one substantive stem with the clip."""
    clip_stems: set[str] = set()
    for w in words:
        tok = w.w.strip(_STRIP_EDGE)
        if len(tok) >= 3 and tok not in _BAD_HOOK_ENDINGS:
            clip_stems.add(tok)
            if len(tok) >= 4:
                clip_stems.add(tok[:4])
    if not clip_stems:
        return True
    for raw_t in hook_ckb.split():
        tok = raw_t.strip(_STRIP_EDGE)
        if len(tok) < 3 or tok in _BAD_HOOK_ENDINGS:
            continue
        if tok in clip_stems or (len(tok) >= 4 and tok[:4] in clip_stems):
            return True
    return False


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
) -> EditorialPolishResult:
    """Synthesize a Sorani hook, rich motion cards, conservative ASR fixes, and B-roll cues."""
    if not words or duration_ms <= 0:
        raise EditorialPolishError("Cannot polish an empty clip transcript")

    numbered = " ".join(f"[{idx}]{w.w}" for idx, w in enumerate(words))
    cuts_str = ", ".join(f"{ms / 1000.0:.1f}s" for ms in cut_times_ms[:6]) or "none"
    user_prompt = (
        f"Clip duration: {duration_ms / 1000.0:.1f}s | Semantic jump cuts: {cuts_str}\n"
        f"Draft hook title: {current_hook_ckb or '(none)'}\n"
        f"Numbered Sorani transcript ({len(words)} words):\n{numbered}\n"
    )
    payload = _call_polish_llm(
        user_prompt,
        backend=backend,
        model_id=model_id,
        base_url=base_url,
        transport=transport,
    )

    # 1. Validate conservative 1:1 ASR word repairs first so hook/cards never copy garbled tokens.
    repairs: list[WordRepair] = []
    seen_indices: set[int] = set()
    raw_repairs = payload.get("word_repairs")
    if isinstance(raw_repairs, list):
        for item in raw_repairs:
            if len(repairs) >= 6 or not isinstance(item, Mapping):
                continue
            widx = item.get("word_index")
            if type(widx) is not int or not (0 <= widx < len(words)) or widx in seen_indices:
                continue
            orig_expected = words[widx].w
            orig_claimed = str(item.get("original") or "").strip()
            rep = str(item.get("repaired") or "").strip()
            reason = str(item.get("reason") or "asr_polish").strip()[:120]
            if orig_claimed and orig_claimed.strip(_STRIP_EDGE) != orig_expected.strip(_STRIP_EDGE):
                continue
            if not _is_safe_single_word_repair(orig_expected, rep):
                continue
            seen_indices.add(widx)
            repairs.append(
                WordRepair(
                    word_index=widx,
                    original=orig_expected,
                    repaired=rep,
                    reason=reason or "asr_polish",
                )
            )
    garbled_originals = {r.original.strip(_STRIP_EDGE) for r in repairs}

    # 2. Validate hook_title_ckb (grammatically complete, topically grounded, non-garbled)
    raw_hook = str(payload.get("hook_title_ckb") or "").strip().strip('"«»')
    hook_tokens = raw_hook.split()
    hook_synthesized = False
    if (
        raw_hook
        and _KURDISH_SCRIPT_RE.search(raw_hook) is not None
        and 2 <= len(hook_tokens) <= 7
        and len(raw_hook) <= 52
        and not has_unclosed_sorani_ezafe(raw_hook)
        and not _contains_broken_asr_token(raw_hook, garbled_originals)
        and _is_topically_grounded_hook(raw_hook, words)
    ):
        clean_hook = raw_hook
        hook_synthesized = True
    else:
        clean_hook = current_hook_ckb.strip()

    # 3. Validate grammatically complete Sorani insight / stat / checklist / VS motion cards
    interrupts: list[VisualInterrupt] = []
    raw_cards = payload.get("insight_cards")
    if isinstance(raw_cards, list):
        for card in raw_cards:
            if len(interrupts) >= 2 or not isinstance(card, Mapping):
                continue
            aidx = card.get("anchor_word_idx")
            if type(aidx) is not int or not (0 <= aidx < len(words)):
                continue
            card_type = str(card.get("card_type") or "insight").strip().lower()
            kicker = str(card.get("kicker_ckb") or "خاڵی سەرەکی").strip()[:24]
            headline = str(card.get("headline_ckb") or "").strip().strip('"«»')
            stat_hero = str(card.get("stat_hero") or "").strip()[:16]
            raw_bullets = card.get("bullets_ckb")
            clean_bullets: list[str] = []
            if isinstance(raw_bullets, list):
                for b in raw_bullets:
                    bt = str(b or "").strip().strip('"«»•-✓ ')
                    if (
                        bt
                        and len(bt) <= 30
                        and _KURDISH_SCRIPT_RE.search(bt) is not None
                        and not has_unclosed_sorani_ezafe(bt)
                        and not _contains_broken_asr_token(bt, garbled_originals)
                        and not (
                            {t.strip(_STRIP_EDGE) for t in bt.split()} & _INSIGHT_FILLER_TOKENS
                        )
                    ):
                        clean_bullets.append(bt)

            # A 'stat' card MUST carry a genuine numeric figure; never badge plain prose as a stat.
            if stat_hero and _DIGIT_RE.search(stat_hero) is None:
                stat_hero = ""
            if card_type == "stat" and not stat_hero:
                card_type = "insight"

            s_ms = max(4_200, words[aidx].start_ms)
            card_dur = 3_400 if card_type in ("checklist", "vs") else 2_700
            e_ms = min(duration_ms - 2_600, s_ms + card_dur)
            if e_ms - s_ms < 1_800:
                continue
            if any(abs(s_ms - ex.start_ms) < 7_500 for ex in interrupts):
                continue

            text_ckb = ""
            if card_type == "checklist" and len(clean_bullets) >= 2:
                title_part = kicker or "خاڵە گرنگەکان"
                text_ckb = f"LIST:{title_part} | " + " ;; ".join(clean_bullets[:3])
            elif card_type == "vs" and len(clean_bullets) >= 2:
                title_part = kicker or "بەراورد"
                text_ckb = f"VS:{title_part} | {clean_bullets[0]} ;; {clean_bullets[1]}"
            else:
                hl_toks = {t.strip(_STRIP_EDGE) for t in headline.split() if t.strip(_STRIP_EDGE)}
                if (
                    not headline
                    or _KURDISH_SCRIPT_RE.search(headline) is None
                    or len(headline) > 36
                    or has_unclosed_sorani_ezafe(headline)
                    or _contains_broken_asr_token(headline, garbled_originals)
                    or bool(hl_toks & _INSIGHT_FILLER_TOKENS)
                ):
                    continue
                if not stat_hero and any(m in kicker for m in ("ئامار", "ژمارە", "ڕێژە")):
                    kicker = "خاڵی سەرەکی"
                text_ckb = f"{stat_hero} | {headline}" if stat_hero else f"{kicker} | {headline}"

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
    if isinstance(raw_cues, list):
        for vc in raw_cues:
            if len(cues) >= 3 or not isinstance(vc, Mapping):
                continue
            aidx = vc.get("anchor_word_idx")
            q_en = str(vc.get("query_en") or "").strip()
            layout_raw = str(vc.get("layout") or "broll_pip").strip()
            dur_raw = vc.get("duration_ms", 2600)
            if type(aidx) is not int or not (0 <= aidx < len(words)):
                continue
            if not q_en or len(q_en) < 4 or len(q_en) > 80:
                continue
            if words[aidx].start_ms < 4_000 or words[aidx].start_ms > duration_ms - 3_500:
                continue
            if any(
                abs(words[aidx].start_ms - words[c.anchor_word_idx].start_ms) < 6_500 for c in cues
            ):
                continue
            layout: Literal["broll_pip", "broll_fullscreen", "stat_card"] = (
                "broll_fullscreen" if layout_raw == "broll_fullscreen" else "broll_pip"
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
