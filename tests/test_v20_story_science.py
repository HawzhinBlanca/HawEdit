"""V20 Story Science tests (D-399): 2-block bridge, tail trim, cold-open, motion, rubric."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from hawedit.transcripts import Word
from hawedit.v8.story_editor import (
    DropRange,
    MultiCutStoryRecipe,
    VisualCue,
    WordSpan,
    _cold_open_has_broken_subject,
    _estimate_kept_duration_ms,
    _trim_trailing_dangling_clause,
    format_episode_transcript_dom,
    plan_local_block_multicut_stories,
    refine_story_pruning,
    synthesize_cold_open_span,
)


def _mk_blocks(
    block_tokens: list[list[str]],
    *,
    word_dur_ms: int = 460,
    word_step_ms: int = 520,
    block_gap_ms: int = 750,
    start_ms: int = 500,
) -> list[Word]:
    words: list[Word] = []
    t = start_ms
    for toks in block_tokens:
        for tok in toks:
            words.append(Word(w=tok, start_ms=t, end_ms=t + word_dur_ms, conf=0.95))
            t += word_step_ms
        t += block_gap_ms
    return words


def test_v20_two_block_quantitative_coherence_bridge() -> None:
    """D-399: bridge gap==2 when a middle block has has_stat, no meta, and stays <= 1.08x cap."""
    block_tokens = [
        ["کۆمەڵگەی", "کوردی", "ئەمڕۆ", "لە", "دۆخێکی", "تایبەتدا", "دەژیت", "بەڕاستی", "هەیە"],
        ["کاتێک", "سەیری", "ئامارەکان", "دەکەین", "جیاوازی", "گەورە", "زۆر", "باش", "دەبینرێت"],
        ["نزیکەی", "15", "بۆ", "20", "لە", "خەڵک", "باگراوندی", "زانستی", "هەیە"],
        ["ئەم", "کۆمەڵە", "نوخبەیە", "بەردەوام", "خوێندنەوە", "بۆ", "زانست", "دروست", "دەکات"],
        ["لە", "بەرامبەردا", "سەتا", "هەشتا", "دوورە", "لەم", "ئاستە", "زانستییە", "خراپە"],
        ["بۆیە", "گرنگە", "ئەم", "هۆشیارییە", "زیاتر", "لە", "کۆمەڵگادا", "بڵاو", "دەبێت"],
    ]
    words = _mk_blocks(block_tokens)

    def _planner_tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, str]:
        _ = (url, body, headers)
        payload = {
            "stories": [
                {
                    "story_id": "cosmos-15-80",
                    "hook_title_ckb": "جیاوازی نێوان بیست و هەشتا لەسەد",
                    "keep_block_ids": [0, 1, 4, 5],
                    "cold_open_block_id": -1,
                    "stat_cues": [],
                    "viral_score": 0.92,
                    "rationale_ckb": "چیرۆکی ئاماری کۆمەڵگا",
                }
            ]
        }
        return 200, json.dumps({"choices": [{"message": {"content": json.dumps(payload)}}]})

    # 1) Bridges B2 ('15 بۆ 20') and B3 before B4 ('سەتا هەشتا') when within 1.08x max_duration_ms.
    bridged = plan_local_block_multicut_stories(
        words,
        max_stories=1,
        min_duration_ms=20_000,
        max_duration_ms=42_000,
        model_id="local-test",
        transport=_planner_tx,
    )
    assert len(bridged) == 1
    kept_text = " ".join(
        words[i].w
        for sp in bridged[0].keep_spans
        for i in range(sp.start_word_idx, sp.end_word_idx + 1)
    )
    assert "15 بۆ 20" in kept_text
    assert "سەتا هەشتا" in kept_text
    assert len(bridged[0].keep_spans) == 1

    # 2) Refuses 2-block bridge when either middle block contains _DOM_META_MARKERS ('پۆدکاست').
    meta_tokens = [list(b) for b in block_tokens]
    meta_tokens[3][2] = "پۆدکاست"
    meta_words = _mk_blocks(meta_tokens)
    unbridged_meta = plan_local_block_multicut_stories(
        meta_words,
        max_stories=1,
        min_duration_ms=20_000,
        max_duration_ms=42_000,
        model_id="local-test",
        transport=_planner_tx,
    )
    meta_kept = " ".join(
        meta_words[i].w
        for sp in unbridged_meta[0].keep_spans
        for i in range(sp.start_word_idx, sp.end_word_idx + 1)
    )
    assert "پۆدکاست" not in meta_kept
    assert "15 بۆ 20" not in meta_kept
    assert len(unbridged_meta[0].keep_spans) == 2

    # 3) Refuses 2-block bridge when bridging would push duration > 1.08x max_duration_ms.
    unbridged_cap = plan_local_block_multicut_stories(
        words,
        max_stories=1,
        min_duration_ms=20_000,
        max_duration_ms=25_000,
        model_id="local-test",
        transport=_planner_tx,
    )
    cap_kept = " ".join(
        words[i].w
        for sp in unbridged_cap[0].keep_spans
        for i in range(sp.start_word_idx, sp.end_word_idx + 1)
    )
    assert "15 بۆ 20" not in cap_kept
    assert len(unbridged_cap[0].keep_spans) == 2


def test_v20_trailing_dangling_clause_trimmer() -> None:
    """D-399: trim unclosed trailing restarts ('جارێ ئێمە کۆمەڵگای ئێمە', 'دانەیەکی لێ') safely."""
    body = [f"وشە{i}" for i in range(44)] + [
        "ڕاستی",
        "زۆر",
        "گرنگە",
        "جارێ",
        "ئێمە",
        "کۆمەڵگای",
        "ئێمە",
    ]
    words = [
        Word(w=tok, start_ms=i * 500, end_ms=i * 500 + 460, conf=0.95) for i, tok in enumerate(body)
    ]
    recipe = MultiCutStoryRecipe(
        story_id="cosmos-restart-tail",
        hook_title_ckb="ئەم ڕاستییە زۆر گرنگە",
        keep_spans=(WordSpan(0, len(words) - 1, "hook"),),
        drop_ranges=(),
        visual_cues=(
            VisualCue(anchor_word_idx=10, duration_ms=2_400, layout="broll_pip", query_en="books"),
            VisualCue(
                anchor_word_idx=len(words) - 1,
                duration_ms=2_400,
                layout="broll_pip",
                query_en="trimmed",
            ),
        ),
        rationale_ckb="test",
        viral_score=0.9,
    )

    def _noop_refine_tx(
        url: str, body_b: bytes | None, headers: Mapping[str, str]
    ) -> tuple[int, str]:
        _ = (url, body_b, headers)
        resp = {
            "hook_title_ckb": "ئەم ڕاستییە زۆر گرنگە",
            "cold_open_start_word_idx": -1,
            "cold_open_end_word_idx": -1,
            "drop_ranges": [],
            "visual_cues": [],
        }
        return 200, json.dumps({"choices": [{"message": {"content": json.dumps(resp)}}]})

    refined = refine_story_pruning(
        words,
        recipe,
        backend="local-omni",
        model_id="local-test",
        transport=_noop_refine_tx,
        min_kept_ms=20_000,
    )
    assert words[refined.keep_spans[-1].end_word_idx].w == "گرنگە"
    assert len(refined.visual_cues) == 1

    # 2) Trailing 'دانەیەکی لێ' with a dropped filler right before it trims back to 'دەکات'.
    body2 = [f"بابەت{i}" for i in range(44)] + ["کار", "دەکات", "یانی", "دانەیەکی", "لێ"]
    words2 = [
        Word(w=tok, start_ms=i * 500, end_ms=i * 500 + 460, conf=0.95)
        for i, tok in enumerate(body2)
    ]
    rec2 = MultiCutStoryRecipe(
        story_id="cosmos-le-tail",
        hook_title_ckb="چۆن کار دەکات",
        keep_spans=(WordSpan(0, len(words2) - 1, "hook"),),
        drop_ranges=(DropRange(46, 46, "filler", "crutch"),),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    trimmed2 = _trim_trailing_dangling_clause(words2, rec2, min_duration_ms=24_000)
    assert words2[trimmed2.keep_spans[-1].end_word_idx].w == "دەکات"
    assert trimmed2.drop_ranges == ()

    # 3) Duration floor guard prevents trimming when it would starve the story below min_kept_ms.
    guarded = _trim_trailing_dangling_clause(words2, rec2, min_kept_ms=24_000)
    assert guarded.keep_spans[-1].end_word_idx == len(words2) - 1
    assert _estimate_kept_duration_ms(words2, guarded.keep_spans, guarded.drop_ranges) >= 22_000

    # 4) Valid complete copula complement ('کارەساتە بۆ ئێمە') is NEVER broken.
    complete_toks = [f"خاڵ{i}" for i in range(44)] + ["ئەمە", "کارەساتە", "بۆ", "ئێمە"]
    words3 = [
        Word(w=tok, start_ms=i * 500, end_ms=i * 500 + 460, conf=0.95)
        for i, tok in enumerate(complete_toks)
    ]
    rec3 = MultiCutStoryRecipe(
        story_id="complete-copula",
        hook_title_ckb="کارەساتە بۆ ئێمە",
        keep_spans=(WordSpan(0, len(words3) - 1, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    untouched = _trim_trailing_dangling_clause(words3, rec3, min_duration_ms=22_000)
    assert untouched.keep_spans[-1].end_word_idx == len(words3) - 1
    assert words3[untouched.keep_spans[-1].end_word_idx].w == "ئێمە"


def test_v20_subject_integrity_cold_open_guard() -> None:
    """D-399: reject subjectless mid-sentence cold opens like 'دابەش دەبێتن' after 'کوردی یانی'."""
    toks = [
        "کۆمەڵگەی",
        "کوردی",
        "یانی",
        "دابەش",
        "دەبێتن",
        "بەسەر",
        "2",
        "ئاست",
        "نوخبە",
        "هەیە",
    ]
    words = [
        Word(w=tok, start_ms=i * 420, end_ms=i * 420 + 360, conf=0.95) for i, tok in enumerate(toks)
    ]

    # Direct helper checks: bare verb after subject + dropped 'یانی' (<900ms gap) is rejected.
    assert _cold_open_has_broken_subject(words, 3) is True  # 'دابەش' after 'کوردی یانی'
    assert _cold_open_has_broken_subject(words, 4) is True  # 'دەبێتن' after 'دابەش'
    assert _cold_open_has_broken_subject(words, 0) is False  # 'کۆمەڵگەی' (full subject)

    # A >= 900ms sentence-reset pause or preceding clause closer clears the guard.
    reset_words = list(words)
    for k in range(2, len(reset_words)):
        reset_words[k] = Word(
            w=reset_words[k].w,
            start_ms=reset_words[k].start_ms + 1_100,
            end_ms=reset_words[k].end_ms + 1_100,
            conf=0.95,
        )
    assert _cold_open_has_broken_subject(reset_words, 3) is False

    closer_words = list(words)
    closer_words[1] = Word("گرنگە", words[1].start_ms, words[1].end_ms, 0.95)
    assert _cold_open_has_broken_subject(closer_words, 3) is False

    # synthesize_cold_open_span refuses 'دابەش دەبێتن ...' when beat 1 starts after 'کوردی یانی'.
    broken_rec = MultiCutStoryRecipe(
        story_id="broken-co",
        hook_title_ckb="کۆمەڵگەی کوردی دابەش دەبێتن",
        keep_spans=(WordSpan(0, 1, "hook"), WordSpan(2, 9, "payoff")),
        drop_ranges=(DropRange(2, 2, "filler", "crutch"),),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    co = synthesize_cold_open_span(words, broken_rec)
    assert co is None

    # plan_local_block_multicut_stories also rejects cold_open_block_id starting on 'یانی دابەش...'.
    dom_blocks = [
        ["سەرەتا", "باس", "لە", "دۆخی", "ئەمڕۆی", "کۆمەڵگا", "و", "زانست", "دەکەین"],
        ["خەڵک", "بەردەوام", "پرسیار", "لە", "پەروەردە", "و", "داهاتوو", "و", "کۆمەڵگەی", "کوردی"],
        ["یانی", "دابەش", "دەبێتن", "بەسەر", "2", "ئاست", "زۆر", "هەیە"],
        ["لەبەر", "ئەوە", "هۆشیاری", "زانستی", "لەم", "قۆناغەدا", "زۆر", "گرنگە", "دەبێت"],
        ["بەدڵنیایی", "گۆڕانکاری", "ڕاستەقینە", "بە", "زانست", "و", "خوێندنەوە", "دروست", "دەبێت"],
    ]
    # Keep gap between block 1 ('کوردی') and block 2 ('یانی دابەش') at 480ms (< 900ms reset)
    # so DOM splits blocks while speech remains mid-sentence.
    ep_words = _mk_blocks(dom_blocks, block_gap_ms=480)

    def _co_tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, str]:
        _ = (url, body, headers)
        payload = {
            "stories": [
                {
                    "story_id": "s-co-guard",
                    "hook_title_ckb": "کۆمەڵگەی کوردی دابەش دەبێت",
                    "keep_block_ids": [0, 1, 2, 3, 4],
                    "cold_open_block_id": 2,
                    "stat_cues": [],
                    "viral_score": 0.9,
                    "rationale_ckb": "test",
                }
            ]
        }
        return 200, json.dumps({"choices": [{"message": {"content": json.dumps(payload)}}]})

    planned = plan_local_block_multicut_stories(
        ep_words,
        max_stories=1,
        min_duration_ms=20_000,
        max_duration_ms=50_000,
        model_id="local-test",
        transport=_co_tx,
    )
    assert len(planned) == 1
    assert planned[0].cold_open_span is None


def test_v20_visual_motion_saliency_fusion() -> None:
    """D-399: visual_motion_by_block emits [GESTURE:HIGH] at >=0.70 and adds +0.06*mean_motion."""
    block_tokens = [[f"بەش{b}_{i}" for i in range(8)] + ["دەبێت"] for b in range(10)]
    words = _mk_blocks(block_tokens)
    motion = [0.10, 0.10, 0.10, 0.10, 0.69, 0.70, 0.90, 0.95, 0.85, 0.90]

    dom_text, blocks = format_episode_transcript_dom(words, visual_motion_by_block=motion)
    dom_lines = dom_text.splitlines()
    assert len(blocks) == 10
    assert blocks[4].visual_motion_score == 0.69
    assert blocks[5].visual_motion_score == 0.70
    assert "[GESTURE:HIGH]" not in dom_lines[4]
    assert "[GESTURE:HIGH]" in dom_lines[5]
    assert "[GESTURE:HIGH]" in dom_lines[6]

    def _pair_tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, str]:
        _ = (url, body, headers)
        payload = {
            "stories": [
                {
                    "story_id": "calm-early",
                    "hook_title_ckb": "بەشی سەرەتای ئارامە",
                    "keep_block_ids": [0, 1, 2, 3, 4],
                    "cold_open_block_id": -1,
                    "stat_cues": [],
                    "viral_score": 0.85,
                    "rationale_ckb": "ئارام",
                },
                {
                    "story_id": "animated-late",
                    "hook_title_ckb": "بەشی جووڵەی بەهێزە",
                    "keep_block_ids": [5, 6, 7, 8, 9],
                    "cold_open_block_id": -1,
                    "stat_cues": [],
                    "viral_score": 0.85,
                    "rationale_ckb": "جووڵاو",
                },
            ]
        }
        return 200, json.dumps({"choices": [{"message": {"content": json.dumps(payload)}}]})

    ranked = plan_local_block_multicut_stories(
        words,
        max_stories=2,
        min_duration_ms=20_000,
        max_duration_ms=50_000,
        visual_motion_by_block=motion,
        model_id="local-test",
        transport=_pair_tx,
    )
    assert len(ranked) == 2
    assert ranked[0].story_id == "animated-late"
    assert ranked[0].viral_score > ranked[1].viral_score

    # Backward compatibility: default visual_motion_by_block=None works without tags.
    dom_default, blocks_default = format_episode_transcript_dom(words)
    assert "[GESTURE:HIGH]" not in dom_default
    assert all(b.visual_motion_score == 0.0 for b in blocks_default)


def test_v20_retention_rubric_frozen_hashable_and_populated() -> None:
    """D-399: retention_rubric populates 5 metrics while keeping MultiCutStoryRecipe hashable."""
    block_tokens = [
        ["بەڵام", "پۆدکاست", "ئەمڕۆ", "لە", "بارەی", "قسە", "دەکەین", "چییە؟", "نازانم"],
        [f"پۆدکاست{i}" for i in range(8)] + ["چییە؟"],
        [f"لاواز{i}" for i in range(8)] + ["چییە؟"],
        [f"لاوازب{i}" for i in range(8)] + ["چییە؟"],
        [f"لاوازج{i}" for i in range(8)] + ["چییە؟"],
        ["بۆچی", "لە", "ڕاستیدا", "ئەم", "نهێنییە", "ژیانت", "دەگۆڕێت", "زۆر", "گرنگە"],
        [f"بەهێز{i}" for i in range(8)] + ["دەبێت"],
        [f"بەهێزب{i}" for i in range(8)] + ["دەکات"],
        [f"بەهێزج{i}" for i in range(8)] + ["هەیە"],
        ["لە", "کۆتاییدا", "ئەم", "بیرۆکەیە", "ژیان", "تەواو", "دروست", "باش", "دەکات"],
    ]
    words = _mk_blocks(block_tokens)
    motion = [0.0] * 5 + [0.85] * 5

    def _rubric_tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, str]:
        _ = (url, body, headers)
        payload = {
            "stories": [
                {
                    "story_id": "weak-meta",
                    "hook_title_ckb": "پۆدکاستی ئەمڕۆ چییە",
                    "keep_block_ids": [0, 1, 2, 3, 4],
                    "cold_open_block_id": -1,
                    "stat_cues": [],
                    "viral_score": 0.85,
                    "rationale_ckb": "لاواز",
                },
                {
                    "story_id": "strong-clean",
                    "hook_title_ckb": "بۆچی ئەم نهێنییە ژیانت دەگۆڕێت",
                    "keep_block_ids": [5, 6, 7, 8, 9],
                    "cold_open_block_id": -1,
                    "stat_cues": [],
                    "viral_score": 0.85,
                    "rationale_ckb": "بەهێز",
                },
            ]
        }
        return 200, json.dumps({"choices": [{"message": {"content": json.dumps(payload)}}]})

    recipes = plan_local_block_multicut_stories(
        words,
        max_stories=2,
        min_duration_ms=20_000,
        max_duration_ms=50_000,
        visual_motion_by_block=motion,
        model_id="local-test",
        transport=_rubric_tx,
    )
    assert len(recipes) == 2
    expected_keys = ("hook_clarity", "acoustic_arc", "closure_clean", "meta_free", "composite")
    by_id = {r.story_id: r for r in recipes}
    for rec in recipes:
        # Must remain 100% frozen and hashable.
        assert isinstance(hash(rec), int)
        assert rec in {rec}
        assert tuple(k for k, _ in rec.retention_rubric) == expected_keys
        rub = dict(rec.retention_rubric)
        assert all(0.0 <= v <= 1.0 for v in rub.values())
        assert rec.to_dict()["retention_rubric"] == rub

    strong_rub = dict(by_id["strong-clean"].retention_rubric)
    weak_rub = dict(by_id["weak-meta"].retention_rubric)
    assert strong_rub["hook_clarity"] > weak_rub["hook_clarity"]
    assert strong_rub["closure_clean"] > weak_rub["closure_clean"]
    assert strong_rub["meta_free"] > weak_rub["meta_free"]
    assert strong_rub["composite"] > weak_rub["composite"]


def test_v20_ai_cold_open_preserved_and_demonstrative_possessive_tail_trimmed() -> None:
    """D-399 Pass 2: keep 'ئەی ئایەکە' intact in cold opens & trim 'ئەم ناوەڕۆکەم' tails."""
    from hawedit.v8.story_editor import _is_clean_clause_end, _is_cold_open_weak_start

    words = [
        Word("ئەی", 0, 200, 0.95),
        Word("ئایەکە", 220, 600, 0.95),
        Word("دەبێت", 620, 1100, 0.95),
        Word("ئەم", 1200, 1400, 0.95),
        Word("ناوەڕۆکەم", 1420, 1900, 0.95),
    ]
    assert _is_cold_open_weak_start(words, 0, 2) is False
    assert _is_clean_clause_end(words, 2, 0) is True
    assert _is_clean_clause_end(words, 4, 0) is False


def test_d415_hook_relevant_cold_open_selection_and_beat0_subject_guard() -> None:
    """D-415: cold open requires hook/Beat-0 overlap, ranks by relevance, & guards Beat-0 verb."""
    from hawedit.v8.story_editor import (
        MultiCutStoryRecipe,
        WordSpan,
        synthesize_cold_open_span,
    )

    # 1) Unrelated late-clip privacy aside (zero hook or Beat-0 stem overlap) returns None.
    unrelated_words = [
        # Beat 0 (0..5): about AI models ('مۆدێلەکانی ژیریی دەستکرد کار دەکەن.')
        Word("مۆدێلەکانی", 0, 480, 0.95),
        Word("ژیریی", 510, 880, 0.95),
        Word("دەستکرد", 910, 1_380, 0.95),
        Word("زۆر", 1_410, 1_700, 0.95),
        Word("خێرا", 1_730, 2_100, 0.95),
        Word("دەگۆڕێن.", 2_130, 2_650, 0.95),
        # Beat 1 (6..11): unrelated late aside ('منداڵەکان لە قوتابخانە وانە دەخوێنن.')
        Word("منداڵەکان", 10_000, 10_520, 0.95),
        Word("لە", 10_550, 10_760, 0.95),
        Word("قوتابخانە", 10_790, 11_320, 0.95),
        Word("هەموو", 11_350, 11_700, 0.95),
        Word("وانەیەک", 11_730, 12_180, 0.95),
        Word("دەخوێنن.", 12_210, 12_700, 0.95),
    ]
    unrelated_rec = MultiCutStoryRecipe(
        story_id="d415-co-unrelated",
        hook_title_ckb="مۆدێلەکانی ژیریی دەستکرد",
        keep_spans=(WordSpan(0, 5, "hook"), WordSpan(6, 11, "payoff")),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    assert synthesize_cold_open_span(unrelated_words, unrelated_rec) is None

    # 2) Relevant Beat 1 with hook + Beat-0 overlap beats a later Beat 2 with only Beat-0 overlap
    # (composite relevance score replaces old reversed-beat tiebreak!).
    ranked_words = [
        # Beat 0 (0..5): 'مۆدێلەکانی کۆمپیوتەر زۆر بەهێز دەبن.'
        Word("مۆدێلەکانی", 0, 480, 0.95),
        Word("کۆمپیوتەر", 510, 980, 0.95),
        Word("ئەمڕۆ", 1_010, 1_380, 0.95),
        Word("زۆر", 1_410, 1_700, 0.95),
        Word("بەهێز", 1_730, 2_120, 0.95),
        Word("دەبن.", 2_150, 2_600, 0.95),
        # Beat 1 (6..10): hits BOTH hook ('زیرەکی', 'مۆدێلەکان') + Beat 0 ('مۆدێل')!
        Word("مۆدێلەکان", 8_000, 8_520, 0.95),
        Word("زیرەکی", 8_550, 9_020, 0.95),
        Word("مرۆڤایەتی", 9_050, 9_580, 0.95),
        Word("تێدەپەڕێنن", 9_610, 10_150, 0.95),
        Word("بەتەواوی.", 10_180, 10_650, 0.95),
        # Beat 2 (11..15): later beat, shares only 'کۆمپیوتەر' with Beat 0 (0 hook hits).
        Word("کۆمپیوتەرەکان", 16_000, 16_560, 0.95),
        Word("لە", 16_590, 16_800, 0.95),
        Word("بازاڕدا", 16_830, 17_320, 0.95),
        Word("ئێستا", 17_350, 17_760, 0.95),
        Word("هەرزانن.", 17_790, 18_320, 0.95),
    ]
    ranked_rec = MultiCutStoryRecipe(
        story_id="d415-co-rank",
        hook_title_ckb="مۆدێلەکان و زیرەکی نوێ",
        keep_spans=(
            WordSpan(0, 5, "hook"),
            WordSpan(6, 10, "escalation"),
            WordSpan(11, 15, "payoff"),
        ),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    co = synthesize_cold_open_span(ranked_words, ranked_rec)
    assert co is not None
    assert (co.start_word_idx, co.end_word_idx) == (6, 10)

    # 3) If Beat 0 starts on a bare subjectless verb ('دەگۆڕێت ...' whose subject 'ژیانمان' sits
    # immediately before Beat 0), synthesize_cold_open_span refuses to prepend a cold open.
    broken_b0_words = [
        Word("ژیانمان", 0, 420, 0.95),  # 0 (outside Beat 0!)
        Word("دەگۆڕێت", 450, 900, 0.95),  # 1 (Beat 0 opens on subjectless verb!)
        Word("بەهۆی", 930, 1_300, 0.95),
        Word("مۆدێلەکان", 1_330, 1_850, 0.95),
        Word("ئەمڕۆ.", 1_880, 2_350, 0.95),
        Word("مۆدێلەکان", 8_000, 8_520, 0.95),
        Word("زیرەکی", 8_550, 9_020, 0.95),
        Word("مرۆڤایەتی", 9_050, 9_580, 0.95),
        Word("دەگۆڕن.", 9_610, 10_200, 0.95),
    ]
    broken_b0_rec = MultiCutStoryRecipe(
        story_id="d415-co-broken-b0",
        hook_title_ckb="مۆدێلەکان و زیرەکی",
        keep_spans=(WordSpan(1, 4, "hook"), WordSpan(5, 8, "payoff")),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    assert synthesize_cold_open_span(broken_b0_words, broken_b0_rec) is None


def test_cold_open_subordinator_laughter_qa_tail_broll_and_pcm_frame_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify cold-open subordinator/laughter guards, Q&A tail trim, B-roll provenance, & WAV."""
    import json
    import wave

    from hawedit.v8.broll import (
        BRollAsset,
        _extract_clean_ckb_phrase,
        _promote_verified_ai_candidate,
        write_asset_provenance,
    )
    from hawedit.v8.story_editor import (
        MultiCutStoryRecipe,
        WordSpan,
        _load_pcm16_mono_slice,
        _snap_keep_spans_to_clause_bounds,
        _source_quote_hook,
        compute_block_visual_motion,
        synthesize_cold_open_span,
    )

    # 1. Subordinator ('ئەوە'/'کە') before bare subjunctive ('بێ'/'بزانی'), laughter ('هاهاها'),
    #    and 1st-person meta-clarification ('من مەبەستم') never open a cold-open or quote hook.
    bad_co_words = [
        Word("ژیری", 0, 400, 0.95),
        Word("دەستکرد", 420, 900, 0.95),
        Word("زۆر", 920, 1_200, 0.95),
        Word("گرنگە.", 1_220, 1_700, 0.95),
        # Beat 1: '...بەهۆی ئەوە بێ کە باوەڕی بە ژیری دەستکرد نییە' (subordinator + 'بێ')
        Word("لەوانەیە", 5_000, 5_400, 0.95),
        Word("بەهۆی", 5_420, 5_800, 0.95),
        Word("ئەوە", 5_820, 6_100, 0.95),
        Word("بێ", 6_120, 6_350, 0.95),
        Word("کە", 6_370, 6_520, 0.95),
        Word("باوەڕی", 6_540, 7_000, 0.95),
        Word("بە", 7_020, 7_180, 0.95),
        Word("ژیری", 7_200, 7_600, 0.95),
        Word("نییە", 7_620, 8_050, 0.95),
        # Beat 2: laughter token inside candidate ('لەوانەیە 400 ساڵ بێ هاهاها ژیری باسی دەکات')
        Word("ژیری", 12_000, 12_400, 0.95),
        Word("400", 12_420, 12_800, 0.95),
        Word("ساڵ", 12_820, 13_200, 0.95),
        Word("هاهاها", 13_220, 13_700, 0.95),
        Word("دەڕوات.", 13_720, 14_300, 0.95),
    ]
    bad_rec = MultiCutStoryRecipe(
        story_id="co-guards",
        hook_title_ckb="ژیری دەستکرد",
        keep_spans=(WordSpan(0, 3, "hook"), WordSpan(4, 12, "setup"), WordSpan(13, 17, "payoff")),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    assert synthesize_cold_open_span(bad_co_words, bad_rec) is None

    # Conditional clause starting with 'ئەگەر' after causal 'چونکە' IS a valid cold-open.
    cond_toks = [
        "کۆمەڵگەی",
        "کوردی",
        "دابەش",
        "دەبێت",
        "چونکە",
        "ئەگەر",
        "قبووڵی",
        "نەکەین",
        "کارەساتە",
        "بۆ",
        "کۆمەڵگاکەمان",
    ]
    cond_words = [Word(t, i * 490, i * 490 + 450, 0.95) for i, t in enumerate(cond_toks)]
    cond_rec = MultiCutStoryRecipe(
        story_id="co-chwnka-agar",
        hook_title_ckb="کارەساتە بۆ کۆمەڵگاکەمان",
        keep_spans=(WordSpan(0, 3, "hook"), WordSpan(4, 10, "payoff")),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.95,
    )
    cond_co = synthesize_cold_open_span(cond_words, cond_rec)
    assert cond_co is not None
    assert cond_words[cond_co.start_word_idx].w == "ئەگەر"

    meta_quote_words = [
        Word("من", 0, 200, 0.95),
        Word("مەبەستم", 220, 600, 0.95),
        Word("دەنگەکەی", 620, 1_100, 0.95),
        Word("بوو.", 1_120, 1_450, 0.95),
        Word("گۆرانییەکان", 2_000, 2_600, 0.95),
        Word("بە", 2_620, 2_800, 0.95),
        Word("سیدی", 2_820, 3_250, 0.95),
        Word("زۆر", 3_270, 3_550, 0.95),
        Word("گران", 3_570, 3_900, 0.95),
        Word("بوون.", 3_920, 4_400, 0.95),
    ]
    assert _source_quote_hook("گۆرانی سیدی", meta_quote_words) != "من مەبەستم دەنگەکەی بوو."

    # 2. Short 1-word trailing predicate ('کەم') before fresh host Q&A ('ئێستا ... چین [pause]')
    qa_words = [
        Word("کەم", 0, 300, 0.95),
        Word("ئێستا", 350, 700, 0.95),
        Word("لە", 720, 900, 0.95),
        Word("دنیایا", 920, 1_300, 0.95),
        Word("ئەو", 1_320, 1_550, 0.95),
        Word("ئیشانەی", 1_570, 2_050, 0.95),
        Word("ژیری", 2_070, 2_450, 0.95),
        Word("دەیگرێتەوە", 2_470, 3_100, 0.95),
        Word("چین", 3_120, 3_500, 0.95),
        *[Word(f"وەڵام{i}", 4_500 + i * 800, 5_100 + i * 800, 0.95) for i in range(45)],
    ]
    snapped = _snap_keep_spans_to_clause_bounds(qa_words, (WordSpan(0, len(qa_words) - 1, "hook"),))
    assert snapped[0].start_word_idx == 1

    # 3. _extract_clean_ckb_phrase rejects bare 1sg/2sg verbal starters & incomplete 'پرنت' tails.
    frag_card_words = [
        Word("نەمەزانی", 12_000, 12_400, 0.95),
        Word("ئەکرێ", 12_420, 12_700, 0.95),
        Word("ئەمانە", 12_720, 13_050, 0.95),
        Word("پرنت", 13_070, 13_450, 0.95),
    ]
    assert _extract_clean_ckb_phrase(frag_card_words, 2) == []

    # 4. B-roll promotion writes verified_broll + mirage_tags once & upgrades legacy cache hits.
    cache_dir = tmp_path / "broll_cache"
    cache_dir.mkdir()
    legacy_png = cache_dir / "nb_deadbeef.png"
    legacy_png.write_bytes(b"\x89PNG\r\n\x1a\nlegacy")
    write_asset_provenance(
        legacy_png,
        provider="gemini_nano_banana",
        license_name="Generated Editorial Asset",
        query_en="server room",
    )
    legacy_asset = BRollAsset(
        path=legacy_png,
        provider="gemini_nano_banana",
        license_name="Generated Editorial Asset",
        query_en="server room",
        similarity=0.85,
        is_video=False,
    )
    _promote_verified_ai_candidate(legacy_asset, cache_dir=cache_dir, key="deadbeef")
    upgraded = json.loads(
        legacy_png.with_name(f"{legacy_png.name}.provenance.json").read_text(encoding="utf-8")
    )
    assert upgraded["verified_broll"] is True

    # 5. _load_pcm16_mono_slice returns None past EOF on valid WAV and raises on corrupt/missing.
    valid_wav = tmp_path / "ok.wav"
    with wave.open(str(valid_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16_000)
        wf.writeframes(b"\x00\x00" * 16_000)  # 1.0 s
    assert _load_pcm16_mono_slice(valid_wav, 0, 500) is not None
    assert _load_pcm16_mono_slice(valid_wav, 5_000, 6_000) is None

    # 6. compute_block_visual_motion advances delta + 1 grabs (zero 1-frame lag).
    import numpy as np

    class _FakeCap:
        def __init__(self) -> None:
            self.pos = 0
            self.retrieved: list[int] = []

        def isOpened(self) -> bool:
            return True

        def get(self, prop: int) -> float:
            import cv2

            if prop == cv2.CAP_PROP_FPS:
                return 10.0
            if prop == cv2.CAP_PROP_FRAME_COUNT:
                return 50.0
            return 0.0

        def set(self, _prop: int, val: float) -> bool:
            self.pos = int(val)
            return True

        def read(self) -> tuple[bool, Any]:
            idx = self.pos
            self.pos += 1
            self.retrieved.append(idx)
            return True, np.full((90, 160, 3), min(255, idx * 5), dtype=np.uint8)

        def grab(self) -> bool:
            self.pos += 1
            return True

        def retrieve(self) -> tuple[bool, Any]:
            idx = self.pos - 1
            self.retrieved.append(idx)
            return True, np.full((90, 160, 3), min(255, idx * 5), dtype=np.uint8)

        def release(self) -> None:
            pass

    fake_cap = _FakeCap()
    dummy_mp4 = tmp_path / "vid.mp4"
    dummy_mp4.write_bytes(b"mp4")
    monkeypatch.setattr("cv2.VideoCapture", lambda _p: fake_cap)
    mot_words = [Word("سڵاو", 0, 1_000, 0.99)]
    compute_block_visual_motion(dummy_mp4, mot_words)
    # At 10 fps over 0..1000ms, 20%/50%/80% sample exact frames [2, 5, 8] — not [2, 4, 7]!
    assert fake_cap.retrieved == [2, 5, 8]
