"""Stage-2 Track B (`s2-story-craft`) tests: quarantine killers, cards/hooks, NLE, RAM."""

from __future__ import annotations

import base64
import json
import math
import wave
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from hawedit.transcripts import Word
from hawedit.v8.asd import ActiveSpeakerScore, FaceDetectionFrame, LockedShotCrop
from hawedit.v8.broll import (
    extract_kurdish_insight_callouts,
    resolve_visual_cues_to_broll,
)
from hawedit.v8.director import DEFAULT_GEMINI_TEXT_TIMEOUT_S
from hawedit.v8.editorial_polish import (
    _normalize_card_kicker,
    is_echo_or_weak_hook,
    is_stronger_hook,
    polish_clip_editorial_ckb,
    should_keep_semantic_hook,
)
from hawedit.v8.nle_export import export_nle_project
from hawedit.v8.schema import VisualInterrupt
from hawedit.v8.story_editor import (
    MultiCutStoryRecipe,
    VisualCue,
    WordSpan,
    compile_story_to_assembly_spans,
)
from hawedit.v8.tiktok_subs import (
    chunks_to_srt_sentences,
    dedup_proclitic_stutter_words,
    pace_viral_captions,
)
from hawedit.v8.visual_aware import (
    ShotVisualProfile,
    analyze_shot_visual_profiles,
    measure_hand_motion_saliency,
)
from hawedit.visual_saliency import solve_overlay_card_placements


def _write_speech_and_silence_wav(
    path: Path,
    duration_ms: int,
    speech_spans_ms: list[tuple[int, int]],
    *,
    sr: int = 16_000,
) -> None:
    total = int(round(duration_ms * sr / 1000.0))
    buf = np.zeros(total, dtype=np.int16)
    t = np.arange(total, dtype=np.float32) / float(sr)
    tone = (np.sin(2.0 * math.pi * 240.0 * t) * 14_000.0).astype(np.int16)
    for s_ms, e_ms in speech_spans_ms:
        i0 = max(0, min(total, int(round(s_ms * sr / 1000.0))))
        i1 = max(i0, min(total, int(round(e_ms * sr / 1000.0))))
        buf[i0:i1] = tone[i0:i1]
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(buf.tobytes())


def _build_run_words(
    tokens: list[str],
    *,
    start_ms: int,
    word_dur_ms: int = 280,
    intra_gap_ms: int = 40,
) -> list[Word]:
    out: list[Word] = []
    cur = start_ms
    for tok in tokens:
        out.append(Word(w=tok, start_ms=cur, end_ms=cur + word_dur_ms, conf=0.96))
        cur += word_dur_ms + intra_gap_ms
    return out


# ---------------------------------------------------------------------------
# 1. Story coalescing ceiling: 1,444 ms gap must NOT coalesce into all_protected
# ---------------------------------------------------------------------------


def test_s2_story_coalescing_rejects_1444ms_gap_and_coalesces_under_1150ms(
    tmp_path: Path,
) -> None:
    """D-415 R5 ceiling: 1,444 ms pause is NOT coalesced into all_protected; <1,150 ms IS."""

    def _assemble_with_gap(gap_ms: int, wav_name: str) -> tuple[Any, list[Word]]:
        left = _build_run_words(
            ["ئەمڕۆ", "باسی", "تەکنەلۆژیای", "نوێ", "دەکەین", "کە", "بازاڕی", "گۆڕیوە."],
            start_ms=500,
        )
        mid_start = left[-1].end_ms + gap_ms
        # Short interior run (< 1,100 ms speech span) that triggers D-415 R5 coalescing check.
        mid = _build_run_words(["بەڵام", "گرنگە."], start_ms=mid_start, word_dur_ms=260)
        right_start = mid[-1].end_ms + gap_ms
        right = _build_run_words(
            ["چونکە", "داهاتووی", "کار", "لەسەر", "ئەم", "بنەمایە", "دروست", "دەبێت."],
            start_ms=right_start,
        )
        words = [*left, *mid, *right]
        dur_ms = words[-1].end_ms + 1_000
        wav = tmp_path / wav_name
        _write_speech_and_silence_wav(wav, dur_ms, [(w.start_ms, w.end_ms) for w in words])
        recipe = MultiCutStoryRecipe(
            story_id=f"gap-{gap_ms}",
            hook_title_ckb="داهاتووی تەکنەلۆژیا چۆن دەگۆڕێت؟",
            keep_spans=(WordSpan(0, len(words) - 1, "setup"),),
            drop_ranges=(),
            visual_cues=(),
            rationale_ckb="بەهێز",
            viral_score=0.88,
        )
        plan = compile_story_to_assembly_spans(
            words,
            recipe,
            audio_wav=wav,
            max_internal_pause_ms=750,
            target_pause_ms=220,
            auto_prune_fillers=False,
        )
        return plan, words

    plan_1444, _ = _assemble_with_gap(1_444, "gap_1444.wav")
    out_gaps_1444 = [
        plan_1444.remapped_words[i + 1].start_ms - plan_1444.remapped_words[i].end_ms
        for i in range(len(plan_1444.remapped_words) - 1)
    ]
    # 1,444 ms pause was NOT protected/coalesced -> silence cut keeps every output gap << 1,500 ms.
    assert max(out_gaps_1444) < 1_150, f"1,444 ms gap leaked unexcised: {max(out_gaps_1444)} ms"
    assert len(plan_1444.assembly_spans) >= 3

    plan_900, _ = _assemble_with_gap(900, "gap_900.wav")
    out_gaps_900 = [
        plan_900.remapped_words[i + 1].start_ms - plan_900.remapped_words[i].end_ms
        for i in range(len(plan_900.remapped_words) - 1)
    ]
    # A < 1,150 ms clean gap around an interior micro-run still coalesces cleanly (no chop).
    assert any(850 <= g <= 950 for g in out_gaps_900), out_gaps_900
    assert len(plan_900.assembly_spans) < len(plan_1444.assembly_spans)


# ---------------------------------------------------------------------------
# 2. Canonical proclitic stutter dedup + soft-break < 160 ms flash cue rescue
# ---------------------------------------------------------------------------


def test_s2_dedup_proclitic_stutter_words_canonical_parity() -> None:
    """Bit 3 parity: 'لە لە' collapses on canonical Word list so .words.json == .v8.srt."""
    raw = (
        Word("ئێمە", 0, 260, 0.96),
        Word("لە", 290, 420, 0.91),
        Word("لە", 450, 590, 0.95),
        Word("بازاڕدا", 620, 1_050, 0.97),
        Word("زۆر", 1_090, 1_300, 0.96),
        Word("زۆر", 1_330, 1_550, 0.96),  # Non-proclitic emphatic double must stay!
        Word("باشە.", 1_580, 1_960, 0.96),
    )
    deduped = dedup_proclitic_stutter_words(raw)
    assert [w.w for w in deduped] == ["ئێمە", "لە", "بازاڕدا", "زۆر", "زۆر", "باشە."]
    assert deduped[1].start_ms == 290
    assert deduped[1].end_ms == 590
    assert deduped[1].conf == pytest.approx(0.95)

    # Hard cut between two proclitics preserves both tokens.
    split_proclitics = dedup_proclitic_stutter_words(raw, hard_breaks_ms=(435,))
    assert len(split_proclitics) == len(raw)

    # Downstream paced SRT sentences match canonical word count 1:1 (Bit 3 = 100%).
    chunks = pace_viral_captions(deduped, duration_ms=2_400)
    srt_sents = chunks_to_srt_sentences(chunks, deduped)
    srt_tokens = [w.w for s in srt_sents for w in s.words]
    assert srt_tokens == [w.w for w in deduped]


def test_s2_pace_viral_captions_soft_break_rescues_140ms_pesh_flash() -> None:
    """cand-07 regression: 140 ms single-word 'پێش' rescues across soft_breaks_ms, never hard."""
    # Case A: 140 ms 'پێش' right before soft break at 2,530 ms -> merges cleanly across soft break.
    words_mergeable = (
        Word("یەکەم", 1_200, 1_550, 0.96),
        Word("دووەم", 1_570, 1_920, 0.96),
        Word("سێیەم", 1_940, 2_370, 0.96),
        Word("پێش", 2_390, 2_530, 0.95),  # 140 ms single-word cue pinned before soft break!
        Word("ئەوەی", 2_540, 2_920, 0.96),
        Word("بڵاوی", 2_940, 3_320, 0.96),
    )
    paced_soft = pace_viral_captions(
        words_mergeable,
        duration_ms=4_000,
        hard_breaks_ms=(2_380,),
        soft_breaks_ms=(2_535,),
    )
    assert all((c.end_ms - c.start_ms) >= 160 for c in paced_soft), paced_soft
    assert all(not (c.start_ms < 2_380 < c.end_ms) for c in paced_soft), paced_soft

    # Case B: Unmergeable 3-word atomic numeral neighbor across soft break still rescues >= 160 ms.
    words_atomic = (
        Word("تەنیا", 1_500, 2_100, 0.96),
        Word("پێش", 2_390, 2_530, 0.95),  # 140 ms between hard break 2380 and soft break 2535
        Word("100", 2_540, 2_820, 0.97),
        Word("ملیۆن", 2_840, 3_180, 0.97),
        Word("دۆلار", 3_200, 3_620, 0.97),
    )
    paced_atomic = pace_viral_captions(
        words_atomic,
        duration_ms=4_200,
        hard_breaks_ms=(2_380,),
        soft_breaks_ms=(2_535,),
    )
    assert all((c.end_ms - c.start_ms) >= 160 for c in paced_atomic), paced_atomic
    assert all(not (c.start_ms < 2_380 < c.end_ms) for c in paced_atomic), paced_atomic

    # Negative control: true hard_breaks_ms are NEVER crossed by a cue span.
    paced_hard = pace_viral_captions(
        words_mergeable,
        duration_ms=4_000,
        hard_breaks_ms=(2_380, 2_535),
    )
    assert all(not (c.start_ms < 2_535 < c.end_ms) for c in paced_hard), paced_hard


# ---------------------------------------------------------------------------
# 3. Close-up card corner relocation, topical kickers, hook strength, timeout, B-roll
# ---------------------------------------------------------------------------


def test_s2_closeup_chest_insight_stat_and_compact_vs_relocate_to_corners() -> None:
    """Close-up (face_share >= 0.22) relocates chest insight/stat/compact-VS to corner slots."""
    crop_center = (
        LockedShotCrop(
            start_ms=0,
            end_ms=20_000,
            focus_x_px=1920,
            face_center_y_px=720,
            face_height_px=550,  # 550 / 2160 = 0.255 >= 0.22
            active_track_id=1,
        ),
    )
    prof_hands = (
        ShotVisualProfile(
            start_ms=0,
            end_ms=20_000,
            shot_scale="closeup",
            track_ids=(1,),
            dual_active_banter=False,
            hand_motion_energy=0.18,
            safe_overlay_zone="top_pip",
        ),
    )
    cards = (
        VisualInterrupt(5_000, 7_700, "مەترسی | وەرگێڕان لە مەترسیدایە", "chest"),
        VisualInterrupt(9_000, 11_700, "VS:جیاوازی | مەقەس و شریت ;; مۆنتاژی مۆبایل", "chest"),
        VisualInterrupt(13_000, 15_700, "TIMELINE:مێژوو | 1990 ;; 2026", "chest"),
    )
    placed, decisions = solve_overlay_card_placements(
        cards,
        (),
        shot_profiles=prof_hands,
        locked_crops=crop_center,
        source_height=2160,
        source_width=3840,
        hook_window_ms=(0, 3_000),
    )
    assert len(placed) == 2
    assert placed[0].position == "upper_left"
    assert placed[1].position == "upper_left"
    assert decisions[0].action == "relocated"
    assert decisions[1].action == "relocated"
    assert decisions[2].action == "suppressed"
    assert "wide_structured_card_exceeds_corner_badge" in decisions[2].colliding_regions

    # Left-shifted face near left edge routes chest insight card cleanly to upper_right!
    crop_left = (
        LockedShotCrop(
            start_ms=0,
            end_ms=20_000,
            focus_x_px=520,
            face_center_y_px=720,
            face_height_px=550,
            active_track_id=1,
        ),
    )
    placed_r, dec_r = solve_overlay_card_placements(
        (cards[0],),
        (),
        shot_profiles=prof_hands,
        locked_crops=crop_left,
        source_height=2160,
        source_width=3840,
        hook_window_ms=(0, 3_000),
    )
    assert len(placed_r) == 1
    assert placed_r[0].position == "upper_right"
    assert dec_r[0].action == "relocated"


def test_s2_normalize_card_kicker_preserves_topical_sorani_kickers() -> None:
    """Topical 1-3 word Sorani kickers survive instead of collapsing to 'خاڵی سەرەکی'."""
    for kicker in (
        "ئامار",
        "هۆکار",
        "چارەسەر",
        "مەترسی",
        "نهێنی",
        "ژمارە",
        "تایبەت",
        "ئاگاداری",
        "داهاتوو",
        "بەراورد",
        "مەترسی تەکنەلۆژیا",
        "داهاتووی کارەکان",
    ):
        assert _normalize_card_kicker(kicker, "insight", set(), language="ckb") == kicker

    # Garbled ASR token or unclosed ezafe still falls back cleanly.
    assert _normalize_card_kicker("مەستشانەی", "insight", {"مەستشانەی"}) == "خاڵی سەرەکی"
    assert _normalize_card_kicker("مەترسییەکی", "insight", set()) == "خاڵی سەرەکی"

    # End-to-end polish_clip_editorial_ckb preserves topical 1-word kicker on insight card.
    words = _build_run_words(
        [
            "ئەمڕۆ",
            "باسی",
            "وەرگێڕان",
            "لە",
            "سەردەمی",
            "ژیری",
            "دەستکرددا",
            "دەکەین",
            "و",
            "دەبینین",
            "چۆن",
            "ئەم",
            "پیشەیە",
            "لە",
            "مەترسیدایە",
            "بۆ",
            "داهاتوو.",
        ],
        start_ms=0,
        word_dur_ms=550,
        intra_gap_ms=80,
    )

    def _polish_tx(
        _url: str, _body: bytes | None, _headers: Mapping[str, str]
    ) -> tuple[int, bytes]:
        payload = {
            "hook_title_ckb": "ئایا ژیری دەستکرد جێی وەرگێڕان دەگرێتەوە؟",
            "word_repairs": [],
            "insight_cards": [
                {
                    "anchor_word_idx": 12,
                    "card_type": "insight",
                    "kicker_ckb": "مەترسی",
                    "headline_ckb": "وەرگێڕان لە مەترسیدایە",
                    "stat_hero": "",
                    "bullets_ckb": [],
                }
            ],
            "visual_cues": [],
        }
        return 200, json.dumps(
            {"choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}]}
        ).encode("utf-8")

    res = polish_clip_editorial_ckb(
        words,
        duration_ms=16_000,
        backend="local-omni",
        model_id="test-model",
        transport=_polish_tx,
    )
    assert len(res.insight_interrupts) == 1
    assert res.insight_interrupts[0].text_ckb == "مەترسی | وەرگێڕان لە مەترسیدایە"


def test_s2_hook_validator_and_should_keep_semantic_hook() -> None:
    """Rejects unpunctuated Kurdish interrogatives and protects richer Story Architect hooks."""
    opening = _build_run_words(["ئەگەر", "ئێستا", "سەیری", "کەی", "لە", "کۆندا"], start_ms=0)

    # r07 weak 4-word unpunctuated interrogative fragment MUST be rejected.
    bad_r07, reason_r07 = is_echo_or_weak_hook("کەت و ئێدیت چۆن کراوە", opening)
    assert bad_r07 is True
    assert reason_r07 == "unpunctuated_interrogative_hook"

    for unpunct_q in (
        "بۆچی ژیری دەستکرد دواکەوتووە",
        "کێ پارە پەیدا دەکات",
        "کام مۆبایل باشترینە",
        "ئایا ژیری دەستکرد جێت دەگرێتەوە",
    ):
        is_bad, reason = is_echo_or_weak_hook(unpunct_q, opening)
        assert is_bad is True and reason == "unpunctuated_interrogative_hook"

    # Properly punctuated interrogatives & 'لە ... بۆ ...!' transformation hooks PASS.
    assert is_echo_or_weak_hook("لە مەقەس و شریتەوە بۆ مۆبایل!", opening) == (False, "")
    assert is_echo_or_weak_hook("بۆچی ژیری دەستکرد دواکەوتووە؟", opening) == (False, "")
    assert is_echo_or_weak_hook("چۆن بە کۆدی یاری و سیدی پارەم پەیداکرد!", opening) == (
        False,
        "",
    )

    # Rich Story Architect hook beats weaker 3-4 word polish hook.
    rich_sem = "لە مەقەس و شریتەوە بۆ مۆبایل!"
    assert should_keep_semantic_hook(rich_sem, "کەت و ئێدیت چۆن کراوە", opening) is True
    assert should_keep_semantic_hook(rich_sem, "مۆنتاژی ڤیدیۆی سەردەم", opening) is True
    assert is_stronger_hook(rich_sem, "مۆنتاژی ڤیدیۆی سەردەم") is True
    assert is_stronger_hook("مۆنتاژی ڤیدیۆی سەردەم", rich_sem) is False

    # Genuinely stronger polish hook upgrades a flat 3-word semantic hook.
    assert (
        should_keep_semantic_hook(
            "مۆنتاژی ڤیدیۆی سەردەم", "بۆچی مۆنتاژی مۆبایل سینەمای گۆڕی؟", opening
        )
        is False
    )

    # Echo semantic hook is NEVER kept when polish provides a valid curiosity hook.
    echo_sem = "ئەگەر ئێستا سەیری کەی لە کۆندا"
    assert should_keep_semantic_hook(echo_sem, rich_sem, opening) is False

    # polish_clip_editorial_ckb itself refuses to downgrade rich current_hook_ckb.
    clip_words = _build_run_words(
        [
            "ئەگەر",
            "ئێستا",
            "سەیری",
            "کەی",
            "لە",
            "کۆندا",
            "بە",
            "مەقەس",
            "و",
            "شریت",
            "کەت",
            "و",
            "ئێدیت",
            "کراوە",
            "تا",
            "ئەمڕۆ",
            "گەیشتە",
            "مۆبایل.",
        ],
        start_ms=0,
    )

    def _weak_hook_tx(
        _url: str, _body: bytes | None, _headers: Mapping[str, str]
    ) -> tuple[int, bytes]:
        payload = {
            "hook_title_ckb": "کەت و ئێدیت چۆن کراوە",
            "word_repairs": [],
            "insight_cards": [],
            "visual_cues": [],
        }
        return 200, json.dumps(
            {"choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}]}
        ).encode("utf-8")

    res = polish_clip_editorial_ckb(
        clip_words,
        duration_ms=14_000,
        current_hook_ckb=rich_sem,
        backend="local-omni",
        model_id="test-model",
        transport=_weak_hook_tx,
    )
    assert res.hook_synthesized is False
    assert res.hook_title_ckb == rich_sem


def test_s2_director_timeout_and_broll_blocked_windows_cap_and_kickers(
    tmp_path: Path,
) -> None:
    """Verify 35s text timeout, blocked_windows_ms pre-AI skip, max_ai_images=2 cap, & kickers."""
    assert DEFAULT_GEMINI_TEXT_TIMEOUT_S == 35.0

    # Minimal valid 1x1 PNG encoded in base64 for fake Gemini image generation.
    png_b64 = base64.b64encode(
        cv2.imencode(".png", np.full((8, 8, 3), 120, dtype=np.uint8))[1].tobytes()
    ).decode("ascii")
    ai_calls: list[str] = []

    def _ai_tx(url: str, body: bytes | None, _headers: Mapping[str, str]) -> tuple[int, bytes]:
        ai_calls.append(url)
        _ = body
        resp = {
            "candidates": [
                {"content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": png_b64}}]}}
            ]
        }
        return 200, json.dumps(resp).encode("utf-8")

    cues = (
        VisualCue(anchor_word_idx=0, duration_ms=2_400, layout="broll_pip", query_en="split cue"),
        VisualCue(
            anchor_word_idx=1, duration_ms=2_400, layout="broll_fullscreen", query_en="cue a"
        ),
        VisualCue(
            anchor_word_idx=2, duration_ms=2_400, layout="broll_fullscreen", query_en="cue b"
        ),
        VisualCue(
            anchor_word_idx=3, duration_ms=2_400, layout="broll_fullscreen", query_en="cue c"
        ),
    )
    word_map = {0: 5_000, 1: 11_000, 2: 17_000, 3: 23_000}
    items, _stats = resolve_visual_cues_to_broll(
        cues,
        word_map,
        duration_ms=30_000,
        cache_dir=tmp_path / "broll_cache",
        enable_web_stock=False,
        enable_ai_images=True,
        blocked_windows_ms=((4_500, 8_000),),
        verify_with_gemini=False,
        api_key="test-key",
        transport=_ai_tx,
    )
    # Cue 0 overlapped blocked_windows_ms [4500..8000] and was skipped pre-AI;
    # cues 1..3 were capped by default max_ai_images=2 -> exactly 2 AI calls!
    assert len(ai_calls) == 2
    assert len(items) == 2
    assert all(it.start_ms >= 11_000 for it in items)

    # extract_kurdish_insight_callouts derives topic-appropriate kickers instead of generic repeat.
    risk_words = _build_run_words(
        ["سەرەتا", "باس", "وەرگێڕان", "گەورە", "مەترسی", "سەرەکییە", "بۆ", "بازاڕ"],
        start_ms=14_000,
        word_dur_ms=420,
    )
    risk_cards = extract_kurdish_insight_callouts(risk_words, duration_ms=30_000, max_cards=1)
    assert len(risk_cards) == 1
    assert risk_cards[0].text_ckb.startswith("ئاگاداری گرنگ | ")

    fact_words = _build_run_words(
        ["سەرەتا", "ڕاستی", "گەورەی", "داهاتوو", "جیاوازییەکی", "گرینگە"],
        start_ms=14_000,
        word_dur_ms=420,
    )
    fact_cards = extract_kurdish_insight_callouts(fact_words, duration_ms=30_000, max_cards=1)
    assert len(fact_cards) == 1
    assert fact_cards[0].text_ckb.startswith("ڕاستی گرنگ | ")

    stat_words = _build_run_words(
        ["سەرەتا", "ئامار", "ملیۆن", "بەکارهێنەر", "دەرکەوتووە"],
        start_ms=14_000,
        word_dur_ms=420,
    )
    stat_cards = extract_kurdish_insight_callouts(stat_words, duration_ms=30_000, max_cards=1)
    assert len(stat_cards) == 1
    assert stat_cards[0].text_ckb.startswith("ئاماری گرنگ | ")

    note_words = _build_run_words(
        ["سەرەتا", "مۆبایلەکە", "وردەوردە", "تەنک", "دەبێتەوە"],
        start_ms=14_000,
        word_dur_ms=420,
    )
    note_cards = extract_kurdish_insight_callouts(note_words, duration_ms=30_000, max_cards=1)
    assert len(note_cards) == 1
    assert note_cards[0].text_ckb.startswith("تێبینی گرنگ | ")


# ---------------------------------------------------------------------------
# 4. NLE export auto-loads punches, J/L cuts, and LUT from .words.json
# ---------------------------------------------------------------------------


def test_s2_nle_export_autoloads_punches_jl_cuts_and_lut_from_words_json(
    tmp_path: Path,
) -> None:
    """Zero-kwarg export_nle_project loads punches, J/L cuts, and LUT directly from .words.json."""
    clip_id = "s2-autoload"
    clean_mp4 = tmp_path / f"{clip_id}.v8.clean.mp4"
    clean_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42clean")
    lut_file = tmp_path / "studio_warm.cube"
    lut_file.write_text("LUT_3D_SIZE 2\n", encoding="utf-8")

    words_meta = {
        "schema_version": 1,
        "clip_id": clip_id,
        "duration_ms": 10_000,
        "fps": 25.0,
        "width": 1080,
        "height": 1920,
        "seam_cuts_ms": [5_000],
        "lut_path": str(lut_file),
        "nle_camera_punches": [
            {
                "start_ms": 1_000,
                "end_ms": 3_000,
                "scale_start": 1.0,
                "scale_end": 1.14,
                "kind": "punch_cut",
            }
        ],
        "nle_jl_cut_offsets_ms": [{"cut_ms": 5_000, "offset_ms": -320}],
        "words": [
            {"w": "سڵاو", "start_ms": 200, "end_ms": 800, "conf": 0.98},
            {"w": "کوردستان", "start_ms": 900, "end_ms": 1_800, "conf": 0.98},
            {"w": "داهاتوو", "start_ms": 5_200, "end_ms": 6_400, "conf": 0.98},
        ],
    }
    (tmp_path / f"{clip_id}.words.json").write_text(
        json.dumps(words_meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (tmp_path / f"{clip_id}.director.json").write_text(
        json.dumps({"clip_id": clip_id, "hook_title_ckb": "داهاتووی تەکنەلۆژیا؟"}),
        encoding="utf-8",
    )

    # 1. Premiere FCP7 XML (zero extra kwargs!)
    prem_res = export_nle_project(clean_mp4, fmt="premiere", out_dir=tmp_path / "out_prem")
    prem_xml = prem_res.output_path.read_text(encoding="utf-8")
    assert "studio_warm.cube" in prem_xml
    assert "114" in prem_xml  # 1.14 * 100 scale keyframe
    prem_root = ET.fromstring(prem_xml)
    audio_clips = prem_root.findall(".//audio/track/clipitem")
    assert len(audio_clips) == 2
    # Segment 0 video ends at frame 125 (5000 ms @ 25 fps); J-cut -320 ms (-8 frames) -> 117!
    assert int(audio_clips[0].findtext("end") or "0") == 117
    assert int(audio_clips[1].findtext("start") or "0") == 117

    # 2. FCPXML (zero extra kwargs!)
    fcpx_res = export_nle_project(clean_mp4, fmt="fcpxml", out_dir=tmp_path / "out_fcpx")
    fcpx_xml = fcpx_res.output_path.read_text(encoding="utf-8")
    assert "studio_warm.cube" in fcpx_xml
    assert "1.14" in fcpx_xml
    assert "audioStart=" in fcpx_xml

    # 3. CapCut ZIP (zero extra kwargs!)
    cc_res = export_nle_project(clean_mp4, fmt="capcut", out_dir=tmp_path / "out_cc")
    with zipfile.ZipFile(cc_res.output_path) as zf:
        draft = json.loads(zf.read("draft_content.json").decode("utf-8"))
    assert len(draft["materials"]["effects"]) >= 1
    assert any("studio_warm.cube" in str(e) for e in draft["materials"]["effects"])
    video_tracks = [t for t in draft["tracks"] if t["type"] == "video"]
    assert any(seg.get("common_keyframes") for seg in video_tracks[0]["segments"])

    # 4. Explicit caller override still takes precedence over .words.json metadata.
    alt_lut = tmp_path / "override_teal.cube"
    alt_lut.write_text("LUT_3D_SIZE 2\n", encoding="utf-8")
    prem_ov = export_nle_project(
        clean_mp4,
        fmt="premiere",
        out_dir=tmp_path / "out_ov",
        lut_path=alt_lut,
    )
    ov_xml = prem_ov.output_path.read_text(encoding="utf-8")
    assert "override_teal.cube" in ov_xml
    assert "studio_warm.cube" not in ov_xml


# ---------------------------------------------------------------------------
# 5. RAM hand-motion saliency skips cv2.VideoCapture and matches disk parity
# ---------------------------------------------------------------------------


def test_s2_ram_hand_motion_saliency_skips_videocapture_and_matches_disk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RAM frames_gray produces parity with disk MP4 and never opens cv2.VideoCapture."""
    proxy_mp4 = tmp_path / "proxy_hands.mp4"
    fps = 4.0
    w, h = 160, 120
    frames_bgr: list[np.ndarray[Any, np.dtype[np.uint8]]] = []
    for idx in range(16):  # 0..4000 ms (shot 1: 0..2000 active hands, shot 2: 2000..4000 calm)
        fr = np.full((h, w, 3), 24, dtype=np.uint8)
        if idx < 8:
            val = 230 if idx % 2 == 0 else 25
            fr[int(h * 0.55) : int(h * 0.85), int(w * 0.20) : int(w * 0.80)] = val
        frames_bgr.append(fr)

    fourcc = cv2.VideoWriter_fourcc(*"mp4v")  # type: ignore[attr-defined]
    writer = cv2.VideoWriter(str(proxy_mp4), fourcc, fps, (w, h))
    assert writer.isOpened()
    for fr in frames_bgr:
        writer.write(fr)
    writer.release()

    # Decode compressed frames once to compare exact disk vs RAM parity (accounting for mp4v).
    cap = cv2.VideoCapture(str(proxy_mp4))
    assert cap.isOpened()
    decoded_gray: list[np.ndarray[Any, np.dtype[np.uint8]]] = []
    while True:
        ok, fr_dec = cap.read()
        if not ok or fr_dec is None:
            break
        decoded_gray.append(np.asarray(cv2.cvtColor(fr_dec, cv2.COLOR_BGR2GRAY), dtype=np.uint8))
    cap.release()
    assert len(decoded_gray) == 16

    disk_active = measure_hand_motion_saliency(proxy_mp4, 0, 2_000, 0.30, 0.26)
    disk_calm = measure_hand_motion_saliency(proxy_mp4, 2_000, 4_000, 0.30, 0.26)
    assert disk_active >= 0.25
    assert disk_calm < 0.05

    # Now forbid cv2.VideoCapture completely — RAM paths must NEVER touch disk decode!
    def _forbid_capture(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("cv2.VideoCapture must not be opened when frames_gray is provided")

    monkeypatch.setattr(cv2, "VideoCapture", _forbid_capture)

    # Sequence[NDArray[uint8]] + frames_fps
    ram_active_seq = measure_hand_motion_saliency(
        proxy_mp4, 0, 2_000, 0.30, 0.26, frames_gray=decoded_gray, frames_fps=fps
    )
    ram_calm_seq = measure_hand_motion_saliency(
        proxy_mp4, 2_000, 4_000, 0.30, 0.26, frames_gray=decoded_gray, frames_fps=fps
    )
    assert ram_active_seq == pytest.approx(disk_active, abs=1e-4)
    assert ram_calm_seq == pytest.approx(disk_calm, abs=1e-4)

    # Frame-indexed Mapping[int, NDArray[uint8]] + frames_fps
    frame_map = {i: fr for i, fr in enumerate(decoded_gray)}
    ram_active_map = measure_hand_motion_saliency(
        None, 0, 2_000, 0.30, 0.26, frames_gray=frame_map, frames_fps=fps
    )
    assert ram_active_map == pytest.approx(disk_active, abs=1e-4)

    # Timestamp-indexed (ms) Mapping[int, NDArray[uint8]] with frames_fps=None
    ms_map = {int(round(i * 1000.0 / fps)): fr for i, fr in enumerate(decoded_gray)}
    ram_active_ms = measure_hand_motion_saliency(
        None, 0, 2_000, 0.30, 0.26, frames_gray=ms_map, frames_fps=None
    )
    assert ram_active_ms >= 0.25

    # analyze_shot_visual_profiles forwards frames_gray + frames_fps with zero VideoCapture calls.
    dets = tuple(
        FaceDetectionFrame(at_ms=t, track_id=1, cx=960.0, cy=324.0, w=200.0, h=280.0)
        for t in range(0, 4_000, 250)
    )
    scores = tuple(
        ActiveSpeakerScore(
            at_ms=t, track_id=1, score=0.9, is_speaking=True, backend="light_asd_onnx"
        )
        for t in range(0, 4_000, 250)
    )
    crops = (
        LockedShotCrop(0, 2_000, 960, 324, 280, 1),
        LockedShotCrop(2_000, 4_000, 960, 324, 280, 1),
    )
    profiles = analyze_shot_visual_profiles(
        dets,
        scores,
        crops,
        source_width=1920,
        source_height=1080,
        proxy_mp4=proxy_mp4,
        frames_gray=decoded_gray,
        frames_fps=fps,
    )
    assert len(profiles) == 2
    assert profiles[0].hand_motion_energy == pytest.approx(disk_active, abs=1e-4)
    assert profiles[0].safe_overlay_zone == "top_pip"
    assert profiles[1].hand_motion_energy == pytest.approx(disk_calm, abs=1e-4)
    assert profiles[1].safe_overlay_zone == "chest"
