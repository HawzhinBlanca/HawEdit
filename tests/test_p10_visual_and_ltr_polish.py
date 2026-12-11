"""Regression & pixel-verification tests for Wave 1 Track B visual, typography & LTR/RTL polish."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from hawedit.captions import RTL_MARK
from hawedit.transcripts import Word
from hawedit.v8.compiler import LockedCropWindow
from hawedit.v8.delivery_pack import ClientDeliveryPack, write_client_review_html
from hawedit.v8.director import OfflineRestrainedDirector
from hawedit.v8.face_occlusion import resolve_split_screen_caption_y
from hawedit.v8.hyperframes_subs import _build_overlay_payload, build_hyperframes_overlay_html
from hawedit.v8.schema import DirectorScript, VisualInterrupt
from hawedit.v8.styles import get_client_style_preset, resolve_client_style_preset
from hawedit.v8.tiktok_subs import (
    STUDIO_GOLD_PILL_HEX,
    ViralCaptionChunk,
    ViralCaptionWord,
    _frame_state_key,
    _resolve_chunk_y_center,
    _SkiaHarfBuzzShaper,
    build_viral_tiktok_ass,
    render_tiktok_frame_rgba,
    resolve_speaker_bio_window_ms,
)
from hawedit.visual_saliency import (
    _platform_compact_card_zone_boxes,
    resolve_chunk_safe_y_centers,
    solve_overlay_card_placements,
)

FONTS_DIR = Path(__file__).resolve().parents[1] / "assets" / "fonts"
VAZIRMATN_FONT = FONTS_DIR / "Vazirmatn.ttf"


def _mk_words(tokens: list[str], *, step_ms: int = 320, gap_ms: int = 40) -> list[Word]:
    out: list[Word] = []
    cur = 0
    for tok in tokens:
        out.append(Word(w=tok, start_ms=cur, end_ms=cur + step_ms, conf=0.96))
        cur += step_ms + gap_ms
    return out


# ---------------------------------------------------------------------------
# 1. Sentence-bounded EN/CKB fallback hook (director.py)
# ---------------------------------------------------------------------------


def test_p10_director_body_fallback_hook_stays_within_single_sentence_en_and_ckb(
    tmp_path: Path,
) -> None:
    """_body_fallback_hook splits on terminal punctuation before stripping & prefers first full
    sentence after index 6, curing cross-sentence merges like 'edit vertical video Smart'."""
    dummy_mp4 = tmp_path / "clip.mp4"
    dummy_mp4.write_bytes(b"mp4-bytes")
    director = OfflineRestrainedDirector()

    en_tokens = [
        "Today",
        "we",
        "show",
        "you",
        "how",
        "to",
        "edit",
        "vertical",
        "video.",
        "Smart",
        "creators",
        "plan",
        "viral",
        "hooks.",
        "Other",
        "editors",
        "miss",
        "pacing.",
    ]
    en_words = _mk_words(en_tokens)
    en_script = DirectorScript(
        clip_id="en-echo",
        hook_title_ckb="Today we show you how",  # echoes opening_window[:6]
    )
    verdict_en = director.critique_clip(
        rendered_mp4=dummy_mp4, script=en_script, words=en_words, language="en"
    )
    assert verdict_en.approved is False
    assert any("viral_hook_strength" in issue for issue in verdict_en.issues)
    assert verdict_en.patch is not None and "hook_title_ckb" in verdict_en.patch
    en_fb = str(verdict_en.patch["hook_title_ckb"])
    assert "video Smart" not in en_fb
    assert "edit vertical" not in en_fb
    assert en_fb.startswith("Smart creators")
    assert 3 <= len(en_fb.split()) <= 5

    # Kurdish Sorani: preserves sentence boundary & question mark on interrogative sentence.
    ckb_tokens = [
        "ئەمڕۆ",
        "باس",
        "لە",
        "کاری",
        "تازە",
        "دەکەین",
        "بۆ",
        "گەنجان.",
        "بۆچی",
        "بازاڕی",
        "تەکنەلۆژیا",
        "دەگۆڕێت؟",
        "ئەنجامەکان",
        "زۆر",
        "ڕوونن.",
    ]
    ckb_words = _mk_words(ckb_tokens)
    ckb_script = DirectorScript(
        clip_id="ckb-echo",
        hook_title_ckb="ئەمڕۆ باس لە کاری تازە",
    )
    verdict_ckb = director.critique_clip(
        rendered_mp4=dummy_mp4, script=ckb_script, words=ckb_words, language="ckb"
    )
    assert verdict_ckb.approved is False
    assert verdict_ckb.patch is not None and "hook_title_ckb" in verdict_ckb.patch
    ckb_fb = str(verdict_ckb.patch["hook_title_ckb"])
    assert "گەنجان بۆچی" not in ckb_fb
    assert ckb_fb == "بۆچی بازاڕی تەکنەلۆژیا دەگۆڕێت؟"


# ---------------------------------------------------------------------------
# 2. True LTR/RTL Parity in ASS, Skia editorial_ribbon, HyperFrames & Review HTML
# ---------------------------------------------------------------------------


def test_p10_ass_emits_rtl_mark_only_when_rtl_script_present() -> None:
    """build_viral_tiktok_ass omits U+200F on pure English LTR and keeps it on Sorani RTL."""
    en_chunks = (
        ViralCaptionChunk(
            words=(ViralCaptionWord(0, "Smart", 0, 400),),
            start_ms=0,
            end_ms=400,
        ),
        ViralCaptionChunk(
            words=(
                ViralCaptionWord(1, "creators", 450, 900),
                ViralCaptionWord(2, "win", 920, 1400),
            ),
            start_ms=450,
            end_ms=1400,
        ),
    )
    ass_en = build_viral_tiktok_ass(
        en_chunks,
        clip_duration_ms=10_000,
        hook_title_ckb="How smart creators win fast",
        visual_interrupts=[(3_000, 5_500, "10x | Faster editing workflow", "top")],
        speaker_bio=("Alex Rivera", "Video Producer"),
        end_card=("Follow for daily tips", "New episode weekly", "@hawedit"),
    )
    assert RTL_MARK not in ass_en

    ckb_chunks = (
        ViralCaptionChunk(
            words=(
                ViralCaptionWord(0, "زانست", 0, 500),
                ViralCaptionWord(1, "گرنگە", 520, 1100),
            ),
            start_ms=0,
            end_ms=1100,
        ),
    )
    ass_ckb = build_viral_tiktok_ass(
        ckb_chunks,
        clip_duration_ms=10_000,
        hook_title_ckb="بۆچی زانست گرنگە؟",
        visual_interrupts=[(3_000, 5_500, "85% | گەشەی خێرای بازاڕ", "top")],
        speaker_bio=("هاوژین", "پێشکەشکار"),
        end_card=("فۆڵۆمان بکەن", "ئەڵقەی نوێ", "@hawedit"),
    )
    dialogues = [ln for ln in ass_ckb.splitlines() if ln.startswith("Dialogue:")]
    assert len(dialogues) >= 5
    assert all(RTL_MARK in ln for ln in dialogues)


def test_p10_skia_editorial_ribbon_mirrors_vertical_bar_for_ltr_vs_rtl() -> None:
    """editorial_ribbon puts the cyan vertical bar on LEFT for LTR & RIGHT for RTL."""
    rgba_en = render_tiktok_frame_rgba(
        (),
        t_ms=600,
        font_path=VAZIRMATN_FONT,
        hook_title_ckb="Smart vertical video",
        style_preset="executive_cyan",
    )
    rgba_ckb = render_tiktok_frame_rgba(
        (),
        t_ms=600,
        font_path=VAZIRMATN_FONT,
        hook_title_ckb="بۆچی ئەمە گرنگە؟",
        style_preset="executive_cyan",
    )
    # executive_cyan hook_border_hex is bright cyan (#38BDF8 -> high B, high G, low R).
    for label, rgba, expect_left in (("en", rgba_en, True), ("ckb", rgba_ckb, False)):
        arr = np.frombuffer(rgba, dtype=np.uint8).reshape((1920, 1080, 4))
        band = arr[255:365, :, :]
        cyan_mask = (
            (band[:, :, 3] > 220)
            & (band[:, :, 2] > 200)
            & (band[:, :, 1] > 150)
            & (band[:, :, 0] < 110)
        )
        # Vertical ribbon bar spans >= 35 rows in a 7-10px horizontal strip.
        col_counts = cyan_mask.sum(axis=0)
        bar_cols = np.where(col_counts >= 35)[0]
        assert bar_cols.size >= 4, f"{label}: expected vertical cyan ribbon bar"
        bar_x = float(bar_cols.mean())
        if expect_left:
            assert bar_x < 540.0, f"LTR ribbon should sit on left, got x={bar_x:.1f}"
        else:
            assert bar_x > 540.0, f"RTL ribbon should sit on right, got x={bar_x:.1f}"


def test_p10_hyperframes_dynamic_ltr_rtl_and_corner_positions() -> None:
    """HyperFrames computes doc_rtl dynamically and preserves upper_left/upper_right/lower_chest."""
    en_chunks = (
        ViralCaptionChunk(
            words=(ViralCaptionWord(0, "Edit", 0, 500), ViralCaptionWord(1, "faster", 520, 1000)),
            start_ms=0,
            end_ms=1000,
        ),
    )
    en_html = build_hyperframes_overlay_html(
        en_chunks,
        duration_ms=12_000,
        hook_title_ckb="Why pacing matters",
        visual_interrupts=[
            (3_000, 5_000, "10x | Faster workflow", "upper_left"),
            (6_000, 8_000, "2x | Higher retention", "upper_right"),
            (8_500, 10_000, "KEY | Clean framing", "lower_chest"),
        ],
        platform_profile="reels",
    )
    assert '<html lang="en" dir="ltr">' in en_html
    assert "direction: ltr;" in en_html
    assert ".pos-upper_left" in en_html
    assert ".pos-upper_right" in en_html
    assert ".pos-lower_chest" in en_html

    en_payload = _build_overlay_payload(
        en_chunks,
        duration_ms=12_000,
        hook_title_ckb="Why pacing matters",
        visual_interrupts=[
            (3_000, 5_000, "10x | Faster workflow", "upper_left"),
            (6_000, 8_000, "2x | Higher retention", "upper_right"),
            (8_500, 10_000, "KEY | Clean framing", "lower_chest"),
        ],
        style=get_client_style_preset("viral_gold"),
        speaker_bio=None,
        end_card=None,
        fps=25.0,
        width=1080,
        height=1920,
        y_center_px=1380,
        hook_y_top_px=160.0,
        split_screen_windows_ms=(),
        cold_open_end_ms=None,
        platform_profile="reels",
    )
    assert en_payload["doc_rtl"] is False
    assert [iv["position"] for iv in en_payload["interrupts"]] == [
        "upper_left",
        "upper_right",
        "lower_chest",
    ]
    # Platform-safe Reels caption horizontal margins mirrored in HyperFrames.
    assert en_payload["caption_left_px"] == 64
    assert en_payload["caption_right_px"] == 197
    assert en_payload["caption_max_w_px"] <= 766

    ckb_chunks = (
        ViralCaptionChunk(
            words=(ViralCaptionWord(0, "سڵاو", 0, 500),),
            start_ms=0,
            end_ms=500,
        ),
    )
    ckb_html = build_hyperframes_overlay_html(ckb_chunks, duration_ms=6_000)
    assert '<html lang="ckb" dir="rtl">' in ckb_html
    assert "direction: rtl;" in ckb_html


def test_p10_client_review_html_dynamic_dir_and_lang(tmp_path: Path) -> None:
    """client-review.html emits dir='ltr' lang='en' for English clips and dir='rtl' for Kurdish."""

    def _mk_pack(clip_id: str, hook: str, words_payload: dict[str, Any]) -> ClientDeliveryPack:
        mp4 = tmp_path / f"{clip_id}.v8.mp4"
        srt = tmp_path / f"{clip_id}.v8.srt"
        edl = tmp_path / f"{clip_id}.v8.edl"
        otio = tmp_path / f"{clip_id}.v8.otio"
        cover = tmp_path / f"{clip_id}.v8.cover.png"
        dj = tmp_path / f"{clip_id}.director.json"
        for p in (mp4, srt, edl, otio, cover):
            p.write_bytes(b"ok")
        dj.write_text(json.dumps({"clip_id": clip_id, "visual_interrupts": []}), encoding="utf-8")
        (tmp_path / f"{clip_id}.words.json").write_text(
            json.dumps(words_payload, ensure_ascii=False), encoding="utf-8"
        )
        return ClientDeliveryPack(
            clip_id=clip_id,
            mp4_path=mp4,
            srt_path=srt,
            edl_path=edl,
            otio_path=otio,
            cover_png_path=cover,
            director_json_path=dj,
            grill_json_path=None,
            duration_ms=30_000,
            face_share=0.9,
            hook_title_ckb=hook,
            grill_passed=True,
            grill_summary="PASSED",
        )

    en_pack = _mk_pack(
        "en_01",
        "Smart creators plan hooks",
        {"language": "en", "words": [{"idx": 0, "w": "Smart", "start_ms": 0}]},
    )
    ckb_pack = _mk_pack(
        "ckb_01",
        "نهێنی گەشەی بازاڕ",
        {"language": "ckb", "words": [{"idx": 0, "w": "نهێنی", "start_ms": 0}]},
    )
    out = write_client_review_html([en_pack, ckb_pack], tmp_path / "client-review.html")
    html_txt = out.read_text(encoding="utf-8")
    assert '<h2 class="hook-title" dir="ltr" lang="en">Smart creators plan hooks</h2>' in html_txt
    assert '<div class="word-chips" dir="ltr" lang="en">' in html_txt
    assert '<h2 class="hook-title" dir="rtl" lang="ckb">نهێنی گەشەی بازاڕ</h2>' in html_txt
    assert '<div class="word-chips" dir="rtl" lang="ckb">' in html_txt


# ---------------------------------------------------------------------------
# 3. Legible Broadcast Corner Cards + B-Roll / Split-Screen Boundary Nudge
# ---------------------------------------------------------------------------


def test_p10_corner_card_geometry_typography_small_stat_no_countup_and_vs_guard() -> None:
    """Widened 0.370 corner cards raise typography, cap divider width, skip count-up for |n|<3,
    shrink hero glow, and guard 2-column VS against narrow inner_max_w < 340."""
    _, ul_box = _platform_compact_card_zone_boxes("reels")
    assert ul_box[0] == pytest.approx(0.045)
    assert ul_box[2] == pytest.approx(0.415)
    assert (ul_box[2] - ul_box[0]) == pytest.approx(0.370)

    shaper = _SkiaHarfBuzzShaper(VAZIRMATN_FONT)
    preset = resolve_client_style_preset("viral_gold")

    # Small numeric stat ("1 | ...") skips count-up (no bogus "0" flash), caps divider <= 130px,
    # wraps long label cleanly into 2 lines at max_single_line_chars=16.
    lay_one = shaper.layout_visual_interrupt(
        4_000,
        7_000,
        "1 | ئیشی سکرتێری لە نووسینگەکان",
        "upper_left",
        width=1080,
        height=1920,
        y_center_px=1380,
        preset=preset,
        platform_profile="reels",
    )
    assert lay_one.stat_hero_frames == ()
    assert lay_one.divider_rect is not None
    assert (lay_one.divider_rect[2] - lay_one.divider_rect[0]) <= 130.0 + 1e-6
    assert len(lay_one.lines) == 2
    assert lay_one.box_right <= 0.415 * 1080 + 0.5
    assert lay_one.stat_hero is not None
    hero_s, _hx, hero_base = lay_one.stat_hero
    # 12px top divider gap keeps hero glyph bottom well clear of the yellow divider bar.
    assert (lay_one.divider_rect[1] - (hero_base + hero_s.ink_bottom)) >= 11.5

    # Larger numeric stat ("85% | ...") keeps animated count-up frames.
    lay_pct = shaper.layout_visual_interrupt(
        4_000,
        7_000,
        "85% | گەشەی بازاڕ",
        "upper_right",
        width=1080,
        height=1920,
        y_center_px=1380,
        preset=preset,
        platform_profile="reels",
    )
    assert len(lay_pct.stat_hero_frames) == 6
    assert lay_pct.box_left >= 0.585 * 1080 - 0.5

    # Narrow canvas (width=720 -> corner inner_max_w = 226.4 < 340) rejects 2-col VS from corners.
    vs_card = VisualInterrupt(5_000, 7_500, "VS:جیاوازی | مەقەس ;; مۆبایل", "chest")
    closeup_crop = (
        LockedCropWindow(
            start_ms=0,
            end_ms=12_000,
            focus_x_px=1920,
            face_center_y_px=720,
            face_height_px=550,
            active_track_id=1,
        ),
    )

    class _HandsProf:
        start_ms = 0
        end_ms = 12_000
        shot_scale = "closeup"
        safe_overlay_zone = "top_pip"

    placed_narrow, dec_narrow = solve_overlay_card_placements(
        (vs_card,),
        (),
        shot_profiles=(_HandsProf(),),
        locked_crops=closeup_crop,
        source_height=2160,
        source_width=3840,
        canvas_width=720,
        canvas_height=1280,
    )
    assert placed_narrow == ()
    assert "wide_structured_card_exceeds_corner_badge" in dec_narrow[0].colliding_regions


def test_p10_overlay_solver_nudges_broll_and_split_boundary_grazes() -> None:
    """solve_overlay_card_placements nudges cards grazing B-roll/split by (-1200, +1200, -1500,
    +1500) ms within [2600, clip_duration_ms - 1800] while preserving duration & zero collisions."""
    # Grazing B-roll start by 900 ms -> nudges -1200 ms cleanly before B-roll.
    vi_early = VisualInterrupt(9_200, 11_700, "10x | Faster edit", "top")
    placed, decs = solve_overlay_card_placements(
        (vi_early,),
        (),
        blocked_broll_windows_ms=((10_800, 14_500),),
        clip_duration_ms=25_000,
    )
    assert len(placed) == 1
    assert placed[0].start_ms == 8_000 and placed[0].end_ms == 10_500
    assert (placed[0].end_ms - placed[0].start_ms) == (vi_early.end_ms - vi_early.start_ms)
    assert decs[0].action == "relocated"
    assert "-1200ms" in decs[0].reason

    # Grazing split-screen tail where -1200 still overlaps -> nudges +1200 ms cleanly after split.
    vi_late = VisualInterrupt(13_100, 15_600, "2x | Higher retention", "top")
    placed_s, decs_s = solve_overlay_card_placements(
        (vi_late,),
        (),
        split_windows_ms=((9_000, 14_000),),
        clip_duration_ms=25_000,
    )
    assert len(placed_s) == 1
    assert placed_s[0].start_ms == 14_300 and placed_s[0].end_ms == 16_800
    assert decs_s[0].action == "relocated"
    assert "+1200ms" in decs_s[0].reason

    # Respects [2600, clip_duration_ms - 1800] upper bound: cannot nudge past clip_duration - 1800.
    placed_oob, decs_oob = solve_overlay_card_placements(
        (vi_late,),
        (),
        split_windows_ms=((9_000, 14_000),),
        clip_duration_ms=17_500,  # max_end = 15_700 < 16_800
    )
    assert placed_oob == ()
    assert decs_oob[0].action == "suppressed" and decs_oob[0].reason == "split_screen_active"


# ---------------------------------------------------------------------------
# 4. Split-Screen Caption Seam Lock
# ---------------------------------------------------------------------------


def test_p10_split_screen_seam_lock_midpoint_clamped_avoid_and_reels_base_lower_exclusion() -> None:
    """Split-screen ignores 1ms grazes & solo-crop protected boxes, clamps avoid_boxes to split
    sub-interval, and excludes base_lower=1590 whenever base_lower + half_band > platform_bot_px."""
    # 1. 1 ms graze does NOT trigger split-screen seam jump.
    graze_chunk = ViralCaptionChunk(
        words=(ViralCaptionWord(0, "زانست", 9_000, 10_001),),
        start_ms=9_000,
        end_ms=10_001,
    )
    splits = ((10_000, 14_000),)
    assert resolve_chunk_safe_y_centers(
        (graze_chunk,),
        y_center_px=1380,
        height=1920,
        duration_ms=20_000,
        has_end_card=False,
        split_screen_windows_ms=splits,
    ) == (1380,)
    assert (
        _resolve_chunk_y_center(
            graze_chunk,
            y_center_px=1380,
            height=1920,
            duration_ms=20_000,
            has_end_card=False,
            split_screen_windows_ms=splits,
        )
        == 1380
    )
    ass_graze = build_viral_tiktok_ass(
        (graze_chunk,), clip_duration_ms=20_000, split_screen_windows_ms=splits
    )
    assert r"\pos(474,960)" not in ass_graze and r"\pos(" not in ass_graze

    # 2. During split-screen, solo-crop protected_boxes_ms & pre-split avoid_boxes_ms are excluded!
    split_chunk = ViralCaptionChunk(
        words=(ViralCaptionWord(0, "بەرنامە", 25_200, 26_400),),
        start_ms=25_200,
        end_ms=26_400,
    )
    assert resolve_chunk_safe_y_centers(
        (split_chunk,),
        y_center_px=1380,
        height=1920,
        duration_ms=30_000,
        has_end_card=False,
        split_screen_windows_ms=((25_500, 29_000),),
        protected_boxes_ms=((25_500, 29_000, 820, 1100),),  # solo-crop invalid for 50/50 panes
        avoid_boxes_ms=((25_000, 25_500, 400, 980),),  # ends right at split start -> excluded!
        platform_profile="reels",
    ) == (960,)

    # 3. Reels (platform_bot_px=1536) excludes base_lower=1590 (1590+90=1680 > 1536),
    #    curing captions dropping onto the bottom speaker's face / Reels chrome!
    assert (
        resolve_split_screen_caption_y(
            height=1920,
            obstacles=((200, 895), (1160, 1500)),
            platform_top_px=211,
            platform_bot_px=1536,
        )
        != 1590
    )
    # Generic (platform_bot_px=1690 >= 1680) still permits 1590 cleanly.
    assert (
        resolve_split_screen_caption_y(
            height=1920,
            obstacles=((200, 895), (1160, 1500)),
            platform_top_px=115,
            platform_bot_px=1690,
        )
        == 1590
    )
    hf_doc = build_hyperframes_overlay_html(
        (split_chunk,), duration_ms=30_000, platform_profile="reels"
    )
    assert "baseLower + halfBand <= DATA.platform_bot_px" in hf_doc


# ---------------------------------------------------------------------------
# 5. Talking-Head-Only Speaker Lower-Third Window
# ---------------------------------------------------------------------------


def test_p10_speaker_bio_window_resolver_and_override_across_renderers() -> None:
    """resolve_speaker_bio_window_ms avoids B-roll/split/end-card and speaker_bio_window_ms works
    consistently across ASS, Skia RGBA, and HyperFrames HTML (omitted vs None vs explicit tuple)."""
    assert resolve_speaker_bio_window_ms(30_000) == (2_600, 6_200)
    assert resolve_speaker_bio_window_ms(30_000, blocked_windows_ms=((0, 7_000),)) == (
        7_000,
        10_600,
    )
    assert resolve_speaker_bio_window_ms(
        30_000, blocked_windows_ms=((0, 5_000), (7_500, 30_000))
    ) == (5_000, 7_500)
    assert (
        resolve_speaker_bio_window_ms(
            12_000,
            blocked_windows_ms=((0, 8_500),),
            end_card_start_ms=10_000,
        )
        is None
    )
    with pytest.raises(ValueError, match="min_dur_ms"):
        resolve_speaker_bio_window_ms(10_000, target_dur_ms=2_000, min_dur_ms=2_500)

    chunks = (
        ViralCaptionChunk(
            words=(ViralCaptionWord(0, "Smart", 0, 500),),
            start_ms=0,
            end_ms=500,
        ),
    )
    bio = ("Alex Rivera", "Host")

    # Explicit None suppresses lower-third in ASS, Skia, and HyperFrames.
    ass_none = build_viral_tiktok_ass(
        chunks, clip_duration_ms=15_000, speaker_bio=bio, speaker_bio_window_ms=None
    )
    assert "SpeakerBio" not in ass_none
    rgba_none = render_tiktok_frame_rgba(
        chunks,
        t_ms=3_500,
        duration_ms=15_000,
        font_path=VAZIRMATN_FONT,
        speaker_bio=bio,
        speaker_bio_window_ms=None,
    )
    arr_none = np.frombuffer(rgba_none, dtype=np.uint8).reshape((1920, 1080, 4))
    assert int((arr_none[1520:1720, :, 3] > 0).sum()) == 0
    hf_none = _build_overlay_payload(
        chunks,
        duration_ms=15_000,
        hook_title_ckb=None,
        visual_interrupts=(),
        style=get_client_style_preset("viral_gold"),
        speaker_bio=bio,
        end_card=None,
        fps=25.0,
        width=1080,
        height=1920,
        y_center_px=1380,
        hook_y_top_px=160.0,
        split_screen_windows_ms=(),
        cold_open_end_ms=None,
        speaker_bio_window_ms=None,
    )
    assert hf_none["speaker_bio"] is None

    # Explicit custom window (8000, 11600) schedules cleanly in ASS, Skia, and HyperFrames.
    ass_win = build_viral_tiktok_ass(
        chunks, clip_duration_ms=15_000, speaker_bio=bio, speaker_bio_window_ms=(8_000, 11_600)
    )
    assert "0:00:08.00,0:00:11.60,SpeakerBio" in ass_win
    rgba_early = render_tiktok_frame_rgba(
        chunks,
        t_ms=3_500,
        duration_ms=15_000,
        font_path=VAZIRMATN_FONT,
        speaker_bio=bio,
        speaker_bio_window_ms=(8_000, 11_600),
    )
    rgba_late = render_tiktok_frame_rgba(
        chunks,
        t_ms=9_200,
        duration_ms=15_000,
        font_path=VAZIRMATN_FONT,
        speaker_bio=bio,
        speaker_bio_window_ms=(8_000, 11_600),
    )
    assert (
        int(
            (
                np.frombuffer(rgba_early, dtype=np.uint8).reshape((1920, 1080, 4))[1520:1720, :, 3]
                > 0
            ).sum()
        )
        == 0
    )
    assert (
        int(
            (
                np.frombuffer(rgba_late, dtype=np.uint8).reshape((1920, 1080, 4))[1520:1720, :, 3]
                > 200
            ).sum()
        )
        > 10_000
    )
    hf_win = _build_overlay_payload(
        chunks,
        duration_ms=15_000,
        hook_title_ckb=None,
        visual_interrupts=(),
        style=get_client_style_preset("viral_gold"),
        speaker_bio=bio,
        end_card=None,
        fps=25.0,
        width=1080,
        height=1920,
        y_center_px=1380,
        hook_y_top_px=160.0,
        split_screen_windows_ms=(),
        cold_open_end_ms=None,
        speaker_bio_window_ms=(8_000, 11_600),
    )
    assert hf_win["speaker_bio"] is not None
    assert hf_win["speaker_bio"]["start_ms"] == 8_000
    assert hf_win["speaker_bio"]["end_ms"] == 11_600


# ---------------------------------------------------------------------------
# 6 & 7. Platform-Safe Caption Horizontal Margin + Agency-Grade Skia Kinetic Polish
# ---------------------------------------------------------------------------


def test_p10_reels_safe_horizontal_caption_margin_and_ass_margin_r() -> None:
    """Reels captions center inside [64, 883.2] px so even peak bounce stays strictly < 84% rail."""
    shaper = _SkiaHarfBuzzShaper(VAZIRMATN_FONT)
    long_en = ViralCaptionChunk(
        words=(
            ViralCaptionWord(0, "Extraordinary", 0, 400),
            ViralCaptionWord(1, "storytelling", 420, 900, is_power_word=True),
        ),
        start_ms=0,
        end_ms=900,
    )
    lc = shaper.layout_chunk(long_en, width=1080, y_center_px=1380, platform_profile="reels")
    assert lc.center_x == pytest.approx((64.0 + 883.2) * 0.5, abs=0.5)
    assert lc.words[0].pill_left >= 64.0 - 1.0
    assert lc.words[-1].pill_right <= 883.2 + 1.0

    # Rendered high-opacity caption ink/pill pixels at peak power-word pop stay < 84% (907 px).
    rgba = render_tiktok_frame_rgba(
        (long_en,),
        t_ms=520,
        font_path=VAZIRMATN_FONT,
        platform_profile="reels",
    )
    arr = np.frombuffer(rgba, dtype=np.uint8).reshape((1920, 1080, 4))
    solid_xs = np.where((arr[1240:1520, :, 3] > 180).any(axis=0))[0]
    assert solid_xs.size > 0
    assert int(solid_xs.max()) < int(0.84 * 1080)

    ass_reels = build_viral_tiktok_ass((long_en,), clip_duration_ms=2_000, platform_profile="reels")
    ass_gen = build_viral_tiktok_ass((long_en,), clip_duration_ms=2_000, platform_profile="generic")
    default_reels = next(ln for ln in ass_reels.splitlines() if ln.startswith("Style: Default,"))
    default_gen = next(ln for ln in ass_gen.splitlines() if ln.startswith("Style: Default,"))
    reels_margin_r = int(default_reels.split(",")[20])
    gen_margin_r = int(default_gen.split(",")[20])
    assert reels_margin_r == 197
    assert reels_margin_r > gen_margin_r


def test_p10_skia_kinetic_polish_ltr_gap_fast_pill_fade_and_active_word_pop() -> None:
    """LTR uses tighter 0.30*px gap than RTL 0.48*px; active pill starts vivid (alpha>=0.68) and
    hits full opacity by 25ms; active word animates over 80ms in _frame_state_key."""
    shaper = _SkiaHarfBuzzShaper(VAZIRMATN_FONT)
    en_chunk = ViralCaptionChunk(
        words=(
            ViralCaptionWord(0, "Fast", 1_000, 1_400),
            ViralCaptionWord(1, "cuts", 1_420, 1_850),
        ),
        start_ms=1_000,
        end_ms=1_850,
    )
    ckb_chunk = ViralCaptionChunk(
        words=(
            ViralCaptionWord(0, "پێش", 1_000, 1_400),
            ViralCaptionWord(1, "ئێمە", 1_420, 1_850),
        ),
        start_ms=1_000,
        end_ms=1_850,
    )
    lc_en = shaper.layout_chunk(en_chunk, width=1080, y_center_px=1380)
    lc_ckb = shaper.layout_chunk(ckb_chunk, width=1080, y_center_px=1380)
    gap_en = lc_en.words[1].x_origin - (lc_en.words[0].x_origin + lc_en.words[0].shaped.advance_px)
    gap_ckb = lc_ckb.words[0].x_origin - (
        lc_ckb.words[1].x_origin + lc_ckb.words[1].shaped.advance_px
    )
    assert gap_en == pytest.approx(lc_en.font_size_px * 0.30, abs=0.5)
    assert gap_ckb == pytest.approx(lc_ckb.font_size_px * 0.48, abs=0.5)

    # Active pill at dt=0 ms has alpha floor >= 0.68 (~173/255, never muddy translucent olive)
    # and reaches full 255/255 by dt=25 ms.
    tr = int(STUDIO_GOLD_PILL_HEX[1:3], 16)
    tg = int(STUDIO_GOLD_PILL_HEX[3:5], 16)
    tb = int(STUDIO_GOLD_PILL_HEX[5:7], 16)
    for dt_ms, min_alpha in ((0, 168), (25, 250)):
        rgba = render_tiktok_frame_rgba(
            (en_chunk,), t_ms=1_000 + dt_ms, font_path=VAZIRMATN_FONT, y_center_px=1380
        )
        arr = np.frombuffer(rgba, dtype=np.uint8).reshape((1920, 1080, 4))
        band = arr[1260:1500, :, :]
        gold = (
            (np.abs(band[:, :, 0].astype(int) - tr) <= 20)
            & (np.abs(band[:, :, 1].astype(int) - tg) <= 20)
            & (np.abs(band[:, :, 2].astype(int) - tb) <= 20)
            & (band[:, :, 3] > 100)
        )
        assert int(gold.sum()) > 2_000
        assert int(band[:, :, 3][gold].max()) >= min_alpha

    # _frame_state_key ticks through w_dt < 80 ms on word activation and settles at -1 >= 80 ms.
    preset = resolve_client_style_preset("viral_gold")
    k0 = _frame_state_key([lc_en], None, [], None, None, 1_430.0, preset)
    k1 = _frame_state_key([lc_en], None, [], None, None, 1_470.0, preset)
    k2 = _frame_state_key([lc_en], None, [], None, None, 1_510.0, preset)
    k3 = _frame_state_key([lc_en], None, [], None, None, 1_600.0, preset)
    assert k0 != k1
    assert k1 != k2
    assert k2 == k3
    assert k2[-1] == -1
