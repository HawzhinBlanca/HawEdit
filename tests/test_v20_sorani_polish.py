"""V20 Kurdish Linguist unit tests (D-399): clean-mode polish, Sorani ASR repairs, CPS guard."""

from __future__ import annotations

import json
from collections.abc import Mapping
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from hawedit.caption_polish import repair_kurdish_asr_orthography
from hawedit.sentences import Sentence
from hawedit.transcripts import Word
from hawedit.v8.editorial_polish import polish_clip_editorial_ckb
from hawedit.v8.hyperframes_subs import build_hyperframes_overlay_html
from hawedit.v8.tiktok_subs import (
    ViralCaptionChunk,
    ViralCaptionWord,
    measure_subtitle_readability,
    pace_viral_captions,
)


def _make_words(tokens: list[str], *, start_ms: int = 0, step_ms: int = 420) -> list[Word]:
    out: list[Word] = []
    cur = start_ms
    for tok in tokens:
        out.append(Word(w=tok, start_ms=cur, end_ms=cur + step_ms, conf=0.95))
        cur += step_ms + 40
    return out


def test_clean_mode_editorial_polish_uses_slim_schema_and_accepts_eight_repairs() -> None:
    """Clean mode sends a slim 2-field schema (max_tokens=512) and accepts up to 8 1:1 repairs."""
    tokens = [
        "ئەمڕۆ",
        "ئۆپنەی",
        "ئای",
        "و",
        "نیورە",
        "لینک",
        "و",
        "کڵ",
        "ئەنترۆپیک",
        "مەستشانەی",
        "بەلاو",
        "جوانە",
        "دڵخۆشیە",
        "جەگای",
        "ڕیستیک",
        "2026",
        "دەکەن",
    ]
    wlist = _make_words(tokens)
    seen_clean: dict[str, Any] = {}

    def _clean_tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, bytes]:
        assert url.endswith("/chat/completions")
        assert body is not None
        seen_clean.update(json.loads(body.decode("utf-8")))
        payload = {
            "hook_title_ckb": "شۆڕشی نوێی ئۆپن ئای و ئەنترۆپیک",
            "word_repairs": [
                {"word_index": 1, "original": "ئۆپنەی", "repaired": "ئۆپن", "reason": "brand"},
                {"word_index": 4, "original": "نیورە", "repaired": "نیورا", "reason": "brand"},
                {"word_index": 7, "original": "کڵ", "repaired": "کڵۆد", "reason": "brand"},
                {"word_index": 9, "original": "مەستشانەی", "repaired": "مەسجانەی", "reason": "asr"},
                {"word_index": 10, "original": "بەلاو", "repaired": "بەلاوە", "reason": "asr"},
                {"word_index": 12, "original": "دڵخۆشیە", "repaired": "دڵخۆشییە", "reason": "yaa"},
                {"word_index": 13, "original": "جەگای", "repaired": "جێگای", "reason": "asr"},
                {"word_index": 14, "original": "ڕیستیک", "repaired": "ڕیستریکت", "reason": "loan"},
                # Multi-word repair must still be rejected.
                {"word_index": 0, "original": "ئەمڕۆ", "repaired": "لەم ڕۆژەدا", "reason": "multi"},
                # Numeric-altering repair must still be rejected.
                {"word_index": 15, "original": "2026", "repaired": "ساڵی", "reason": "num"},
            ],
            # Even if a model emits cards/cues unexpectedly, clean mode ignores them.
            "insight_cards": [
                {
                    "anchor_word_idx": 10,
                    "card_type": "insight",
                    "kicker_ckb": "خاڵی سەرەکی",
                    "headline_ckb": "گۆڕانکاری گەورە لە بازاڕدا",
                    "stat_hero": "",
                    "bullets_ckb": [],
                }
            ],
            "visual_cues": [
                {
                    "anchor_word_idx": 10,
                    "query_en": "futuristic neural chip laboratory",
                    "layout": "broll_pip",
                    "duration_ms": 2600,
                }
            ],
        }
        return 200, json.dumps(
            {"choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}]}
        ).encode("utf-8")

    res = polish_clip_editorial_ckb(
        wlist,
        duration_ms=20_000,
        backend="local-omni",
        model_id="qwen3.8-27b-obliterated",
        base_url="http://127.0.0.1:1234/v1",
        transport=_clean_tx,
        include_cards=False,
        include_visual_cues=False,
    )
    schema = seen_clean["response_format"]["json_schema"]["schema"]
    assert seen_clean["max_tokens"] == 512
    assert set(schema["properties"]) == {"hook_title_ckb", "word_repairs"}
    assert set(schema["required"]) == {"hook_title_ckb", "word_repairs"}
    assert "insight_cards" not in schema["properties"]
    assert "visual_cues" not in schema["properties"]
    assert "مەستشانەی" in seen_clean["messages"][0]["content"]
    assert res.hook_synthesized is True
    assert len(res.word_repairs) == 8
    assert [r.word_index for r in res.word_repairs] == [1, 4, 7, 9, 10, 12, 13, 14]
    assert res.insight_interrupts == ()
    assert res.visual_cues == ()

    # Default full mode preserves the full 4-field schema and 1600 max_tokens.
    seen_full: dict[str, Any] = {}

    def _full_tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, bytes]:
        assert body is not None
        seen_full.update(json.loads(body.decode("utf-8")))
        payload = {
            "hook_title_ckb": "شۆڕشی نوێی ئۆپن ئای و ئەنترۆپیک",
            "word_repairs": [],
            "insight_cards": [],
            "visual_cues": [],
        }
        return 200, json.dumps(
            {"choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}]}
        ).encode("utf-8")

    polish_clip_editorial_ckb(
        wlist,
        duration_ms=20_000,
        backend="local-omni",
        model_id="qwen3.8-27b-obliterated",
        base_url="http://127.0.0.1:1234/v1",
        transport=_full_tx,
    )
    full_schema = seen_full["response_format"]["json_schema"]["schema"]
    assert seen_full["max_tokens"] == 1600
    assert {"hook_title_ckb", "word_repairs", "insight_cards", "visual_cues"} == set(
        full_schema["properties"]
    )


def test_deterministic_sorani_podcast_and_tech_asr_repairs_preserve_1_to_1_parity() -> None:
    """Real Sorani podcast & tech ASR garbles repair cleanly with strict 1:1 token/time parity."""
    raw_tokens = [
        "کڵ",
        "ئەنترۆپیک",
        "ئۆپنەی",
        "ئای.",
        "نیورە",
        "لینک",
        "نیورەلینک",
        "چات",
        "جیبی",
        "تی",
        "چات",
        "جیبی",
        "تیاکەی",
        "مەستشانەی",
        "بەلاو",
        "جوانە",
        "بەلاو",
        "ئاسایە",
        "دڵخۆشیە",
        "جەگای",
    ]
    sent = Sentence(words=tuple(_make_words(raw_tokens, start_ms=500, step_ms=300)), complete=True)
    repaired_sents, count = repair_kurdish_asr_orthography((sent,))

    expected = [
        "کڵۆد",
        "ئەنترۆپیک",
        "ئۆپن",
        "ئەی\u200cئای.",
        "نیورا",
        "لینک",
        "نیورالینک",
        "چات",
        "جی\u200cپی",
        "تی",
        "چات",
        "جی\u200cپی",
        "تیاکەی",
        "مەسجانەی",
        "بەلاوە",
        "جوانە",
        "بەلاوە",
        "ئاسایە",
        "دڵخۆشییە",
        "جێگای",
    ]
    rep_words = repaired_sents[0].words
    assert [w.w for w in rep_words] == expected
    assert len(rep_words) == len(sent.words)
    assert count == 12
    for orig_w, rep_w in zip(sent.words, rep_words, strict=True):
        assert rep_w.start_ms == orig_w.start_ms
        assert rep_w.end_ms == orig_w.end_ms
        assert rep_w.conf == orig_w.conf
        assert not any(ch.isspace() for ch in rep_w.w)

    # Second pass must be strictly idempotent.
    second_sents, second_count = repair_kurdish_asr_orthography(repaired_sents)
    assert second_count == 0
    assert second_sents == repaired_sents

    # Zero false positives across sentence breaks or unmatched neighbors.
    guard = Sentence(
        words=tuple(
            _make_words(
                [
                    "کڵ.",
                    "ئەنترۆپیک",
                    "ئۆپنەی.",
                    "ئای",
                    "نیورە",
                    "هات",
                    "چات",
                    "جیبی",
                    "باشە",
                    "بەلاو",
                    "چوو",
                ]
            )
        ),
        complete=True,
    )
    unchanged, unchanged_count = repair_kurdish_asr_orthography((guard,))
    assert unchanged_count == 0
    assert unchanged[0] == guard


def test_measure_subtitle_readability_computes_cps_orphans_and_line_width() -> None:
    """measure_subtitle_readability returns accurate CPS, orphan, and line-length metrics."""
    empty = measure_subtitle_readability(())
    assert empty.chunk_count == 0
    assert empty.max_cps == 0.0
    assert empty.p95_cps == 0.0
    assert empty.mean_cps == 0.0
    assert empty.orphan_single_char_chunks == 0
    assert empty.max_line_chars == 0

    chunks = (
        # 6 chars in 100 ms -> 60.0 CPS
        ViralCaptionChunk(
            words=(ViralCaptionWord(0, "لینکەک", 0, 100),),
            start_ms=0,
            end_ms=100,
        ),
        # 10 chars in 500 ms -> 20.0 CPS
        ViralCaptionChunk(
            words=(ViralCaptionWord(1, "تەکنەلۆژیا", 500, 1_000),),
            start_ms=500,
            end_ms=1_000,
        ),
        # 1-char orphan in 500 ms -> 2.0 CPS
        ViralCaptionChunk(
            words=(ViralCaptionWord(2, "و", 1_500, 2_000),),
            start_ms=1_500,
            end_ms=2_000,
        ),
    )
    metrics = measure_subtitle_readability(chunks)
    assert metrics.chunk_count == 3
    assert metrics.max_cps == pytest.approx(60.0)
    assert metrics.mean_cps == pytest.approx((60.0 + 20.0 + 2.0) / 3.0)
    assert metrics.p95_cps == pytest.approx(20.0 + 0.9 * (60.0 - 20.0))
    assert metrics.orphan_single_char_chunks == 1
    assert metrics.max_line_chars == 10


def test_pace_viral_captions_extends_micro_duration_cps_without_overlap() -> None:
    """Micro-duration chunks extend toward ~24 CPS without overlapping next chunk or clip end."""
    # Chunk 0: 15 chars ('تەکنەلۆژیای نوێ') in 10 ms (old +240 ms cap gave 250 ms = 60.0 CPS).
    # Chunk 1: tight-gap micro-chunk before Chunk 2 (must clamp at Chunk 2's start_ms).
    # Chunk 2: ASR-split 'لای ڤە' at clip tail (must fuse to 'لایڤە' and respect duration_ms).
    words = (
        Word("تەکنەلۆژیای", 1_000, 1_005, 0.95),
        Word("نوێ", 1_005, 1_010, 0.95),
        Word("نیورالینک", 2_000, 2_040, 0.95),
        Word("لای", 2_250, 2_280, 0.95),
        Word("ڤە.", 2_290, 2_310, 0.95),
    )
    duration_ms = 2_450
    paced = pace_viral_captions(words, duration_ms=duration_ms)

    assert [c.text for c in paced] == ["تەکنەلۆژیای نوێ", "نیورالینک", "لایڤە."]
    # Chunk 0 lifted from 250 ms (60.0 CPS) to 15 * 42 = 630 ms (~23.8 CPS).
    assert paced[0].end_ms - paced[0].start_ms >= max(280, len(paced[0].text) * 42)
    chunk0_metrics = measure_subtitle_readability((paced[0],))
    assert chunk0_metrics.max_cps <= 24.0

    # Strict non-overlap and clip-duration bounds across every chunk.
    for prev, nxt in pairwise(paced):
        assert prev.end_ms <= nxt.start_ms
    assert paced[-1].end_ms <= duration_ms
    # Tight-gap Chunk 1 clamps cleanly at Chunk 2's start (2170 ms after D-416's 80 ms CPS lead-in
    # from 2250 ms), preserving strict non-overlap while keeping Chunk 2 readable (<= 24 CPS).
    assert paced[1].end_ms == paced[2].start_ms == 2_170
    assert measure_subtitle_readability((paced[2],)).max_cps <= 24.0


def test_hyperframes_extended_chunk_hold_keeps_active_pill_anchored() -> None:
    """HyperFrames subtitle renderer holds the final active word cleanly across extended holds."""
    words = (
        Word("تەکنەلۆژیای", 1_000, 1_040, 0.95),
        Word("نوێ", 1_045, 1_080, 0.95),
    )
    paced = pace_viral_captions(words, duration_ms=3_000)
    assert len(paced) == 1
    assert paced[0].end_ms >= 1_630
    assert paced[0].words[-1].end_ms == 1_080

    html_doc = build_hyperframes_overlay_html(paced, duration_ms=3_000)
    assert "function resolveActiveWordIndex(words, tMs, chunkEndMs)" in html_doc
    assert "resolveActiveWordIndex(ch.words, tMs, ch.end_ms)" in html_doc
    assert f'"end_ms": {paced[0].end_ms}' in html_doc


def test_d415_polish_clip_editorial_defaults_to_gemini_hydrogen_and_90s_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """D-415: Gemini editorial polish defaults to gemini-4-hydrogen & 90s text-only timeout."""
    from hawedit.v8 import editorial_polish as ep

    words = _make_words(["ئەمڕۆ", "ئۆپنەی", "تەکنەلۆژیای", "نوێ", "ژیانمان", "دەگۆڕێت."])
    seen_timeouts: list[float] = []
    seen_urls: list[str] = []
    resp_bytes = json.dumps(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "hook_title_ckb": "تەکنەلۆژیای نوێ ژیانمان دەگۆڕێت",
                                        "word_repairs": [
                                            {
                                                "word_index": 1,
                                                "original": "ئۆپنەی",
                                                "repaired": "ئۆپنئەیئای",
                                            }
                                        ],
                                        "cards": [],
                                    },
                                    ensure_ascii=False,
                                )
                            }
                        ]
                    }
                }
            ]
        }
    ).encode("utf-8")

    def _fake_default_tx(timeout_s: float) -> Any:
        seen_timeouts.append(timeout_s)

        def _tx(url: str, _body: bytes, _headers: Mapping[str, str]) -> tuple[int, bytes]:
            seen_urls.append(url)
            return 200, resp_bytes

        return _tx

    monkeypatch.setattr(ep, "read_credential", lambda _k: "test-key")
    monkeypatch.setattr(ep, "_default_transport", _fake_default_tx)

    res_text = polish_clip_editorial_ckb(
        words, duration_ms=4_000, backend="gemini", include_cards=False
    )
    assert res_text.word_repairs and res_text.word_repairs[0].repaired == "ئۆپنئەیئای"
    assert seen_timeouts == [90.0]
    assert "models/gemini-4-hydrogen:generateContent" in seen_urls[0]

    # When audio_wav is supplied (multimodal audio proofread), full 180.0s timeout is preserved.
    wav_path = tmp_path / "clip.wav"
    wav_path.write_bytes(b"RIFF\x00\x00\x00\x00WAVE")
    polish_clip_editorial_ckb(
        words, duration_ms=4_000, backend="gemini", include_cards=False, audio_wav=wav_path
    )
    assert seen_timeouts == [90.0, 180.0]


def test_polish_hook_uses_repaired_stems_and_normalizes_eastern_digits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hook grounding matches repaired/stemmed Sorani tokens and normalizes Eastern digits."""
    from hawedit.v8 import editorial_polish as ep

    words = _make_words(
        [
            "ئەو",
            "گۆرانیانەی",
            "لە",
            "سیدی",
            "چیت",
            "سکۆدس",
            "بەردێکی",
            "1",
            "گرامی",
            "بۆ",
            "100",
            "ساڵ",
            "سەیارەکەت",
            "دەڕوات.",
        ],
        step_ms=1_000,
    )
    resp_bytes = json.dumps(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "hook_title_ckb": "نهێنی چیتس و گۆرانی لە ١٠٠ ساڵدا",
                                        "word_repairs": [
                                            {
                                                "word_index": 4,
                                                "original": "چیت",
                                                "repaired": "چیتس",
                                                "reason": "loanword",
                                            },
                                            {
                                                "word_index": 5,
                                                "original": "سکۆدس",
                                                "repaired": "کۆدس",
                                                "reason": "loanword",
                                            },
                                        ],
                                        "insight_cards": [
                                            {
                                                "anchor_word_idx": 10,
                                                "card_type": "stat",
                                                "kicker_ckb": "ئاماری گرنگ",
                                                "headline_ckb": "بەردێکی ١ گرامی بۆ سەیارە",
                                                "stat_hero": "١٠٠ ساڵ",
                                                "bullets_ckb": [],
                                            }
                                        ],
                                        "visual_cues": [],
                                    },
                                    ensure_ascii=False,
                                )
                            }
                        ]
                    }
                }
            ]
        }
    ).encode("utf-8")

    monkeypatch.setattr(ep, "read_credential", lambda _k: "test-key")
    res = polish_clip_editorial_ckb(
        words,
        duration_ms=18_000,
        backend="gemini",
        current_hook_ckb="من مەبەستم دەنگەکەی بوو",
        include_cards=True,
        include_visual_cues=False,
        transport=lambda _u, _b, _h: (200, resp_bytes),
    )
    assert res.hook_synthesized is True
    assert res.hook_title_ckb == "نهێنی چیتس و گۆرانی لە 100 ساڵدا"
    assert len(res.insight_interrupts) == 1
    assert res.insight_interrupts[0].text_ckb == "100 ساڵ | بەردێکی 1 گرامی بۆ سەیارە"
