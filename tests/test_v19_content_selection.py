"""V19 Multimodal Content-Selection tests (D-398): prosody DOM, tournament rerank, floor guards."""

from __future__ import annotations

import json
import math
import struct
import wave
from collections.abc import Mapping
from pathlib import Path

import pytest

from hawedit.transcripts import Word
from hawedit.v8.story_editor import (
    MultiCutStoryRecipe,
    StoryEditorError,
    WordSpan,
    _estimate_kept_duration_ms,
    format_episode_transcript_dom,
    plan_local_block_multicut_stories,
    refine_story_pruning,
    synthesize_cold_open_span,
)


def _write_prosody_wav(
    wav_path: Path,
    duration_ms: int,
    *,
    burst_windows_ms: tuple[tuple[int, int], ...] = (),
    sample_rate: int = 16_000,
) -> Path:
    total = int(duration_ms * sample_rate / 1000)
    buf = bytearray(total * 2)
    for i in range(total):
        t_ms = (i * 1000.0) / sample_rate
        amp = 0.04
        for bs, be in burst_windows_ms:
            if bs <= t_ms < be:
                # Pulse 100ms peaks separated by 140ms troughs so peak_burst_count >= 2.
                phase = (t_ms - bs) % 240.0
                amp = 0.72 if phase < 100.0 else 0.08
                break
        sample = amp * 32767.0 * math.sin(2 * math.pi * 240 * i / sample_rate)
        val = int(max(-32767, min(32767, round(sample))))
        struct.pack_into("<h", buf, i * 2, val)
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(buf))
    return wav_path


def test_v19_prosody_dom_extracts_burst_fast_reset_question_and_contrast(tmp_path: Path) -> None:
    """D-398: format_episode_transcript_dom surfaces real acoustic bursts, pace, resets & hooks."""
    words: list[Word] = []
    t = 500
    for i in range(9):
        words.append(Word(f"قسە{i}", t, t + 450, 0.95))
        t += 520
    t += 900
    b1_start = t
    toks_b1 = [
        "بۆچی",
        "لە",
        "ڕاستیدا",
        "خەڵک",
        "هەڵەیە",
        "بەڵام",
        "نهێنی",
        "گەورە",
        "چییە؟",
        "ئێستا",
    ]
    for tok in toks_b1:
        words.append(Word(tok, t, t + 240, 0.95))
        t += 260
    b1_end = t
    for blk in range(2, 5):
        t += 700
        for i in range(9):
            words.append(Word(f"بەش{blk}_{i}", t, t + 480, 0.95))
            t += 540

    wav = _write_prosody_wav(
        tmp_path / "ep.wav",
        duration_ms=t + 500,
        burst_windows_ms=((b1_start, b1_end),),
    )
    dom_text, blocks = format_episode_transcript_dom(words, audio_wav=wav)
    assert len(blocks) >= 5
    b1 = blocks[1]
    assert b1.high_energy is True
    assert b1.burst_count >= 2
    assert b1.speech_rate_wps >= 3.2
    assert b1.pause_before_ms >= 650
    assert b1.excitement_score > blocks[2].excitement_score
    assert b1.has_question is True
    assert b1.has_contrast is True
    b1_line = dom_text.splitlines()[1]
    for tag in ("[ENERGY:HIGH]", "[BURST]", "[FAST]", "[RESET]", "[QUESTION]", "[CONTRAST]"):
        assert tag in b1_line


def test_v19_head_to_head_tournament_reranks_multi_chapter_finalists(tmp_path: Path) -> None:
    """D-398: multi-window local planning compares chapter finalists head-to-head."""
    words: list[Word] = []
    t = 500
    b_ranges: list[tuple[int, int]] = []
    for blk in range(36):
        s_ms = t
        if blk in (26, 27, 28, 29, 30):
            toks = [
                "بۆچی",
                "لە",
                "ڕاستیدا",
                "ئەم",
                "نهێنییە",
                "ژیانت",
                "دەگۆڕێت",
                "بەڵام",
                "گرنگە",
                "بزانیت",
            ]
        else:
            toks = [f"بابەت{blk}_{i}" for i in range(10)]
        for tok in toks:
            words.append(Word(tok, t, t + 380, 0.95))
            t += 440
        b_ranges.append((s_ms, t))
        t += 750

    wav = _write_prosody_wav(
        tmp_path / "long_ep.wav",
        duration_ms=t + 500,
        burst_windows_ms=tuple(b_ranges[26:31]),
    )

    calls: list[str] = []

    def _fake_tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, str]:
        _ = (url, headers)
        assert body is not None
        req = json.loads(body.decode("utf-8"))
        sys_p = req["messages"][0]["content"]
        usr_p = req["messages"][1]["content"]
        if "Executive Kurdish" in sys_p:
            calls.append("tournament")
            cands = json.loads(usr_p)
            out = {}
            for k, v in cands.items():
                sc = 94 if "نهێنییە" in v["clip"] else 58
                out[k] = {"score": sc, "reason": "باشترین چیرۆک" if sc > 80 else "ئاسایی"}
            return 200, json.dumps({"choices": [{"message": {"content": json.dumps(out)}}]})
        if "Broadcast Story Surgeon" in sys_p:
            calls.append("surgeon")
            return 200, json.dumps({"choices": [{"message": {"content": "{}"}}]})
        calls.append("window")
        if "[B26 |" in usr_p:
            story = {
                "edit_plan_en": "Pick emotional mystery arc.",
                "story_id": "electric-late",
                "hook_title_ckb": "بۆچی ئەم نهێنییە ژیانت دەگۆڕێت",
                "keep_block_ids": [26, 27, 28, 29, 30, 31],
                "cold_open_block_id": -1,
                "stat_cues": [],
                "viral_score": 0.91,
                "rationale_ckb": "چیرۆکێکی بەهێز",
            }
        else:
            story = {
                "edit_plan_en": "Pick early calm arc.",
                "story_id": "dry-early",
                "hook_title_ckb": "باسێکی ئاسایی سەرەتای ئەڵقە",
                "keep_block_ids": [2, 3, 4, 5, 6, 7],
                "cold_open_block_id": -1,
                "stat_cues": [],
                "viral_score": 0.93,
                "rationale_ckb": "ئاسایی",
            }
        return (
            200,
            json.dumps({"choices": [{"message": {"content": json.dumps({"stories": [story]})}}]}),
        )

    winners = plan_local_block_multicut_stories(
        words,
        max_stories=2,
        min_duration_ms=22_000,
        max_duration_ms=55_000,
        audio_wav=wav,
        model_id="qwen3.8-27b-obliterated",
        transport=_fake_tx,
    )
    assert "tournament" in calls
    assert len(winners) >= 1
    assert winners[0].story_id == "electric-late"


def test_v19_refine_pruning_duration_floor_prevents_starvation_quarantine() -> None:
    """D-398: refine_story_pruning respects min_kept_ms so #1 stories never starve to 19.7s."""
    words = tuple(
        Word("یانی" if i == 5 else f"وشە{i}", i * 500, i * 500 + 460, 0.95) for i in range(60)
    )
    recipe = MultiCutStoryRecipe(
        story_id="top-story",
        hook_title_ckb="چیرۆکی سەرەکی ئەڵقەکە",
        keep_spans=(WordSpan(0, 59, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="گرنگ",
        viral_score=0.95,
    )

    def _heavy_prune_tx(
        url: str, body: bytes | None, headers: Mapping[str, str]
    ) -> tuple[int, str]:
        _ = (url, body, headers)
        payload = {
            "drop_ranges": [
                {"start_word_idx": 5, "end_word_idx": 5, "kind": "filler", "reason": "crutch"},
                {"start_word_idx": 20, "end_word_idx": 39, "kind": "tangent", "reason": "side"},
            ],
            "visual_cues": [],
            "hook_title_ckb": "چیرۆکی سەرەکی ئەڵقەکە",
        }
        return 200, json.dumps({"choices": [{"message": {"content": json.dumps(payload)}}]})

    refined = refine_story_pruning(
        words,
        recipe,
        backend="local-omni",
        model_id="qwen3.8-27b-obliterated",
        transport=_heavy_prune_tx,
        min_kept_ms=24_000,
    )
    kept_ms = _estimate_kept_duration_ms(words, refined.keep_spans, refined.drop_ranges)
    assert kept_ms >= 24_000
    assert any(d.start_word_idx == 5 and d.end_word_idx == 5 for d in refined.drop_ranges)
    assert not any(d.start_word_idx == 20 for d in refined.drop_ranges)


def test_v19_1_continuation_closer_meta_tail_and_cold_open_guards() -> None:
    """D-398: trim trailing meta transitions, block meta cold opens, penalize pre-کە cutoffs."""
    words: list[Word] = []
    t = 500
    for blk in range(12):
        if blk == 1:
            toks = ["بەڵام", "پێش", "قسەکەم", "زۆر", "باش", "بوو", "و", "جوانە", "ئێستا"]
        elif blk == 6:
            toks = ["ئەمە", "دابەش", "دەبێت", "بەسەر", "دوو", "ئاست", "نوخبە", "هەیە", "باشە"]
        elif blk == 7:
            toks = ["کە", "باگراوندێکی", "زانستی", "هەیە", "زۆر", "گرنگە", "بۆ", "ئێمە", "تەواو"]
        elif blk == 10:
            toks = [
                "لە",
                "کۆتاییدا",
                "خەڵک",
                "هەمووی",
                "لەم",
                "ڕاستییە",
                "تێدەگات",
                "بەدڵنیایی",
                "دەکرێت",
            ]
        elif blk == 11:
            toks = [
                "جا",
                "پێش",
                "ئەوەی",
                "پرسیارەکە",
                "بکەیت",
                "من",
                "ماوەیەک",
                "زۆرە",
                "باسیدەکەم",
            ]
        else:
            toks = [f"چیرۆک{blk}_{i}" for i in range(8)] + ["دەبێت"]
        for tok in toks:
            words.append(Word(tok, t, t + 450, 0.95))
            t += 500
        t += 700

    # 1) synthesize_cold_open_span must reject podcast meta-transitions ('پێش ئەوەی پرسیارەکە...').
    meta_recipe = MultiCutStoryRecipe(
        story_id="meta-co",
        hook_title_ckb="چیرۆک",
        keep_spans=(WordSpan(0, len(words) - 1, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="باش",
        viral_score=0.9,
    )
    co = synthesize_cold_open_span(words, meta_recipe)
    if co is not None:
        co_txt = " ".join(w.w for w in words[co.start_word_idx : co.end_word_idx + 1])
        assert "پرسیارەکە" not in co_txt
        assert not co_txt.startswith("پێش ئەوەی")

    # 2) Planner trims trailing meta-transition block 11 & ranks clean arc above بەڵام..کە cutoff.
    def _tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, str]:
        _ = (url, headers)
        assert body is not None
        req = json.loads(body.decode("utf-8"))
        sys_p = req["messages"][0]["content"]
        if "Broadcast Story Surgeon" in sys_p:
            return 200, json.dumps({"choices": [{"message": {"content": "{}"}}]})
        payload = {
            "stories": [
                {
                    "edit_plan_en": "Weak opener and sliced relative clause.",
                    "story_id": "bad-cutoff",
                    "hook_title_ckb": "کۆمەڵگەی کوردی دابەش دەبێت",
                    "keep_block_ids": [1, 2, 3, 4, 5, 6],
                    "cold_open_block_id": -1,
                    "stat_cues": [],
                    "viral_score": 0.92,
                    "rationale_ckb": "بڕاوە",
                },
                {
                    "edit_plan_en": "Clean arc with leaked meta tail.",
                    "story_id": "clean-arc",
                    "hook_title_ckb": "چیرۆکێکی تەواو و بەهێز",
                    "keep_block_ids": [5, 6, 7, 8, 9, 10, 11],
                    "cold_open_block_id": 11,
                    "stat_cues": [],
                    "viral_score": 0.90,
                    "rationale_ckb": "تەواو",
                },
            ]
        }
        return 200, json.dumps({"choices": [{"message": {"content": json.dumps(payload)}}]})

    winners = plan_local_block_multicut_stories(
        words,
        max_stories=1,
        min_duration_ms=22_000,
        max_duration_ms=55_000,
        model_id="qwen3.8-27b-obliterated",
        transport=_tx,
    )
    assert len(winners) == 1
    assert winners[0].story_id == "clean-arc"
    # Trailing meta block 11 ('پرسیارەکە') must be trimmed and never become cold_open.
    kept_txt = " ".join(
        words[i].w
        for sp in winners[0].keep_spans
        for i in range(sp.start_word_idx, sp.end_word_idx + 1)
    )
    assert "پرسیارەکە" not in kept_txt
    assert winners[0].cold_open_span is None


def test_v19_1_multi_window_surfaces_underlying_error() -> None:
    """D-398: multi-window local planner never swallows fatal transport/model errors."""
    words = [Word(f"وشە{i}", i * 500, i * 500 + 420, 0.95) for i in range(400)]

    def _err_tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, str]:
        _ = (url, body, headers)
        return 503, "model server overloaded"

    with pytest.raises(StoryEditorError, match="HTTP 503"):
        plan_local_block_multicut_stories(
            words,
            max_stories=1,
            model_id="qwen3.8-27b-obliterated",
            transport=_err_tx,
        )
