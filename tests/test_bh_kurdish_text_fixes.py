"""Regression tests for Bug-Hunt Track 2 (`#503` 17 bugs, `#502` trimmer floor, `#505` P1-6)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from hawedit.captions import (
    _is_valid_font_name,
    parse_ass_colour,
    parse_dialogue_times,
)
from hawedit.sentences import (
    Sentence,
    UndeliverableOrder,
    assert_deliverable_order,
    segment_sentences,
)
from hawedit.transcripts import Word
from hawedit.v8.editorial_polish import is_echo_or_weak_hook, repair_kurdish_spoken_years
from hawedit.v8.face_occlusion import audit_overlay_face_occlusion, resolve_split_screen_caption_y
from hawedit.v8.hyperframes_subs import _build_overlay_payload, build_hyperframes_overlay_html
from hawedit.v8.lang_profile import detect_transcript_language
from hawedit.v8.schema import VisualInterrupt
from hawedit.v8.story_editor import (
    DropRange,
    MultiCutStoryRecipe,
    StoryEditorError,
    WordSpan,
    _estimate_kept_duration_ms,
    _trim_trailing_dangling_clause,
    compile_story_to_assembly_spans,
    rank_local_source_spans,
    refine_story_pruning,
    snap_story_bookends_with_llm,
    trim_recipe_to_max_duration,
    verify_story_meaning_preservation,
)
from hawedit.v8.styles import resolve_client_style_preset
from hawedit.v8.tiktok_subs import (
    TikTokSubtitleError,
    ViralCaptionChunk,
    ViralCaptionWord,
    _SkiaHarfBuzzShaper,
    _split_directional_runs,
    build_viral_tiktok_ass,
    chunk_viral_kurdish_words,
    chunks_to_srt_sentences,
    compute_active_overlay_y_band,
    pace_viral_captions,
    render_tiktok_frame_rgba,
)
from hawedit.visual_saliency import resolve_chunk_safe_y_centers, solve_overlay_card_placements

REPO_ROOT = Path(__file__).resolve().parents[1]
FONTS_DIR = REPO_ROOT / "assets" / "fonts"
VAZIRMATN_FONT = FONTS_DIR / "Vazirmatn.ttf"
NOTO_NASKH_FONT = FONTS_DIR / "NotoNaskhArabic-Regular.ttf"


# ---------------------------------------------------------------------------
# P0-1: ASS dialogue/style injection & control-char sanitization
# ---------------------------------------------------------------------------


def test_b01_ass_injection_and_control_chars_blocked() -> None:
    """ViralCaptionWord & build_viral_tiktok_ass block ASS line/style/font/res injection."""
    for bad_text in (
        "hi\u2028Dialogue: 0,0:00:00.00,0:00:05.00,Default,,0,0,0,,PWNED",
        "hi\u2029PWNED",
        "hi\nPWNED",
        "hi\rPWNED",
        "hi\vPWNED",
        "hi\fPWNED",
        "hi\x85PWNED",
        "hi\x00PWNED",
    ):
        with pytest.raises(ValueError, match="single-line"):
            ViralCaptionWord(0, bad_text, 100, 900)

    chunk = ViralCaptionChunk((ViralCaptionWord(0, "سڵاو", 0, 1000),), 0, 1000)

    # Hook / interrupt / bio / end_card must neutralize U+2028/U+2029/control chars & braces.
    evil_hook = "سڵاو\u2028Dialogue: 0,0:00:00.00,0:00:05.00,Default,,0,0,0,,{\\fnEvil}PWNED"
    ass = build_viral_tiktok_ass([chunk], clip_duration_ms=3000, hook_title_ckb=evil_hook)
    assert "\u2028" not in ass
    assert "{\\fnEvil}" not in ass
    assert not any(
        ln.startswith("Dialogue: 0,0:00:00.00,0:00:05.00,Default,,0,0,0,,")
        for ln in ass.splitlines()
    )

    # Malicious font_name (including newline, comma, brace, U+2028) is rejected fail-stop.
    for bad_font in (
        "Vazirmatn\nDialogue: 0,0:00:00.00,0:00:05.00,Default,,0,0,0,,{\\fnEvil}PWNED",
        "Vazirmatn\u2028Evil",
        "Vazirmatn,Bold",
        "Vazirmatn{evil}",
        "   ",
    ):
        assert not _is_valid_font_name(bad_font)
        with pytest.raises(ValueError, match="font_name"):
            build_viral_tiktok_ass([chunk], font_name=bad_font)

    with pytest.raises(ValueError, match="play_res_x"):
        build_viral_tiktok_ass([chunk], play_res_x=-100)
    with pytest.raises(ValueError, match="play_res_y"):
        build_viral_tiktok_ass([chunk], play_res_y=0)


# ---------------------------------------------------------------------------
# P0-2: Canonical Kurdish word preservation in chunk + pace
# ---------------------------------------------------------------------------


def test_b02_pace_viral_captions_preserves_all_words_on_subms_expansion() -> None:
    """Multi-word repair expansion stays inside [w.start_ms, w.end_ms] and drops zero words."""
    ws = [
        Word("یەک دوو سێ چوار پێنج", 100, 101, 0.9),
        Word("کوردستانیان", 101, 102, 0.9),
        Word("تەکنەلۆژیای", 102, 1500, 0.9),
    ]
    raw_chunks = chunk_viral_kurdish_words(ws, hard_breaks_ms=(101, 102))
    # Expanded sub-words of word 0 must NEVER overflow past 101 ms.
    for ch in raw_chunks:
        for w in ch.words:
            if w.index == 0:
                assert 100 <= w.start_ms <= w.end_ms <= 101

    paced = pace_viral_captions(ws, duration_ms=1600, hard_breaks_ms=(101, 102))
    tokens = [w.text for c in paced for w in c.words]
    assert tokens == [
        "یەک",
        "دوو",
        "سێ",
        "چوار",
        "پێنج",
        "کوردستانیان",
        "تەکنەلۆژیای",
    ]
    prev_end = 0
    for c in paced:
        assert prev_end <= c.start_ms < c.end_ms <= 1600
        prev_end = c.end_ms
    # Deliverable SRT ordering must also pass strictly.
    assert_deliverable_order(chunks_to_srt_sentences(paced, ws))


# ---------------------------------------------------------------------------
# P0-3: Tight per-glyph ink bounds on NotoNaskhArabic-Regular.ttf
# ---------------------------------------------------------------------------


def test_b03_noto_naskh_active_word_pill_tight_ink_bounds() -> None:
    """Active-word pill on NotoNaskhArabic uses tight glyph bounds (no 539px off-canvas blowout)."""
    ch = ViralCaptionChunk(
        (ViralCaptionWord(0, "ئەمە", 0, 500), ViralCaptionWord(1, "تێستە", 500, 1000)),
        0,
        1000,
    )
    rgba = render_tiktok_frame_rgba(
        [ch], t_ms=250, font_path=NOTO_NASKH_FONT, width=1080, height=1920, y_center_px=1380
    )
    arr = np.frombuffer(rgba, dtype=np.uint8).reshape((1920, 1080, 4))
    gold = (arr[:, :, 0] > 220) & (arr[:, :, 1] > 180) & (arr[:, :, 2] < 60) & (arr[:, :, 3] > 200)
    xs = np.where(gold.any(axis=0))[0]
    assert len(xs) > 0
    pill_width = int(xs[-1] - xs[0] + 1)
    assert pill_width < 260, f"NotoNaskh pill blew out to {pill_width}px: X=[{xs[0]}..{xs[-1]}]"
    assert not bool(gold[:, 1079].any()), "Gold pill touched right canvas edge x=1079"

    shaper = _SkiaHarfBuzzShaper(NOTO_NASKH_FONT)
    lc = shaper.layout_chunk(ch, width=1080, y_center_px=1380)
    for lw in lc.words:
        assert 0.0 <= lw.pill_left < lw.pill_right <= 1080.0
        assert (lw.pill_right - lw.pill_left) < 260.0


# ---------------------------------------------------------------------------
# P0-4: English/Arabic closing payoff preserved in compile_story_to_assembly_spans
# ---------------------------------------------------------------------------


def test_b04_compile_story_preserves_english_and_arabic_payoff_sentences() -> None:
    """compile_story_to_assembly_spans gates Sorani morphology pruning to ckb only."""
    en_toks = (
        "Today we discuss how AI works. Many engineers use it daily. "
        "The real secret is verification and testing every single edge case"
    ).split()
    en_ws: list[Word] = []
    cur = 0
    for i, tok in enumerate(en_toks):
        en_ws.append(Word(tok, cur, cur + 350, 0.92))
        cur += 350 + (1200 if i in (5, 10) else 50)
    tl_en = compile_story_to_assembly_spans(
        en_ws,
        MultiCutStoryRecipe(
            "s-en",
            "Why verification wins",
            (WordSpan(0, len(en_ws) - 1, "hook"),),
            (),
            (),
            "ok",
            0.9,
        ),
    )
    assert len(tl_en.remapped_words) == len(en_ws)
    assert tl_en.remapped_words[-1].w == "case"

    ar_toks = (
        "اليوم نتحدث عن الذكاء الاصطناعي. يستخدمه المطورون يوميا. "
        "السر الحقيقي هو التحقق واختبار كل حالة دقيقة"
    ).split()
    ar_ws: list[Word] = []
    cur = 0
    for i, tok in enumerate(ar_toks):
        ar_ws.append(Word(tok, cur, cur + 350, 0.92))
        cur += 350 + (1200 if i in (4, 7) else 50)
    tl_ar = compile_story_to_assembly_spans(
        ar_ws,
        MultiCutStoryRecipe(
            "s-ar",
            "سر التحقق في الذكاء الاصطناعي",
            (WordSpan(0, len(ar_ws) - 1, "hook"),),
            (),
            (),
            "ok",
            0.9,
        ),
    )
    assert len(tl_ar.remapped_words) == len(ar_ws)
    assert tl_ar.remapped_words[-1].w == "دقيقة"


# ---------------------------------------------------------------------------
# P1-5: RTL bidirectional run splitting for ١٥٪, @handle, #AI, -50, +25%
# ---------------------------------------------------------------------------


def test_b05_split_directional_runs_preserves_arabic_percent_handles_and_signs() -> None:
    """_split_directional_runs keeps ١٥٪, @handle, #AI, -50, +25% intact without reversal."""
    assert _split_directional_runs("١٥٪", base_rtl=True) == [("١٥٪", False)]
    assert _split_directional_runs("@handle", base_rtl=True) == [("@handle", False)]
    assert _split_directional_runs("#AI", base_rtl=True) == [("#AI", False)]
    assert _split_directional_runs("-50", base_rtl=True) == [("-50", False)]
    assert _split_directional_runs("+25%", base_rtl=True) == [("+25%", False)]
    assert _split_directional_runs("+$50", base_rtl=True) == [("+$50", False)]
    assert _split_directional_runs("-١٥٪", base_rtl=True) == [("-١٥٪", False)]
    # Existing Kurdish/Latin suffix expectations remain intact.
    assert _split_directional_runs("AIـەکە", base_rtl=True) == [("AI", False), ("ـەکە", True)]
    assert _split_directional_runs("AI-یەکە", base_rtl=True) == [("AI", False), ("-یەکە", True)]
    assert _split_directional_runs("GPT-5ی", base_rtl=True) == [("GPT-5", False), ("ی", True)]
    assert _split_directional_runs("#کوردستان", base_rtl=True) == [("#کوردستان", True)]

    sh = _SkiaHarfBuzzShaper(VAZIRMATN_FONT)
    assert sh.shape_token("١٥٪", 64.0, base_rtl=True).advance_px > 0.0
    assert sh.shape_token("@handle", 64.0, base_rtl=True).advance_px > 0.0


# ---------------------------------------------------------------------------
# P1-6: audit_overlay_face_occlusion catches missing top-pane face
# ---------------------------------------------------------------------------


def test_b06_audit_overlay_face_occlusion_catches_top_pane_when_only_bottom_tracked() -> None:
    """Missing top-pane face during split screen is synthesized even when bottom face is tracked."""
    res = audit_overlay_face_occlusion(
        duration_ms=10_000,
        canvas_w=1080,
        canvas_h=1920,
        hook_bbox_ms=(0, 3_000, 220, 480),
        face_boxes_ms=[(0, 5_000, 1160, 1500)],
        split_screen_windows_ms=[(0, 5_000)],
    )
    assert res.passed is False
    assert res.max_face_overlap_ratio == pytest.approx(260.0 / 340.0, abs=1e-4)
    assert any("hook" in d for d in res.defects)


# ---------------------------------------------------------------------------
# P1-7: solve_overlay_card_placements 4 spatial defects
# ---------------------------------------------------------------------------


def test_b07_solve_overlay_card_placements_fixes_all_four_defects() -> None:
    """Prevent same-zone stacking, top caption collisions, inverted window suppression, w=0."""
    # 1. Overlapping cards in same zone must not stack on the same position.
    p_stack, _ = solve_overlay_card_placements(
        [
            VisualInterrupt(3000, 6000, "80% | یەک", "chest"),
            VisualInterrupt(4000, 7000, "90% | دوو", "chest"),
        ],
        [],
    )
    assert len(p_stack) == 2
    assert p_stack[0].position != p_stack[1].position

    # 2. Top card must relocate away from top-relocated captions.
    p_top, dec_top = solve_overlay_card_placements(
        [VisualInterrupt(3000, 6000, "80% | یەک", "top")],
        [],
        caption_avoid_boxes_ms=[(3000, 6000, 220, 440)],
    )
    assert len(p_top) == 1
    assert p_top[0].position != "top"
    assert dec_top[0].action == "relocated"

    # 3. Inverted split / broll / hook windows must be ignored (never suppress valid cards).
    p_inv, dec_inv = solve_overlay_card_placements(
        [VisualInterrupt(3000, 6000, "80% | یەک", "chest")],
        [],
        split_windows_ms=[(5000, 4000)],
        blocked_broll_windows_ms=[(5500, 4500)],
        hook_window_ms=(6000, 1000),
        top_pip_broll_windows_ms=[(6000, 2000)],
    )
    assert len(p_inv) == 1
    assert dec_inv[0].action == "kept"

    # 4. Invalid canvas dimensions fail-stop with ValueError (never ZeroDivisionError).
    with pytest.raises(ValueError, match="canvas_width"):
        solve_overlay_card_placements(
            [VisualInterrupt(1000, 3000, "80% | test", "chest")],
            [],
            source_height=1080,
            source_width=1920,
            canvas_width=0,
        )
    with pytest.raises(ValueError, match="canvas_height"):
        solve_overlay_card_placements(
            [VisualInterrupt(1000, 3000, "80% | test", "chest")],
            [],
            canvas_height=0,
        )


# ---------------------------------------------------------------------------
# P1-8: Split-screen caption avoids bottom platform UI chrome + height=1 guard
# ---------------------------------------------------------------------------


def test_b08_split_screen_caption_avoids_platform_chrome_and_height_1() -> None:
    """Split-screen lower fallback respects platform_bot_px and height=1 never crashes."""
    cy_tt = resolve_split_screen_caption_y(
        height=1920, obstacles=[(860, 1060)], platform_top_px=230, platform_bot_px=1498
    )
    assert cy_tt + 90 <= 1498
    assert cy_tt - 90 >= 1060

    cy_reels = resolve_split_screen_caption_y(
        height=1920, obstacles=[(860, 1060)], platform_top_px=211, platform_bot_px=1536
    )
    assert cy_reels + 90 <= 1536

    ch = ViralCaptionChunk((ViralCaptionWord(0, "سڵاو", 0, 1000),), 0, 1000)
    ys = resolve_chunk_safe_y_centers(
        [ch],
        y_center_px=1,
        height=1,
        duration_ms=1000,
        has_end_card=False,
        split_screen_windows_ms=[(0, 1000)],
    )
    assert len(ys) == 1


# ---------------------------------------------------------------------------
# P1-9: HyperFrames scaling, finite fps, filename safety, mixed-digit animation
# ---------------------------------------------------------------------------


def test_b09_hyperframes_scaling_validation_and_mixed_digit_regex() -> None:
    """HyperFrames scales cards on 360x640, validates fps/filenames, aligns mixed digits."""
    ch = ViralCaptionChunk((ViralCaptionWord(0, "سڵاو", 0, 1000),), 0, 1000)
    pay = _build_overlay_payload(
        [ch],
        duration_ms=8000,
        hook_title_ckb="سڵاو کوردستان",
        visual_interrupts=[(2600, 5000, "100% | سەرکەوتن", "chest")],
        style=resolve_client_style_preset(None),
        speaker_bio=None,
        end_card=("کۆتایی", "دەستخۆش", "@hawedit"),
        fps=25.0,
        width=360,
        height=640,
        y_center_px=460,
        hook_y_top_px=55.0,
        split_screen_windows_ms=[],
        cold_open_end_ms=None,
    )
    assert 0 <= pay["interrupts"][0]["y_top_px"] < 640
    assert pay["end_card"] is not None and 0 <= pay["end_card"]["y_top_px"] < 640

    # Non-finite fps rejected fail-stop.
    for bad_fps in (float("nan"), float("inf"), float("-inf"), 0.0, -25.0):
        with pytest.raises(TikTokSubtitleError, match="fps"):
            build_hyperframes_overlay_html([ch], duration_ms=5000, fps=bad_fps)

    # CSS/HTML breakout characters in asset filenames rejected fail-stop.
    for bad_name in ("evil\\", 'evil"', "evil\n", "../Vazirmatn.ttf", "evil); }"):
        with pytest.raises(TikTokSubtitleError, match="font_filename"):
            build_hyperframes_overlay_html([ch], duration_ms=5000, font_filename=bad_name)
        with pytest.raises(TikTokSubtitleError, match="gsap_filename"):
            build_hyperframes_overlay_html([ch], duration_ms=5000, gsap_filename=bad_name)

    # Mixed Arabic-Indic + ASCII stat hero aligns Python nums with JS Unicode digit regex.
    html_doc = build_hyperframes_overlay_html(
        [ch],
        duration_ms=8000,
        visual_interrupts=[(2600, 5000, "١٥٪ تا 50% | گەشەکردن", "chest")],
    )
    assert "\\u0660-\\u0669" in html_doc
    assert "isSplit ? 1520 * yScaleIv" in html_doc


# ---------------------------------------------------------------------------
# P1-10: sentences.py dangling …/۔ and empty Sentence rejection
# ---------------------------------------------------------------------------


def test_b10_sentences_dangling_ellipsis_urdu_fullstop_and_empty_order() -> None:
    """Dangling Kurdish conjunctions ending in …/۔ are incomplete; empty Sentence raises."""
    s_ell = segment_sentences([Word("من", 0, 200, 0.9), Word("چونکە…", 210, 500, 0.9)])
    assert s_ell[0].complete is False

    s_urdu = segment_sentences([Word("من", 0, 200, 0.9), Word("چونکە۔", 210, 500, 0.9)])
    assert s_urdu[0].complete is False

    with pytest.raises(UndeliverableOrder, match="zero words"):
        assert_deliverable_order([Sentence(words=(), complete=True)])


# ---------------------------------------------------------------------------
# P1-11: chunks_to_srt_sentences monotonicity & ASS word start clamping
# ---------------------------------------------------------------------------


def test_b11_srt_monotonic_order_and_ass_word_start_clamped_to_chunk() -> None:
    """chunks_to_srt_sentences passes assert_deliverable_order; ASS never precedes chunk start."""
    srt_sents = chunks_to_srt_sentences(
        [
            ViralCaptionChunk((ViralCaptionWord(0, "یەک", 100, 100),), 100, 100),
            ViralCaptionChunk((ViralCaptionWord(1, "دوو", 100, 200),), 100, 200),
        ],
        [],
    )
    assert_deliverable_order(srt_sents)
    assert srt_sents[0].end_ms <= srt_sents[1].start_ms

    ass = build_viral_tiktok_ass(
        [
            ViralCaptionChunk(
                (ViralCaptionWord(0, "یەک", 500, 800), ViralCaptionWord(1, "دوو", 300, 600)),
                500,
                800,
            )
        ],
        clip_duration_ms=2000,
    )
    times = parse_dialogue_times(ass)
    assert times and all(s >= 500 and e <= 800 for s, e in times)


# ---------------------------------------------------------------------------
# P2-12: Unnormalized Arabic-keyboard Kurdish variants in echo & lang detect
# ---------------------------------------------------------------------------


def test_b12_arabic_keyboard_kurdish_variants_caught_in_echo_and_lang_detect() -> None:
    """Arabic-keyboard ك/ي/ه+ZWNJ variants match Sorani echo check & detect as ckb."""
    is_echo1, reason1 = is_echo_or_weak_hook("ه\u200cرگیز واز مەهێنە", ["هەرگیز", "واز", "مەهێنە"])
    assert is_echo1 is True and "verbatim_opening_echo" in reason1

    is_echo2, reason2 = is_echo_or_weak_hook("كوردستان و هەولێر", ["کوردستان", "و", "هەولێر"])
    assert is_echo2 is True and "verbatim_opening_echo" in reason2

    is_echo3, reason3 = is_echo_or_weak_hook(
        "هه\u200cرگیز واز مه\u200cهێنه\u200c", ["هەرگیز", "واز", "مەهێنە"]
    )
    assert is_echo3 is True and "verbatim_opening_echo" in reason3

    assert (
        detect_transcript_language(
            [
                "ئه\u200cمه\u200c",
                "كێشه\u200cيه\u200cكي",
                "گه\u200cوره\u200cيه\u200c",
                "له\u200c",
                "عيراق",
                "و",
                "كوردستان",
                "دا",
            ]
        )
        == "ckb"
    )
    # Genuine Arabic remains classified as 'ar'.
    assert (
        detect_transcript_language(
            ["اليوم", "نتحدث", "عن", "الذكاء", "الاصطناعي", "في", "العالم", "العربي."]
        )
        == "ar"
    )


# ---------------------------------------------------------------------------
# P2-13: Font-size floors scale with canvas width & shrink down to 12px
# ---------------------------------------------------------------------------


def test_b13_skia_hook_and_small_canvas_chunk_never_clip_off_canvas() -> None:
    """Long hooks on 1080px and 3-word chunks on 360px fit inside [0, width]."""
    sh = _SkiaHarfBuzzShaper(VAZIRMATN_FONT)
    long_hook = (
        "بۆچی زیرەکی دەستکرد لە ساڵی ٢٠٢٦دا تەواوی بازاڕی کاری کوردستان و جیهان "
        "بە شێوەیەکی سەرسوڕهێنەر دەگۆڕێت و چۆن دەتوانیت ئامادە بیت بۆ داهاتوویەکی نوێ؟"
    )
    hl = sh.layout_hook_title(long_hook, width=1080)
    assert 0.0 <= hl.box_left < hl.box_right <= 1080.0

    ch = ViralCaptionChunk(
        (
            ViralCaptionWord(0, "سڵاو", 0, 300),
            ViralCaptionWord(1, "کوردستان", 300, 600),
            ViralCaptionWord(2, "هەولێر", 600, 900),
        ),
        0,
        900,
    )
    lc = sh.layout_chunk(ch, width=360, y_center_px=400)
    for lw in lc.words:
        assert 0.0 <= lw.pill_left < lw.pill_right <= 360.0


# ---------------------------------------------------------------------------
# P2-14: compute_active_overlay_y_band even alignment on odd canvas_height
# ---------------------------------------------------------------------------


def test_b14_compute_active_overlay_y_band_even_alignment_on_odd_canvas() -> None:
    """align_even=True guarantees even y0 and even strip height even on odd canvas_height."""
    for ch, bands, pad in (
        (3841, [(1596, 3851)], 1),
        (3841, [(3840, 3841)], 0),
        (641, [(0, 641)], 7),
        (1921, [(500, 501)], 0),
    ):
        y0, y1 = compute_active_overlay_y_band(bands, canvas_height=ch, pad_px=pad, align_even=True)
        assert 0 <= y0 < y1 <= ch
        assert y0 % 2 == 0
        assert (y1 - y0) % 2 == 0


# ---------------------------------------------------------------------------
# P2-15: trim_recipe_to_max_duration < 22s & OOB StoryEditorError bounds
# ---------------------------------------------------------------------------


def test_b15_trim_under_22s_and_oob_story_indices_raise_story_editor_error() -> None:
    """trim_recipe_to_max_duration obeys max_duration_ms < 22s; OOB indices fail-stop cleanly."""
    long_ws = [
        Word(f"word{i}." if i % 5 == 4 else f"word{i}", i * 450, i * 450 + 400, 0.9)
        for i in range(60)
    ]
    rec = MultiCutStoryRecipe("s15", "test hook", (WordSpan(0, 59, "hook"),), (), (), "ok", 0.9)
    tr = trim_recipe_to_max_duration(long_ws, rec, max_duration_ms=15_000)
    dur = (
        long_ws[tr.keep_spans[-1].end_word_idx].end_ms
        - long_ws[tr.keep_spans[0].start_word_idx].start_ms
    )
    assert dur <= 15_000

    oob_span_rec = MultiCutStoryRecipe(
        "s15-oob-span", "t", (WordSpan(0, 50, "hook"),), (), (), "ok", 0.9
    )
    oob_drop_rec = MultiCutStoryRecipe(
        "s15-oob-drop",
        "t",
        (WordSpan(0, 9, "hook"),),
        (DropRange(0, 999, "filler", "oob"),),
        (),
        "ok",
        0.9,
    )
    short_ws = long_ws[:10]
    with pytest.raises(StoryEditorError, match="out of bounds"):
        trim_recipe_to_max_duration(short_ws, oob_span_rec, max_duration_ms=3000)
    with pytest.raises(StoryEditorError, match="out of bounds"):
        compile_story_to_assembly_spans(short_ws, oob_span_rec)
    with pytest.raises(StoryEditorError, match="out of bounds"):
        compile_story_to_assembly_spans(short_ws, oob_drop_rec)
    with pytest.raises(StoryEditorError, match="out of bounds"):
        refine_story_pruning(short_ws, oob_drop_rec, backend="local-omni")
    with pytest.raises(StoryEditorError, match="out of bounds"):
        verify_story_meaning_preservation(short_ws, oob_drop_rec, backend="local-omni")


# ---------------------------------------------------------------------------
# P2-16: repair_kurdish_spoken_years refuses merge across punctuation
# ---------------------------------------------------------------------------


def test_b16_repair_kurdish_spoken_years_respects_sentence_punctuation() -> None:
    """Never merge '2000. و 30' or '2000 و، 30' across sentence/clause boundaries."""
    assert (
        repair_kurdish_spoken_years(
            [Word("2000.", 0, 200, 0.9), Word("و", 210, 300, 0.9), Word("30", 310, 500, 0.9)]
        )
        == ()
    )
    assert (
        repair_kurdish_spoken_years(
            [Word("2000", 0, 200, 0.9), Word("و،", 210, 300, 0.9), Word("30", 310, 500, 0.9)]
        )
        == ()
    )
    valid = repair_kurdish_spoken_years(
        [Word("2000", 0, 200, 0.9), Word("و", 210, 300, 0.9), Word("30.", 310, 500, 0.9)]
    )
    assert len(valid) == 1 and valid[0].repaired == "2030"


# ---------------------------------------------------------------------------
# P2-17: captions.parse_ass_colour handles invalid hex safely
# ---------------------------------------------------------------------------


def test_b17_parse_ass_colour_handles_invalid_hex() -> None:
    """Non-hex strings fall back to (255, 255, 255) consistently with invalid lengths."""
    assert parse_ass_colour("&HGGGGGG") == (255, 255, 255)
    assert parse_ass_colour("&H00ZZZZZZ") == (255, 255, 255)
    assert parse_ass_colour("&H0000E5FF") == (255, 229, 0)


# ---------------------------------------------------------------------------
# #502: _trim_trailing_dangling_clause cushion threshold >= 28_000
# ---------------------------------------------------------------------------


def test_502_trim_trailing_dangling_clause_cushion_only_at_28s_floor() -> None:
    """min_duration_ms=24_000 trims dangling tail while min_duration_ms=30_000 keeps >= 31.5s."""
    body = [f"بابەت{i}" for i in range(44)] + ["کار", "دەکات", "یانی", "دانەیەکی", "لێ"]
    words = [
        Word(w=t, start_ms=i * 500, end_ms=i * 500 + 460, conf=0.95) for i, t in enumerate(body)
    ]
    rec = MultiCutStoryRecipe(
        story_id="s-502",
        hook_title_ckb="چۆن کار دەکات",
        keep_spans=(WordSpan(0, len(words) - 1, "hook"),),
        drop_ranges=(DropRange(46, 46, "filler", "crutch"),),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    trimmed_24 = _trim_trailing_dangling_clause(words, rec, min_duration_ms=24_000)
    assert words[trimmed_24.keep_spans[-1].end_word_idx].w == "دەکات"

    # Build a 32.0s story where trimming back 2 words would drop below 31_500 -> kept for 30s floor.
    body_32 = [f"بابەت{i}" for i in range(60)] + ["کار", "دەکات", "دانەیەکی", "لێ"]
    words_32 = [
        Word(w=t, start_ms=i * 500, end_ms=i * 500 + 460, conf=0.95) for i, t in enumerate(body_32)
    ]
    rec_32 = MultiCutStoryRecipe(
        story_id="s-502-reels",
        hook_title_ckb="چۆن کار دەکات",
        keep_spans=(WordSpan(0, len(words_32) - 1, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    guarded_30 = _trim_trailing_dangling_clause(words_32, rec_32, min_duration_ms=30_000)
    assert (
        _estimate_kept_duration_ms(words_32, guarded_30.keep_spans, guarded_30.drop_ranges)
        >= 31_500
    )


# ---------------------------------------------------------------------------
# #505 P1-6: story_editor language parameter wiring (en / ar / ckb)
# ---------------------------------------------------------------------------


def test_505_p1_6_story_editor_language_prompts_gated_to_ckb() -> None:
    """rank_local_source_spans, verify_story_meaning_preservation & snap_story_bookends_with_llm."""
    en_words = [
        Word(w=f"token{i}", start_ms=i * 500, end_ms=i * 500 + 420, conf=0.95) for i in range(55)
    ]
    en_words[0] = Word("Today", 0, 420, 0.95)
    en_words[5] = Word("um", 2500, 2920, 0.95)
    en_words[50] = Word("works.", 25000, 25420, 0.95)
    rec = MultiCutStoryRecipe(
        story_id="en-p1-6",
        hook_title_ckb="Why verification wins",
        keep_spans=(WordSpan(0, 50, "hook"),),
        drop_ranges=(DropRange(5, 5, "filler", "hesitation"),),
        visual_cues=(),
        rationale_ckb="clear",
        viral_score=0.9,
    )
    seen_prompts: list[str] = []

    def _capture_transport(
        response_obj: dict[str, Any],
    ) -> Any:
        def _tx(url: str, body_b: bytes | None, headers: Mapping[str, str]) -> tuple[int, str]:
            _ = (url, headers)
            assert body_b is not None
            req = json.loads(body_b.decode("utf-8"))
            seen_prompts.append(req["messages"][0]["content"])
            return 200, json.dumps(
                {"choices": [{"message": {"content": json.dumps(response_obj)}}]}
            )

        return _tx

    ranked = rank_local_source_spans(
        en_words,
        [(0, 50)],
        max_stories=1,
        model_id="local-test",
        transport=_capture_transport(
            {"clip1": {"score": 90, "hook": "Why verification wins", "reason": "Clear arc"}}
        ),
        language="en",
    )
    assert len(ranked) == 1
    assert "English" in seen_prompts[-1] and "Sorani" not in seen_prompts[-1]

    verified, vres = verify_story_meaning_preservation(
        en_words,
        rec,
        backend="local-omni",
        model_id="local-test",
        transport=_capture_transport(
            {"approved": True, "restore_drop_indices": [], "reason_ckb": "Filler drop safe."}
        ),
        language="en",
    )
    assert vres.approved is True and len(verified.drop_ranges) == 1
    assert "English" in seen_prompts[-1] and "Sorani" not in seen_prompts[-1]

    snapped = snap_story_bookends_with_llm(
        en_words,
        rec,
        backend="local-omni",
        max_duration_ms=45_000,
        min_duration_ms=20_000,
        model_id="local-test",
        transport=_capture_transport(
            {
                "opening_start_word_idx": 0,
                "closing_end_word_idx": 52,
                "opening_reason": "clean",
                "closing_reason": "complete sentence",
            }
        ),
        language="en",
    )
    assert snapped.keep_spans[-1].end_word_idx == 52
    assert "English" in seen_prompts[-1] and "Sorani" not in seen_prompts[-1]
