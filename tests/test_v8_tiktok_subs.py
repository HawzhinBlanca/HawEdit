"""Tests for HawEdit V8 Module 3 — Viral TikTok Animated Kurdish Subtitles (D-383)."""

from __future__ import annotations

import importlib
import json
import subprocess
from itertools import pairwise
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from hawedit.captions import (
    RTL_MARK,
    assert_ass_fonts_cover_kurdish,
    assert_captions_within_clip,
    ffprobe_for,
    find_ffmpeg,
    parse_dialogue_times,
    subtitle_filter,
)
from hawedit.transcripts import Word
from hawedit.v8.tiktok_subs import (
    KURDISH_PROCLITICS,
    POWER_PILL_HEX,
    STUDIO_GOLD_PILL_HEX,
    VISUAL_INTERRUPT_CHEST_Y_PX,
    VISUAL_INTERRUPT_MIN_START_MS,
    VISUAL_INTERRUPT_TOP_Y_PX,
    TikTokSubtitleError,
    ViralCaptionChunk,
    ViralCaptionWord,
    _split_directional_runs,
    build_viral_tiktok_ass,
    chunk_viral_kurdish_words,
    pace_viral_captions,
    pill_glide_progress,
    render_tiktok_frame_rgba,
    render_tiktok_overlay_video,
    render_tiktok_preview_png,
    spring_bounce_scale,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FONTS_DIR = REPO_ROOT / "assets" / "fonts"
VAZIRMATN_FONT = FONTS_DIR / "Vazirmatn.ttf"


def _words(tokens: list[str], *, dur_ms: int = 240, gap_ms: int = 30) -> list[Word]:
    out: list[Word] = []
    cursor = 0
    for token in tokens:
        out.append(Word(w=token, start_ms=cursor, end_ms=cursor + dur_ms, conf=0.98))
        cursor += dur_ms + gap_ms
    return out


# ---------------------------------------------------------------------------
# 1. Strict Viral TikTok Word Chunker
# ---------------------------------------------------------------------------


class TestChunkViralKurdishWords:
    def test_empty_returns_empty_tuple(self) -> None:
        assert chunk_viral_kurdish_words([]) == ()

    def test_long_words_and_power_words_always_solo(self) -> None:
        words = _words(
            [
                "پێش",
                "ئەوەی",
                "کوردییەکەیان",  # 12 chars -> solo
                "ڕێستۆرانتەکە",  # 12 chars -> solo
                "بەجێی",
                "ناهێڵم",
            ]
        )
        chunks = chunk_viral_kurdish_words(words, power_word_indices={2})
        assert [c.text for c in chunks] == [
            "پێش ئەوەی",
            "کوردییەکەیان",
            "ڕێستۆرانتەکە",
            "بەجێی ناهێڵم",
        ]
        assert [len(c.words) for c in chunks] == [2, 1, 1, 2]
        assert chunks[1].has_power_word is True
        assert chunks[1].words[0].is_power_word is True
        assert chunks[2].has_power_word is False

    def test_short_power_word_forces_solo_chunk(self) -> None:
        words = _words(["ئەمە", "زۆر", "گرنگە", "بۆ", "تۆ"])
        chunks = chunk_viral_kurdish_words(words, power_word_indices={2})
        assert [c.text for c in chunks] == ["ئەمە زۆر", "گرنگە", "بۆ تۆ"]
        assert chunks[1].has_power_word is True
        assert len(chunks[1].words) == 1

    def test_punctuation_stripped_for_long_word_threshold(self) -> None:
        # "ئەوەی..." has 5 letters stripped (< 8), so it pairs normally with "پێش".
        words = _words(["پێش", "ئەوەی..."])
        chunks = chunk_viral_kurdish_words(words)
        assert [c.text for c in chunks] == ["پێش ئەوەی..."]
        assert len(chunks[0].words) == 2

    def test_default_two_word_rhythm_never_four_words(self) -> None:
        # 20 ultra-short 2-char words must NEVER produce any 4-word chunk.
        words = _words(["من", "تۆ", "با", "وا"] * 5)
        chunks = chunk_viral_kurdish_words(words)
        assert all(1 <= len(c.words) <= 3 for c in chunks)
        for chunk in chunks:
            if len(chunk.words) == 3:
                assert len(chunk.text) <= 14

    def test_three_words_allowed_only_within_14_chars_and_pause_limit(self) -> None:
        # "لە ناو ماڵ" = 10 chars <= 14 -> clean 3-word chunk
        short_3 = _words(["لە", "ناو", "ماڵ"])
        chunks = chunk_viral_kurdish_words(short_3)
        assert [c.text for c in chunks] == ["لە ناو ماڵ"]
        assert len(chunks[0].words) == 3
        assert len(chunks[0].text) <= 14

        # Same 3 words with a >260 ms pause before the 3rd word -> must split!
        paused = [
            Word("لە", 0, 200, 0.99),
            Word("ناو", 220, 420, 0.99),
            Word("ماڵ", 750, 980, 0.99),  # 330 ms pause > 260 ms
        ]
        paused_chunks = chunk_viral_kurdish_words(paused)
        assert [c.text for c in paused_chunks] == ["لە ناو", "ماڵ"]

    def test_three_words_forbidden_when_over_14_chars(self) -> None:
        # "سڵاو لە هەمووان" = 15 chars > 14; middle word "لە" is a Kurdish proclitic,
        # so it must NOT dangle at the end of a 2-word chunk ("سڵاو لە") — it attaches forward!
        words = _words(["سڵاو", "لە", "هەمووان"])
        chunks = chunk_viral_kurdish_words(words)
        assert [c.text for c in chunks] == ["سڵاو", "لە هەمووان"]
        assert all(len(c.words) <= 2 for c in chunks)

    def test_kurdish_proclitic_never_dangles_when_attachable(self) -> None:
        # Middle proclitic "و" inside <=14 chars forms crisp 3-word unit "من و تۆ".
        assert [c.text for c in chunk_viral_kurdish_words(_words(["من", "و", "تۆ"]))] == ["من و تۆ"]
        # Every listed proclitic triggers non-dangling behavior when total > 14 chars.
        for proc in sorted(KURDISH_PROCLITICS):
            words = _words(["دەنگدان", proc, "هەمووان"])
            chunks = chunk_viral_kurdish_words(words)
            assert chunks[0].words[-1].text != proc
            assert chunks[1].words[0].text == proc

    def test_sentence_terminal_punctuation_splits_chunks(self) -> None:
        words = _words(["باشە.", "ئێستا", "بڕۆین"])
        chunks = chunk_viral_kurdish_words(words)
        assert [c.text for c in chunks] == ["باشە.", "ئێستا بڕۆین"]

    def test_proclitic_lookahead_widened_for_emphasis_pause(self) -> None:
        # 350 ms emphasis pause after 'کە' (between 260 and 450 ms) must not dangle 'هەیە کە'.
        words = [
            Word("هەیە", 0, 300, 0.99),
            Word("کە", 320, 500, 0.99),
            Word("باگراوندێکی", 850, 1_400, 0.99),
        ]
        chunks = chunk_viral_kurdish_words(words)
        assert chunks[0].text == "هەیە"
        assert chunks[0].words[-1].text != "کە"

        # 3-word candidate ending in proclitic with 380 ms emphasis pause also avoids dangling.
        words_3 = [
            Word("من", 0, 180, 0.99),
            Word("بڵێم", 200, 400, 0.99),
            Word("کە", 420, 560, 0.99),
            Word("جوانە", 940, 1_260, 0.99),
        ]
        chunks_3 = chunk_viral_kurdish_words(words_3)
        assert chunks_3[0].text == "من بڵێم"
        assert chunks_3[0].words[-1].text != "کە"

        # Hard break or > 450 ms pause still forbids lookahead across the boundary.
        chunks_hard = chunk_viral_kurdish_words(words, hard_breaks_ms=[650])
        assert chunks_hard[0].text == "هەیە کە"
        words_long_gap = [
            Word("هەیە", 0, 300, 0.99),
            Word("کە", 320, 500, 0.99),
            Word("باگراوندێکی", 1_000, 1_550, 0.99),
        ]
        assert chunk_viral_kurdish_words(words_long_gap)[0].text == "هەیە کە"

    def test_invalid_inputs_fail_stop(self) -> None:
        with pytest.raises(ValueError, match="max_short_3_chars"):
            chunk_viral_kurdish_words([], max_short_3_chars=2)
        with pytest.raises(ValueError, match="long_word_chars"):
            chunk_viral_kurdish_words([], long_word_chars=0)
        with pytest.raises(ValueError, match="pause_split_ms"):
            chunk_viral_kurdish_words([], pause_split_ms=-1)
        with pytest.raises(ValueError, match="1..3 words"):
            ViralCaptionChunk(
                words=tuple(ViralCaptionWord(i, "با", i * 100, i * 100 + 80) for i in range(4)),
                start_ms=0,
                end_ms=380,
            )


# ---------------------------------------------------------------------------
# 2. Physics Curves
# ---------------------------------------------------------------------------


class TestPhysicsCurves:
    def test_spring_bounce_curve(self) -> None:
        assert spring_bounce_scale(0.0) == pytest.approx(0.82)
        assert spring_bounce_scale(70.0) == pytest.approx(1.07)
        assert spring_bounce_scale(140.0) == pytest.approx(1.00)
        assert spring_bounce_scale(500.0) == pytest.approx(1.00)
        assert 0.82 < spring_bounce_scale(25.0) < 1.07
        assert 1.00 < spring_bounce_scale(105.0) < 1.07

    def test_pill_glide_curve(self) -> None:
        assert pill_glide_progress(0.0) == pytest.approx(0.0)
        assert pill_glide_progress(30.0) > 0.5  # ease-out accelerates early
        assert pill_glide_progress(60.0) == pytest.approx(1.0)
        assert pill_glide_progress(120.0) == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 3. Skia + HarfBuzz Viral RGBA Renderer & Streaming Overlay
# ---------------------------------------------------------------------------


def _color_centroid_x(
    rgba_bytes: bytes,
    *,
    width: int,
    height: int,
    target_hex: str,
    y_min: int,
    y_max: int,
    tol: int = 24,
) -> tuple[int, float]:
    arr = np.frombuffer(rgba_bytes, dtype=np.uint8).reshape((height, width, 4))
    band = arr[y_min:y_max]
    r, g, b = int(target_hex[1:3], 16), int(target_hex[3:5], 16), int(target_hex[5:7], 16)
    mask = (
        (band[:, :, 3] >= 220)
        & (np.abs(band[:, :, 0].astype(np.int16) - r) <= tol)
        & (np.abs(band[:, :, 1].astype(np.int16) - g) <= tol)
        & (np.abs(band[:, :, 2].astype(np.int16) - b) <= tol)
    )
    xs = np.nonzero(mask)[1]
    if xs.size == 0:
        return 0, 0.0
    return int(xs.size), float(xs.mean())


class TestSkiaHarfBuzzRenderer:
    def test_rtl_active_pill_glides_right_to_left_and_power_word_uses_lime(self) -> None:
        words = [
            Word("پێش", 0, 400, 0.99),
            Word("ئەوەی", 400, 900, 0.99),
            Word("کوردییەکەیان", 950, 1600, 0.99),
        ]
        chunks = chunk_viral_kurdish_words(words, power_word_indices={2})

        # Word 0 active (t=200ms) -> gold pill on RIGHT side of center
        f_w0 = render_tiktok_frame_rgba(
            chunks,
            t_ms=200,
            font_path=VAZIRMATN_FONT,
            hook_title_ckb="چیرۆکی ڕێستۆرانتە کوردییەکە",
        )
        assert len(f_w0) == 1080 * 1920 * 4
        # Empty corner pixel must remain 100% transparent
        assert f_w0[0:4] == b"\x00\x00\x00\x00"
        cnt0, x0 = _color_centroid_x(
            f_w0, width=1080, height=1920, target_hex=STUDIO_GOLD_PILL_HEX, y_min=1200, y_max=1560
        )

        # Mid-glide (t=425ms = 25ms into 60ms glide) -> pill strictly between x0 and x1
        f_mid = render_tiktok_frame_rgba(chunks, t_ms=425, font_path=VAZIRMATN_FONT)
        cnt_mid, x_mid = _color_centroid_x(
            f_mid, width=1080, height=1920, target_hex=STUDIO_GOLD_PILL_HEX, y_min=1200, y_max=1560
        )

        # Word 1 active (t=550ms) -> gold pill settled on LEFT side of center
        f_w1 = render_tiktok_frame_rgba(chunks, t_ms=550, font_path=VAZIRMATN_FONT)
        cnt1, x1 = _color_centroid_x(
            f_w1, width=1080, height=1920, target_hex=STUDIO_GOLD_PILL_HEX, y_min=1200, y_max=1560
        )

        assert cnt0 > 5000
        assert cnt_mid > 5000
        assert cnt1 > 5000
        # True RTL order: word 0 is rightmost, glides leftward toward word 1
        assert x0 > x_mid > x1
        assert x0 > 540.0
        assert x1 < 540.0

        # Hook title pixels present in top band at t=200ms, absent at t=2600ms
        arr_hook = np.frombuffer(f_w0, dtype=np.uint8).reshape((1920, 1080, 4))
        assert int((arr_hook[220:460, :, 3] > 100).sum()) > 15_000

        f_after_hook = render_tiktok_frame_rgba(
            chunks,
            t_ms=2600,
            font_path=VAZIRMATN_FONT,
            hook_title_ckb="چیرۆکی ڕێستۆرانتە کوردییەکە",
        )
        arr_after = np.frombuffer(f_after_hook, dtype=np.uint8).reshape((1920, 1080, 4))
        assert int((arr_after[220:460, :, 3] > 0).sum()) == 0

        # Power word beat (t=1200ms) renders vibrant Electric Lime (#B8FF2E) pill centered inside
        # the Reels right-rail-safe caption span ([64, 883.2] px -> center_x ~ 473.6 px).
        f_power = render_tiktok_frame_rgba(chunks, t_ms=1200, font_path=VAZIRMATN_FONT)
        cnt_lime, x_lime = _color_centroid_x(
            f_power, width=1080, height=1920, target_hex=POWER_PILL_HEX, y_min=1200, y_max=1560
        )
        assert cnt_lime > 10_000
        assert 440.0 < x_lime < 515.0

    def test_mixed_kurdish_english_loanwords_shape_cleanly(self, tmp_path: Path) -> None:
        words = [
            Word("لە", 0, 220, 0.99),
            Word("ChatGPT", 240, 620, 0.99),
            Word("100%", 660, 950, 0.99),
            Word("کوردی", 970, 1300, 0.99),
        ]
        chunks = chunk_viral_kurdish_words(words)
        out_png = render_tiktok_preview_png(
            chunks,
            t_ms=350,
            output_png=tmp_path / "mixed_rtl_ltr.png",
            font_path=VAZIRMATN_FONT,
        )
        assert out_png.is_file()
        assert out_png.stat().st_size > 10_000

    def test_render_overlay_video_mov_and_mkv_with_alpha(self, tmp_path: Path) -> None:
        ffmpeg = find_ffmpeg()
        assert ffmpeg is not None, "pinned FFmpeg is required for V8 overlay test"
        ffprobe = ffprobe_for(ffmpeg)

        words = [
            Word("بەجێی", 0, 350, 0.99),
            Word("ناهێڵم", 370, 750, 0.99),
            Word("ڕێستۆرانتەکە", 800, 1300, 0.99),
        ]
        chunks = chunk_viral_kurdish_words(words, power_word_indices={2})

        for ext, expected_pix_fmt in ((".mov", "argb"), (".mkv", "rgba")):
            out_path = tmp_path / f"overlay{ext}"
            produced = render_tiktok_overlay_video(
                chunks,
                duration_ms=1400,
                output_mov_or_mkv=out_path,
                font_path=VAZIRMATN_FONT,
                hook_title_ckb="پێش ئەوەی کوردییەکەیان بزانیت",
                fps=25.0,
                ffmpeg=ffmpeg,
            )
            assert produced == out_path
            assert out_path.stat().st_size > 20_000

            probe_raw = subprocess.check_output(
                [
                    str(ffprobe),
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=width,height,pix_fmt,nb_frames",
                    "-of",
                    "json",
                    str(out_path),
                ],
                text=True,
            )
            stream = json.loads(probe_raw)["streams"][0]
            assert stream["width"] == 1080
            assert stream["height"] == 1920
            assert stream["pix_fmt"] == expected_pix_fmt

    def test_strict_fail_stop_on_bad_inputs_and_missing_deps(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        chunks = chunk_viral_kurdish_words([Word("پێش", 0, 300, 0.99)])
        with pytest.raises(ValueError, match=r"\.mov or \.mkv"):
            render_tiktok_overlay_video(
                chunks,
                duration_ms=500,
                output_mov_or_mkv=tmp_path / "bad.mp4",
                font_path=VAZIRMATN_FONT,
            )
        with pytest.raises(TikTokSubtitleError, match="does not exist"):
            render_tiktok_frame_rgba(
                chunks,
                t_ms=100,
                font_path=tmp_path / "missing.ttf",
            )

        real_import_module = importlib.import_module

        def block_skia(name: str, package: str | None = None) -> object:
            if name == "skia":
                raise ImportError("simulated missing skia")
            return real_import_module(name, package)

        monkeypatch.setattr(importlib, "import_module", block_skia)
        with pytest.raises(TikTokSubtitleError, match="skia-python is required"):
            render_tiktok_frame_rgba(chunks, t_ms=100, font_path=VAZIRMATN_FONT)


# ---------------------------------------------------------------------------
# 4. Zero-Dep libass Viral Fallback (0.00 px ghosting)
# ---------------------------------------------------------------------------


class TestBuildViralTikTokAss:
    def test_ass_structure_spring_bounce_zero_ghosting_and_font_coverage(
        self, tmp_path: Path
    ) -> None:
        words = [
            Word("پێش", 1000, 1400, 0.99),
            Word("ئەوەی", 1420, 1850, 0.99),
            Word("کوردییەکەیان", 1900, 2600, 0.99),
            Word("بەجێی", 2650, 3050, 0.99),
            Word("ناهێڵم", 3080, 3550, 0.99),
        ]
        chunks = chunk_viral_kurdish_words(words, power_word_indices={2})
        ass_text = build_viral_tiktok_ass(
            chunks,
            clip_in_ms=1000,
            clip_duration_ms=2800,
            hook_title_ckb="چیرۆکی ڕێستۆرانتە کوردییەکە",
        )

        assert "WrapStyle: 2" in ass_text
        assert "PlayResX: 1080" in ass_text
        assert "PlayResY: 1920" in ass_text
        assert RTL_MARK in ass_text
        # Never uses \clip (eliminating \clip + \fscx glyph ghosting)
        assert r"\clip" not in ass_text
        # Solo 1-word beat carries the exact spring-bounce animation + electric lime power tint
        assert r"\fscx84\fscy84\t(0,65,\fscx108\fscy108)\t(65,130,\fscx100\fscy100)" in ass_text
        assert r"\c&H002EFFB8&" in ass_text
        assert r"\c&H0000D7FF&" in ass_text

        # All Default-layer dialogue slices must be strictly non-overlapping (0.00 px ghosting)
        default_lines = [line for line in ass_text.splitlines() if line.startswith("Dialogue: 0,")]
        assert len(default_lines) == 5  # 2 slices + 1 solo + 2 slices
        default_only_ass = "\n".join(
            line for line in ass_text.splitlines() if not line.startswith("Dialogue: 1,")
        )
        times = parse_dialogue_times(default_only_ass)
        for (_, prev_end), (next_start, _) in pairwise(times):
            assert next_start >= prev_end

        assert_captions_within_clip(ass_text, 2800)
        assert_ass_fonts_cover_kurdish(ass_text, FONTS_DIR)

        # Render one real frame via FFmpeg libass with shaping=complex to prove runtime validity
        ffmpeg = find_ffmpeg()
        assert ffmpeg is not None
        ass_path = tmp_path / "viral.ass"
        ass_path.write_text(ass_text, encoding="utf-8")
        out_png = tmp_path / "viral_ass_frame.png"
        vf = subtitle_filter(ass_path, FONTS_DIR)
        subprocess.run(
            [
                str(ffmpeg),
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=1080x1920:r=25:d=2.8",
                "-vf",
                vf,
                "-ss",
                "1.1",
                "-frames:v",
                "1",
                str(out_png),
            ],
            check=True,
        )
        assert out_png.is_file()
        assert out_png.stat().st_size > 15_000

    def test_ass_validation_rejects_bad_bounds(self) -> None:
        with pytest.raises(ValueError, match="clip_in_ms"):
            build_viral_tiktok_ass([], clip_in_ms=-10)
        with pytest.raises(ValueError, match="clip_duration_ms"):
            build_viral_tiktok_ass([], clip_duration_ms=0)
        with pytest.raises(ValueError, match="font_size"):
            build_viral_tiktok_ass([], font_size=0)


class TestVisualInterruptsAndBidiD387:
    def test_mixed_latin_arabic_bidi_runs_preserve_ltr_ai_and_rtl_suffix(
        self, tmp_path: Path
    ) -> None:
        # AI stays strictly LTR while Kurdish suffix joins in RTL on the left.
        assert _split_directional_runs("AIـەکە", base_rtl=True) == [
            ("AI", False),
            ("ـەکە", True),
        ]
        # Hyphen and space between Latin and Kurdish resolve to base RTL so they stay between runs.
        assert _split_directional_runs("AI-یەکە", base_rtl=True) == [
            ("AI", False),
            ("-یەکە", True),
        ]
        assert _split_directional_runs("AI و مرۆڤ", base_rtl=True) == [
            ("AI", False),
            (" و مرۆڤ", True),
        ]
        assert _split_directional_runs("GPT-5ی", base_rtl=True) == [
            ("GPT-5", False),
            ("ی", True),
        ]
        assert _split_directional_runs("100%", base_rtl=True) == [("100%", False)]

        # Real 1080x1920 PNG proof rendering AIـەکە + top visual interrupt without errors or tofu.
        words = [Word("لە", 3000, 3400, 0.99), Word("AIـەکە", 3400, 4200, 0.99)]
        chunks = chunk_viral_kurdish_words(words)
        out_png = render_tiktok_preview_png(
            chunks,
            t_ms=3600,
            output_png=tmp_path / "bidi_ai_proof_1080x1920.png",
            font_path=VAZIRMATN_FONT,
            visual_interrupts=[(3000, 4800, "AI و مرۆڤ لەسەر کۆمپیوتەر", "top")],
        )
        assert out_png.is_file()
        assert out_png.stat().st_size > 20_000

    def test_visual_interrupts_render_top_and_chest_without_hook_or_pill_collision(
        self, tmp_path: Path
    ) -> None:
        chunks = chunk_viral_kurdish_words(
            [
                Word("لەسەر", 3000, 3600, 0.99),
                Word("کۆمپیوتەر", 3600, 4400, 0.99),
                Word("بەجێی", 5000, 5600, 0.99),
                Word("ناهێڵم", 5600, 6400, 0.99),
            ]
        )
        interrupts = [
            # Starts at 1800 ms, MUST clamp to >= 2600 ms so it never collides with 0..2400 ms hook!
            (1800, 4600, "لەسەر کۆمپیوتەرەکەی خۆت", "top"),
            (5000, 6600, "شتێک کە مرۆڤ نەیدۆزیوەتەوە", "chest"),
        ]

        # At t=2000 ms (during hook window, before 2600 ms): NO lime interrupt border yet.
        f_early = render_tiktok_frame_rgba(
            chunks,
            t_ms=2000,
            font_path=VAZIRMATN_FONT,
            hook_title_ckb="چیرۆکی کوردییەکە",
            visual_interrupts=interrupts,
        )
        lime_early, _ = _color_centroid_x(
            f_early, width=1080, height=1920, target_hex=POWER_PILL_HEX, y_min=80, y_max=340
        )
        assert lime_early == 0

        # At t=3500 ms: top interrupt rendered cleanly centered near y=210 px with lime border.
        f_top = render_tiktok_frame_rgba(
            chunks,
            t_ms=3500,
            font_path=VAZIRMATN_FONT,
            visual_interrupts=interrupts,
        )
        arr_top = np.frombuffer(f_top, dtype=np.uint8).reshape((1920, 1080, 4))
        top_band_alpha = arr_top[
            VISUAL_INTERRUPT_TOP_Y_PX - 110 : VISUAL_INTERRUPT_TOP_Y_PX + 110, :, 3
        ]
        assert int((top_band_alpha > 180).sum()) > 15_000
        lime_top, _ = _color_centroid_x(
            f_top, width=1080, height=1920, target_hex=POWER_PILL_HEX, y_min=80, y_max=340
        )
        assert lime_top > 800

        # At t=5800 ms: chest interrupt near y=1130 px and bottom pill near y=1380 px (clean gap).
        f_chest = render_tiktok_frame_rgba(
            chunks,
            t_ms=5800,
            font_path=VAZIRMATN_FONT,
            visual_interrupts=interrupts,
        )
        arr_chest = np.frombuffer(f_chest, dtype=np.uint8).reshape((1920, 1080, 4))
        chest_alpha = arr_chest[
            VISUAL_INTERRUPT_CHEST_Y_PX - 110 : VISUAL_INTERRUPT_CHEST_Y_PX + 110, :, 3
        ]
        assert int((chest_alpha > 180).sum()) > 15_000
        # Gap between chest badge bottom (~1190) and bottom TikTok pill top (~1295) stays clean.
        gap_band = arr_chest[1220:1270, :, 3]
        assert int((gap_band > 150).sum()) == 0

        # After interrupt end (t=6800 ms): chest band completely transparent again.
        f_after = render_tiktok_frame_rgba(
            chunks,
            t_ms=6800,
            font_path=VAZIRMATN_FONT,
            visual_interrupts=interrupts,
        )
        arr_after = np.frombuffer(f_after, dtype=np.uint8).reshape((1920, 1080, 4))
        assert int((arr_after[1000:1240, :, 3] > 0).sum()) == 0

        # End-to-end streaming .mov encode verifies dirty-band visual interrupt rendering.
        ffmpeg = find_ffmpeg()
        assert ffmpeg is not None
        mov_path = render_tiktok_overlay_video(
            chunks,
            duration_ms=4200,
            output_mov_or_mkv=tmp_path / "interrupt_overlay.mov",
            font_path=VAZIRMATN_FONT,
            visual_interrupts=[(2700, 4000, "لەسەر کۆمپیوتەرەکەی خۆت", "top")],
            fps=25.0,
            ffmpeg=ffmpeg,
        )
        assert mov_path.stat().st_size > 20_000

        # Extract frame at 3.20s from encoded .mov and verify top interrupt pixels are present.
        raw_rgba = subprocess.check_output(
            [
                str(ffmpeg),
                "-v",
                "error",
                "-ss",
                "3.20",
                "-i",
                str(mov_path),
                "-frames:v",
                "1",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgba",
                "pipe:1",
            ]
        )
        arr_mov = np.frombuffer(raw_rgba, dtype=np.uint8).reshape((1920, 1080, 4))
        assert int((arr_mov[110:310, :, 3] > 180).sum()) > 15_000

    def test_ass_renders_visual_interrupts_and_rejects_invalid_specs(self) -> None:
        chunks = chunk_viral_kurdish_words([Word("کوردی", 3000, 3800, 0.99)])
        ass_text = build_viral_tiktok_ass(
            chunks,
            clip_in_ms=0,
            clip_duration_ms=6000,
            hook_title_ckb="سەرەتا",
            visual_interrupts=[
                (2000, 4200, "لەسەر کۆمپیوتەرەکەی خۆت", "top"),
                (4400, 5800, "شتێک کە مرۆڤ نەیدۆزیوەتەوە", "chest"),
            ],
        )
        assert "Style: InterruptTop," in ass_text
        assert "Style: InterruptChest," in ass_text
        # Every V8 ASS style must use Encoding=-1 (D-334) so libass keeps Kurdish RTL word order.
        style_lines = [line for line in ass_text.splitlines() if line.startswith("Style:")]
        assert style_lines and all(line.endswith(",-1") for line in style_lines)
        # Top interrupt clamped to >= 2600 ms (0:00:02.60) so it never overlaps hook card.
        assert (
            f"Dialogue: 2,0:00:0{VISUAL_INTERRUPT_MIN_START_MS // 1000}.60,0:00:04.20,InterruptTop"
            in ass_text
        )
        assert "Dialogue: 2,0:00:04.40,0:00:05.80,InterruptChest" in ass_text
        assert_captions_within_clip(ass_text, 6000)
        assert_ass_fonts_cover_kurdish(ass_text, FONTS_DIR)

        with pytest.raises(ValueError, match="position"):
            build_viral_tiktok_ass(chunks, visual_interrupts=[(3000, 4000, "کوردی", "bottom")])
        with pytest.raises(ValueError, match="time range"):
            build_viral_tiktok_ass(chunks, visual_interrupts=[(4000, 3000, "کوردی", "top")])
        with pytest.raises(ValueError, match="empty"):
            build_viral_tiktok_ass(chunks, visual_interrupts=[(3000, 4000, "   ", "top")])


def test_chunk_viral_kurdish_words_splits_multi_token_repaired_words() -> None:
    """Multi-word ASR repairs (e.g. 'جوابت ئەیاتەوە') never violate the <=3-word / <=14-char law."""
    words = (
        Word("لە", 0, 150, 0.99),
        Word("ناو", 180, 340, 0.99),
        Word("جوابت ئەیاتەوە", 380, 980, 0.98),
        Word("ئێستا", 1020, 1300, 0.99),
    )
    chunks = chunk_viral_kurdish_words(words)
    for chunk in chunks:
        rendered = " ".join(w.text for w in chunk.words)
        toks = rendered.split()
        assert 1 <= len(toks) <= 3, f"Chunk exceeded 3 tokens: {rendered!r}"
        if len(toks) == 3:
            assert len(rendered) <= 14, f"3-word chunk exceeded 14 chars: {rendered!r}"


def test_paced_captions_keep_highlights_and_respect_speech_and_clip_boundaries() -> None:
    from hawedit.v8.tiktok_subs import pace_viral_captions

    words = (
        Word("دەستپێکەکە", 0, 190, 0.99),
        Word("باشە", 190, 440, 0.99),
        Word("زۆرە.", 440, 550, 0.99),
        Word("کۆتایی", 900, 1100, 0.99),
    )
    chunks = pace_viral_captions(words, duration_ms=1300, power_word_indices={0})
    assert [c.text for c in chunks] == ["دەستپێکەکە باشە زۆرە.", "کۆتایی"]
    assert [c.end_ms for c in chunks] == [900, 1300]
    assert [(w.start_ms, w.end_ms) for c in chunks for w in c.words] == [
        (w.start_ms, w.end_ms) for w in words
    ]
    assert chunks[0].words[0].is_power_word


def test_build_viral_ass_centers_captions_on_divider_during_split_screen() -> None:
    words = (
        Word("کوردی", 100, 500, 0.99),
        Word("تازە", 520, 900, 0.99),
        Word("دوای", 2100, 2600, 0.99),
    )
    chunks = chunk_viral_kurdish_words(words)
    ass = build_viral_tiktok_ass(
        chunks,
        clip_duration_ms=3000,
        hook_title_ckb="ئیشە تازەکان چییە",
        split_screen_windows_ms=((0, 1500),),
    )
    assert "Style: HookTitle," in ass and ",8,70,70,56," in ass
    dialogues = [line for line in ass.splitlines() if line.startswith("Dialogue: 0,")]
    assert any(r"\an5\pos(474,960)" in line and "کوردی" in line for line in dialogues)
    assert all(r"\an5\pos(474,960)" not in line for line in dialogues if "دوای" in line)

    # End-card guard still suppresses split-screen centering when clip_duration_ms is None.
    ec_words = (
        Word("سەرەتا", 100, 600, 0.99),
        Word("کۆتایی", 4200, 4800, 0.99),
    )
    ec_ass = build_viral_tiktok_ass(
        chunk_viral_kurdish_words(ec_words),
        clip_duration_ms=None,
        split_screen_windows_ms=((0, 5000),),
        end_card=("بەشداری بکە", None, "@hawedit"),
    )
    ec_dialogues = [line for line in ec_ass.splitlines() if line.startswith("Dialogue: 0,")]
    assert any(r"\an5\pos(474,960)" in line and "سەرەتا" in line for line in ec_dialogues)
    assert all(r"\an5\pos(474,960)" not in line for line in ec_dialogues if "کۆتایی" in line)


def test_d415_atomic_numeral_unit_binding_and_display_split_fusions() -> None:
    """D-415: Numbers stay bound to units across chunking/pacing, and ASR splits fuse cleanly."""
    from hawedit.v8.tiktok_subs import _is_numeral_unit_pair, pace_viral_captions

    assert _is_numeral_unit_pair("1", "گرام")
    assert _is_numeral_unit_pair("١٠٠", "ساڵ")
    assert _is_numeral_unit_pair("یەک", "گرامی")
    assert _is_numeral_unit_pair("50", "%")
    assert not _is_numeral_unit_pair("100.", "ساڵ")
    assert not _is_numeral_unit_pair("کتێب", "گرام")

    # 'پێویستە 100 ساڵ دوای' (> 14 chars for 3 words) must emit ['پێویستە', '100 ساڵ', 'دوای']
    # and NEVER ['پێویستە 100', 'ساڵ دوای']!
    raw_num_words = (
        Word("پێویستە", 0, 260, 0.99),
        Word("100", 280, 460, 0.99),
        Word("ساڵ", 480, 700, 0.99),
        Word("دوای", 720, 960, 0.99),
        Word("تەنها", 1000, 1200, 0.99),
        Word("1", 1220, 1340, 0.99),
        Word("گرام", 1360, 1600, 0.99),
        Word("ئاڵتوون", 1620, 1950, 0.99),
    )
    chunks = chunk_viral_kurdish_words(raw_num_words, power_word_indices={1})
    texts = [c.text for c in chunks]
    assert any("100 ساڵ" in t for t in texts), texts
    assert any("1 گرام" in t for t in texts), texts

    # Micro-orphan rebalancer in pace_viral_captions must never split numeral from unit.
    rebalance_words = (
        Word("ئێستا", 0, 420, 0.99),
        Word("بە", 430, 560, 0.99),
        Word("یەک", 570, 700, 0.99),
        Word("گرام", 710, 790, 0.99),  # tiny tail window triggers micro-orphan pass
    )
    paced = pace_viral_captions(rebalance_words, duration_ms=850)
    assert any("یەک گرام" in c.text for c in paced), [c.text for c in paced]

    # Hard break between numeral and unit IS respected.
    hb_words = (Word("100", 0, 300, 0.99), Word("ساڵ", 320, 620, 0.99))
    hb_chunks = chunk_viral_kurdish_words(hb_words, hard_breaks_ms=(310,))
    assert [c.text for c in hb_chunks] == ["100", "ساڵ"]

    # Compound numeral+scale+unit chains ('دوو ملیۆن دۆلار', 'بە 1 سەد گرام') never split,
    # verified across 5,000 seeded random fuzz trials with zero < 160 ms flash cues.
    ws_comp1 = [
        Word("دوو", 0, 240, 0.95),
        Word("ملیۆن", 280, 520, 0.95),
        Word("دۆلار", 560, 800, 0.95),
        Word("بەردێکی", 840, 1100, 0.95),
    ]
    assert [c.text for c in chunk_viral_kurdish_words(ws_comp1)] == ["دوو ملیۆن دۆلار", "بەردێکی"]
    ws_comp2 = [
        Word("بە", 0, 180, 0.95),
        Word("1", 220, 420, 0.95),
        Word("سەد", 460, 680, 0.95),
        Word("گرام", 720, 960, 0.95),
    ]
    assert [c.text for c in chunk_viral_kurdish_words(ws_comp2)] == ["بە", "1 سەد گرام"]

    import random

    rng = random.Random(20261203)
    fuzz_pool = [
        "1",
        "2",
        "100",
        "١٠٠",
        "یەک",
        "دوو",
        "سێ",
        "سەد",
        "هەزار",
        "ملیۆن",
        "ملیار",
        "گرام",
        "گرامی",
        "ساڵ",
        "دۆلار",
        "چرکە",
        "%",
        "بە",
        "لە",
        "بۆ",
        "بەردێکی",
        "ژیریی",
        "مادە",
    ]
    for _ in range(5_000):
        k = rng.randint(1, 12)
        cur = 0
        f_words: list[Word] = []
        for _ in range(k):
            d_ms = rng.randint(100, 300)
            g_ms = rng.choice([25, 60, 140, 320, 520])
            f_words.append(Word(rng.choice(fuzz_pool), cur, cur + d_ms, 0.98))
            cur += d_ms + g_ms
        f_ch = chunk_viral_kurdish_words(f_words)
        for c_a, c_b in pairwise(f_ch):
            if c_b.start_ms - c_a.end_ms <= 450:
                assert not _is_numeral_unit_pair(c_a.words[-1].text, c_b.words[0].text)
        f_pc = pace_viral_captions(f_words, duration_ms=cur + 400)
        for c_a, c_b in pairwise(f_pc):
            if c_b.words[0].start_ms - c_a.words[-1].end_ms <= 450:
                assert not _is_numeral_unit_pair(c_a.words[-1].text, c_b.words[0].text)
        assert all(c.end_ms - c.start_ms >= 160 for c in f_pc)

    # Display-only 2-to-1 fusions preserve prev.index, timestamps, hard_breaks, and context guard.
    split_words = [
        Word("مرۆڤ", 0, 250, 0.99),
        Word("نەدۆزیوە", 270, 550, 0.99),
        Word("تۆ،", 580, 740, 0.99),
        Word("کاڵکوڵەی", 800, 1080, 0.99),
        Word("شنی", 1120, 1300, 0.99),
        Word("ژیریی", 1350, 1600, 0.99),
        Word("دەست", 1630, 1810, 0.99),
        Word("کرد", 1840, 2020, 0.99),
        Word("بە", 2100, 2240, 0.99),
        Word("دەست", 2260, 2440, 0.99),
        Word("کرد", 2470, 2660, 0.99),
    ]
    fused_chunks = chunk_viral_kurdish_words(split_words)
    flat_words = [w for c in fused_chunks for w in c.words]
    flat_texts = [w.text for w in flat_words]
    assert "نەدۆزیوەتەوە،" in flat_texts, flat_texts
    assert "کاڵکوڵەیشنی" in flat_texts, flat_texts
    assert "دەستکرد" in flat_texts, flat_texts
    # Non-AI 'بە دەست کرد' stays separate ('دەست', 'کرد') and input Word objects are untouched.
    assert flat_texts[-2:] == ["دەست", "کرد"]
    assert split_words[1].w == "نەدۆزیوە" and split_words[2].w == "تۆ،"
    fused_nadoz = next(w for w in flat_words if w.text == "نەدۆزیوەتەوە،")
    assert (fused_nadoz.index, fused_nadoz.start_ms, fused_nadoz.end_ms) == (1, 270, 740)

    # Gap > 220 ms or hard_breaks_ms prevents bogus fusion.
    no_fuse = chunk_viral_kurdish_words((Word("دۆزیوە", 0, 300, 0.99), Word("تۆ", 560, 800, 0.99)))
    assert [w.text for c in no_fuse for w in c.words] == ["دۆزیوە", "تۆ"]


def test_d415_skia_card_safe_clamping_and_compact_slots() -> None:
    """D-415: Skia clamps top/chest against platform UI and renders lower_chest & upper_left."""
    from hawedit.v8.styles import resolve_client_style_preset
    from hawedit.v8.tiktok_subs import _SkiaHarfBuzzShaper

    shaper = _SkiaHarfBuzzShaper(VAZIRMATN_FONT)
    preset = resolve_client_style_preset(None)

    # 1. 'top' clamps >= platform_top_y_px + 6 on reels (211.2 + 6 = 217.2) & tiktok (236.4),
    # while 'generic' allows 72.0+ without top-header shift.
    lay_top_reels = shaper.layout_visual_interrupt(
        3000,
        5000,
        "1 گرام | ئاڵتوونی پاک",
        "top",
        width=1080,
        height=1920,
        y_center_px=1380,
        preset=preset,
        platform_profile="reels",
    )
    lay_top_tiktok = shaper.layout_visual_interrupt(
        3000,
        5000,
        "1 گرام | ئاڵتوونی پاک",
        "top",
        width=1080,
        height=1920,
        y_center_px=1380,
        preset=preset,
        platform_profile="tiktok",
    )
    lay_top_generic = shaper.layout_visual_interrupt(
        3000,
        5000,
        "1 گرام | ئاڵتوونی پاک",
        "top",
        width=1080,
        height=1920,
        y_center_px=1380,
        preset=preset,
        platform_profile="generic",
    )
    assert lay_top_reels.box_top >= 0.11 * 1920 + 6.0 - 1e-3
    assert lay_top_tiktok.box_top >= 0.12 * 1920 + 6.0 - 1e-3
    assert lay_top_generic.box_top < lay_top_reels.box_top

    # 2. Wide 'chest' & 'lower_chest' clamp box_right <= platform_right_x_px - 10 (897.2 on reels).
    wide_text = "خاڵی سەرەکی | سنووردارکردنی مۆدێلە گەورەکانی ژیریی دەستکرد لە جیهاندا"
    lay_chest = shaper.layout_visual_interrupt(
        3000,
        5000,
        wide_text,
        "chest",
        width=1080,
        height=1920,
        y_center_px=1380,
        preset=preset,
        platform_profile="reels",
    )
    lay_lower = shaper.layout_visual_interrupt(
        3000,
        5000,
        wide_text,
        "lower_chest",
        width=1080,
        height=1920,
        y_center_px=1380,
        preset=preset,
        platform_profile="reels",
    )
    assert lay_chest.box_right <= 0.84 * 1080 - 50.0 + 1e-3
    assert lay_lower.box_right <= 0.84 * 1080 - 50.0 + 1e-3
    assert (lay_lower.box_right - lay_lower.box_left) <= 0.76 * 1080 + 1e-3
    assert abs(lay_lower.center_y - 0.58 * 1920) <= 65.0

    # 3. 'upper_left' compact corner badge clears centered closeup face & top header shadow.
    lay_ul = shaper.layout_visual_interrupt(
        3000,
        5000,
        "1 گرام | ئاڵتوونی پاک",
        "upper_left",
        width=1080,
        height=1920,
        y_center_px=1380,
        preset=preset,
        platform_profile="reels",
    )
    assert lay_ul.box_left == pytest.approx(0.045 * 1080, abs=0.5)
    assert lay_ul.box_right <= 0.305 * 1080 + 0.5
    assert lay_ul.box_top >= 0.11 * 1920 + 34.0 - 0.5

    # Strict alpha > 0 pixel bounds at BOTH pop-in peak (6080 ms) and hold (7000 ms) on Reels:
    # min_y >= 211 px (reels_top_header), max_y < 1270 px (caption guard), max_x <= 907 px.
    for slot in ("top", "chest", "lower_chest", "upper_left"):
        for sample_ms in (6080, 7000):
            rgba = render_tiktok_frame_rgba(
                (),
                t_ms=sample_ms,
                font_path=VAZIRMATN_FONT,
                visual_interrupts=[(6000, 8500, wide_text, slot)],
                platform_profile="reels",
            )
            arr = np.frombuffer(rgba, dtype=np.uint8).reshape((1920, 1080, 4))
            ys, xs = np.where(arr[:, :, 3] > 0)
            assert ys.size > 2_000
            assert int(ys.min()) >= 211, (slot, sample_ms, int(ys.min()))
            assert int(ys.max()) < 1270, (slot, sample_ms, int(ys.max()))
            if slot in ("chest", "lower_chest", "upper_left"):
                assert int(xs.max()) <= 907, (slot, sample_ms, int(xs.max()))


def test_d415_r5_repaired_split_loanword_fusion_kalkuleyshni() -> None:
    """D-415 R5-3d: when Director repairs token 1 to full 'کالکولەیشنی'/'کاڵکوڵەیشنی', orphan
    split suffix 'شنی' fuses cleanly instead of rendering 'کالکولەیشنی شنی'."""
    from hawedit.v8.tiktok_subs import pace_viral_captions

    for repaired_tok in ("کالکولەیشنی", "کاڵکوڵەیشنی"):
        words = (
            Word("لە", 1_000, 1_180, 0.99),
            Word(repaired_tok, 1_200, 1_650, 0.95),
            Word("شنی", 1_660, 1_890, 0.92),
            Word("بۆ", 2_050, 2_250, 0.99),
            Word("مرۆڤ", 2_270, 2_650, 0.99),
        )
        chunks = pace_viral_captions(words, duration_ms=3_000)
        rendered_toks = [cw.text for ch in chunks for cw in ch.words]
        assert "شنی" not in rendered_toks
        assert repaired_tok in rendered_toks


def test_d415_r6_long_chunk_p95_cps_lift_and_phonological_suffix_dedup() -> None:
    """D-415 R6-3 & R6-4: >=16-char chunks lift past 650ms target_ms into post-speech silence
    (reserving <=80ms lead-in for a CPS-tight follower), and general phonological suffix dedup
    absorbs 'کاڵکولەیشنی + شنی' & 'بی‌وای‌دییەکە + دییەکە' without touching stopwords."""
    from hawedit.v8.compiler import measure_subtitle_cps
    from hawedit.v8.tiktok_subs import pace_viral_captions

    # 1. R6-3: >=16-char chunk spoken in 620 ms (33.9 CPS) followed by 520 ms silence lifts cleanly
    #    above 650 ms target_ms to <= 24 CPS, while leaving lead-in headroom for a fast follower!
    fast_words = (
        Word("مۆدێلەکانی", 1_000, 1_320, 0.99),
        Word("ئاییندەمان", 1_340, 1_620, 0.99),  # 21 chars in 620 ms; 520 ms gap before 2_140!
        Word("پێشکەوتوون", 2_140, 2_420, 0.99),
        Word("بەتەواوی،", 2_430, 2_720, 0.99),  # 20 chars in 580 ms, blocked at 2_820 -> CPS-tight!
        Word("بەڕاستی.", 2_820, 3_300, 0.99),
    )
    paced = pace_viral_captions(fast_words, duration_ms=3_600)
    assert len(paced) == 3
    assert paced[0].end_ms - paced[0].start_ms >= 850  # lifted well past 650ms target_ms!
    assert paced[0].end_ms <= 2_140 - 80  # reserved 80ms lead-in headroom for CPS-tight chunk[1]!
    assert paced[1].start_ms == 2_060  # chunk[1] borrowed full 80ms pre-speech lead-in!
    p95_cps, max_cps = measure_subtitle_cps(subtitle_chunks=paced)
    assert p95_cps is not None and p95_cps <= 28.0
    assert max_cps is not None and max_cps <= 31.0

    # 2. R6-4: Phonological suffix dedup ('ڵ -> ل' + ZWNJ strip) handles 'کاڵکولەیشنی + شنی'
    #    and 'بی‌وای‌دییەکە + دییەکە', while preserving stopwords & reduplications ('زۆر زۆر').
    dedup_words = (
        Word("لە", 0, 180, 0.99),
        Word("کاڵکولەیشنی", 200, 620, 0.95),  # mixed ڵ + ل!
        Word("شنی", 640, 820, 0.92),
        Word("بی\u200cوای\u200cدییەکە", 1_000, 1_450, 0.96),
        Word("دییەکە", 1_470, 1_680, 0.91),
        Word("زۆر", 1_900, 2_120, 0.99),
        Word("زۆر", 2_150, 2_380, 0.99),
        Word("خێرایە.", 2_410, 2_850, 0.99),
    )
    dedup_chunks = pace_viral_captions(dedup_words, duration_ms=3_200)
    toks = [cw.text for ch in dedup_chunks for cw in ch.words]
    assert "شنی" not in toks
    assert "دییەکە" not in toks
    assert "کاڵکولەیشنی" in toks
    assert "بی\u200cوای\u200cدییەکە" in toks
    assert toks.count("زۆر") == 2


def test_d416_sorani_currency_units_stay_atomic_in_chunks() -> None:
    """D-416 Proof-B: '1 یۆرۆ', '60 سەنتەکەش', and '25 دینار' never split across chunks."""
    from hawedit.v8.tiktok_subs import pace_viral_captions

    words = (
        Word("نرخەکەی", 0, 260, 0.99),
        Word("تەنها", 280, 520, 0.99),
        Word("1", 540, 700, 0.99),
        Word("یۆرۆ", 720, 980, 0.99),
        Word("و", 1_000, 1_120, 0.99),
        Word("60", 1_140, 1_320, 0.99),
        Word("سەنتەکەش", 1_340, 1_720, 0.99),
        Word("لەگەڵ", 1_750, 1_980, 0.99),
        Word("25", 2_000, 2_180, 0.99),
        Word("دینار", 2_200, 2_520, 0.99),
        Word("ماوەتەوە.", 2_550, 2_980, 0.99),
    )
    chunks = pace_viral_captions(words, duration_ms=3_200)
    chunk_texts = [" ".join(cw.text for cw in ch.words) for ch in chunks]
    assert any("1 یۆرۆ" in ct for ct in chunk_texts), chunk_texts
    assert any("60 سەنتەکەش" in ct for ct in chunk_texts), chunk_texts
    assert any("25 دینار" in ct for ct in chunk_texts), chunk_texts


def test_ocr_upper_left_and_chest_cards_never_overflow_box_bounds() -> None:
    """OCR Finding 6: long Kurdish text on compact upper_left/chest cards stays inside pill box."""
    from hawedit.v8.styles import resolve_client_style_preset
    from hawedit.v8.tiktok_subs import _SkiaHarfBuzzShaper

    shaper = _SkiaHarfBuzzShaper(VAZIRMATN_FONT)
    preset = resolve_client_style_preset(None)
    long_stat = "خاڵی سەرەکی | سنووردارکردنی مۆدێلە گەورەکانی ژیریی دەستکرد لە جیهاندا"
    long_plain = "سنووردارکردنی مۆدێلە گەورەکانی ژیریی دەستکرد لە جیهاندا"

    for txt in (long_stat, long_plain):
        lay_ul = shaper.layout_visual_interrupt(
            3_000,
            5_000,
            txt,
            "upper_left",
            width=1080,
            height=1920,
            y_center_px=1380,
            preset=preset,
            platform_profile="reels",
        )
        inner_w = lay_ul.box_right - lay_ul.box_left
        assert lay_ul.box_left >= 0.0
        for shaped, bx, _by in lay_ul.lines:
            assert shaped.advance_px <= inner_w + 1.0
            assert bx >= lay_ul.box_left - 1.0
            assert bx + shaped.advance_px <= lay_ul.box_right + 1.0
        if lay_ul.stat_hero is not None:
            h_s, hx, _hy = lay_ul.stat_hero
            assert hx >= lay_ul.box_left - 1.0
            assert hx + h_s.advance_px <= lay_ul.box_right + 1.0

        # Rendered RGBA pixels (outside drop-shadow halo) stay strictly >= 0 on left edge.
        rgba = render_tiktok_frame_rgba(
            (),
            t_ms=4_000,
            font_path=VAZIRMATN_FONT,
            visual_interrupts=[(3_000, 5_000, txt, "upper_left")],
            platform_profile="reels",
        )
        arr = np.frombuffer(rgba, dtype=np.uint8).reshape((1920, 1080, 4))
        bright_xs = np.where((arr[:, :, 3] > 200) & (arr[:, :, 0] > 200))[1]
        assert bright_xs.size > 0
        assert int(bright_xs.min()) >= int(lay_ul.box_left) - 2
        assert int(bright_xs.max()) <= int(lay_ul.box_right) + 2

    # Chest card shifted against right rail never shrinks narrower than min_left + max_w.
    lay_ch = shaper.layout_visual_interrupt(
        3_000,
        5_000,
        long_stat,
        "chest",
        width=1080,
        height=1920,
        y_center_px=1380,
        preset=preset,
        platform_profile="reels",
    )
    assert lay_ch.box_left >= 36.0 - 1e-3
    assert lay_ch.box_right <= 0.84 * 1080 - 50.0 + 1e-3


def test_inflected_sorani_acronyms_idiom_and_proclitic_stutter_dedup() -> None:
    """Inflected acronyms ('ئەی ئایەکە', 'بی وای دییەکە'), 'وای لێدێت', and 'لە لە' dedup."""
    words = (
        Word("ئەوەی", 0, 220, 0.95),
        Word("کە", 240, 380, 0.95),
        Word("ئەی", 400, 580, 0.95),
        Word("ئایەکە", 600, 920, 0.95),
        Word("بەکار", 950, 1_220, 0.95),
        Word("ئەهێنێ", 1_240, 1_650, 0.95),
    )
    chunks = pace_viral_captions(words, duration_ms=1_900)
    texts = [" ".join(w.text for w in c.words) for c in chunks]
    assert any("ئەی ئایەکە" in t for t in texts), texts

    byd_words = (
        Word("بی", 0, 180, 0.95),
        Word("وای", 200, 380, 0.95),
        Word("دی", 400, 560, 0.95),
        Word("دییەکە", 580, 900, 0.95),
        Word("تۆ", 1_400, 1_600, 0.95),
        Word("لە", 1_620, 1_760, 0.95),
        Word("لە", 1_780, 1_920, 0.95),
        Word("چاوایە", 1_940, 2_300, 0.95),
        Word("لە", 2_800, 2_950, 0.95),
        Word("لەندەن", 2_970, 3_350, 0.95),
        Word("تا", 3_800, 3_950, 0.95),
        Word("وای", 3_970, 4_150, 0.95),
        Word("لێدێت.", 4_170, 4_550, 0.95),
    )
    b_chunks = pace_viral_captions(byd_words, duration_ms=4_800)
    b_texts = [" ".join(w.text for w in c.words) for c in b_chunks]
    joined = " | ".join(b_texts)
    assert "بی وای دییەکە" in joined, b_texts
    assert "دی دییەکە" not in joined, b_texts
    assert "تۆ لە چاوایە" in joined, b_texts
    assert "لە لە " not in joined, b_texts
    assert "لە لەندەن" in joined, b_texts
    assert any("وای لێدێت." in t for t in b_texts), b_texts

    # Everyday 2-letter Sorani particle + verb/noun pairs must NEVER lose their first word.
    for w1, w2 in (
        ("نا", "نایەت"),
        ("نا", "نایەم"),
        ("با", "بایەخ"),
        ("چی", "چییە"),
        ("دە", "دەیەوێت"),
        ("ما", "مایەوە"),
    ):
        pair_chunks = pace_viral_captions(
            (Word(w1, 0, 220, 0.95), Word(w2, 240, 620, 0.95)),
            duration_ms=900,
        )
        flat = [w.text for c in pair_chunks for w in c.words]
        assert flat == [w1, w2], (w1, w2, flat)


def test_render_tiktok_overlay_video_handles_windows_oserror_and_wait_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows pipe OSError(EINVAL) + wait timeout kills FFmpeg and surfaces stderr."""
    import errno
    from types import SimpleNamespace

    from hawedit.v8 import tiktok_subs as ts

    killed: list[bool] = []

    class _BadStdin:
        def write(self, _data: Any) -> int:
            raise OSError(errno.EINVAL, "Invalid argument")

        def close(self) -> None:
            pass

    class _FakeProc:
        def __init__(self, stderr_f: Any) -> None:
            self.stdin = _BadStdin()
            self._wait_calls = 0
            stderr_f.write(b"ffmpeg-pipe-crash-detail\n")
            stderr_f.flush()

        def poll(self) -> int | None:
            return None if not killed else -9

        def wait(self, timeout: float | None = None) -> int:
            self._wait_calls += 1
            if self._wait_calls == 1:
                raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=timeout or 10.0)
            return 1

        def kill(self) -> None:
            killed.append(True)

    fake_skia = SimpleNamespace(
        ImageInfo=SimpleNamespace(Make=lambda *a: ("info", a)),
        ColorType=SimpleNamespace(kRGBA_8888_ColorType=0),
        AlphaType=SimpleNamespace(kUnpremul_AlphaType=0, kPremul_AlphaType=1),
        Surface=SimpleNamespace(
            MakeRaster=lambda _i: SimpleNamespace(
                getCanvas=lambda: SimpleNamespace(clear=lambda _c: None),
                readPixels=lambda *a: True,
            )
        ),
    )

    class _StubShaper:
        def __init__(self, _font: Path) -> None:
            self.skia = fake_skia

        def layout_chunk(self, *_a: Any, **_k: Any) -> Any:
            return None

    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"")
    monkeypatch.setattr(ts, "_SkiaHarfBuzzShaper", _StubShaper)
    monkeypatch.setattr(ts, "assert_font_covers_kurdish", lambda _p: None)
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda _cmd, **kw: _FakeProc(kw["stderr"]),
    )

    with pytest.raises(TikTokSubtitleError, match="ffmpeg-pipe-crash-detail"):
        render_tiktok_overlay_video(
            (),
            duration_ms=200,
            output_mov_or_mkv=tmp_path / "out.mov",
            fps=5.0,
            width=64,
            height=64,
            font_path=VAZIRMATN_FONT,
            ffmpeg=fake_ffmpeg,
        )
    assert killed == [True]


def test_split_screen_ass_and_chunk_y_escape_encroaching_faces() -> None:
    """_resolve_chunk_y_center & build_viral_tiktok_ass avoid encroaching dual-pane faces."""
    from hawedit.v8.tiktok_subs import _resolve_chunk_y_center

    ch = ViralCaptionChunk(
        words=(ViralCaptionWord(0, "بەرنامە", 400, 1_400),),
        start_ms=400,
        end_ms=1_400,
    )
    splits = ((0, 3_000),)
    encroaching_faces = ((0, 3_000, 200, 895), (0, 3_000, 1160, 1500))
    # Generic canvas (bottom chrome at 1690) allows 1590; Reels (bottom chrome at 1536) excludes
    # 1590 (1590+90=1680 > 1536) so captions never drop into Reels bottom chrome / bottom face.
    assert (
        _resolve_chunk_y_center(
            ch,
            y_center_px=1380,
            height=1920,
            duration_ms=4_000,
            has_end_card=False,
            split_screen_windows_ms=splits,
            face_boxes_ms=encroaching_faces,
            platform_profile="generic",
        )
        == 1590
    )
    ass = build_viral_tiktok_ass(
        (ch,),
        clip_duration_ms=4_000,
        split_screen_windows_ms=splits,
        face_boxes_ms=encroaching_faces,
        platform_profile="generic",
    )
    assert r"\an5\pos(517,1590)" in ass
    assert (
        _resolve_chunk_y_center(
            ch,
            y_center_px=1380,
            height=1920,
            duration_ms=4_000,
            has_end_card=False,
            split_screen_windows_ms=splits,
            face_boxes_ms=encroaching_faces,
            platform_profile="reels",
        )
        != 1590
    )


def test_r3_pace_viral_captions_and_chunks_to_srt_never_collapse_trailing_word() -> None:
    """R3 r04 regression: slack stealing never collapses ('هەر', 'بەجدی') to start_ms >= end_ms."""
    from hawedit.v8.tiktok_subs import chunks_to_srt_sentences, pace_viral_captions

    # Previous chunk has a long first word + ultra-short trailing word right before a fast dense
    # next chunk that steals up to 80 ms of slack from prv.end_ms (mirroring r04 chunk[41]).
    words = (
        Word("هەر", 36_080, 37_680, 0.99),
        Word("بەجدی", 37_690, 37_740, 0.98),
        Word("کۆمپیوتەرەکانی", 37_745, 37_920, 0.99),
        Word("داهاتوومان", 37_925, 38_100, 0.99),
    )
    chunks = pace_viral_captions(words, duration_ms=39_000, hard_breaks_ms=())
    assert chunks
    for ch in chunks:
        for cw in ch.words:
            assert cw.end_ms > cw.start_ms, ch
    sents = chunks_to_srt_sentences(chunks, words)
    assert len(sents) == len(chunks)
    assert all(w.end_ms > w.start_ms for s in sents for w in s.words)

    # Defense-in-depth: exact degenerate ('هەر', 36080..37663), ('بەجدی', 37663..37663) chunk.
    degen = (
        ViralCaptionChunk(
            words=(
                ViralCaptionWord(0, "هەر", 36_080, 37_663),
                ViralCaptionWord(1, "بەجدی", 37_663, 37_663),
            ),
            start_ms=36_080,
            end_ms=37_663,
        ),
    )
    degen_sents = chunks_to_srt_sentences(degen, words)
    assert len(degen_sents) == 1
    assert all(w.end_ms > w.start_ms for w in degen_sents[0].words)


def test_r4_consecutive_trailing_dangling_particles_carry_forward_together() -> None:
    """R4 r08 regression: double dangling particles ('کە لە', 'بۆ لە', 'و لە') carry forward."""
    from hawedit.v8.tiktok_subs import (
        _CAPTION_NON_TRAILING,
        _clean,
        chunks_to_srt_sentences,
        pace_viral_captions,
    )

    # Exact r08 cue[37..39] phrasing where 'کە لە' previously became a standalone dangling cue.
    r08_words = (
        Word("کۆمەڵێ", 30_551, 30_860, 0.99),
        Word("کەسی", 30_860, 31_180, 0.99),
        Word("ئاسایی", 31_180, 31_525, 0.99),
        Word("کە", 31_525, 31_950, 0.99),
        Word("لە", 31_950, 32_506, 0.99),
        Word("ژیانیانا", 32_506, 33_007, 0.99),
        Word("نەیانزانیوە", 33_027, 33_808, 0.99),
    )
    chunks = pace_viral_captions(r08_words, duration_ms=34_000, hard_breaks_ms=())
    assert chunks
    for ch in chunks[:-1]:
        assert 1 <= len(ch.words) <= 3
        assert _clean(ch.words[-1].text) not in _CAPTION_NON_TRAILING, ch.text
    assert any("کە لە ژیانیانا" in ch.text for ch in chunks), [c.text for c in chunks]
    sents = chunks_to_srt_sentences(chunks, r08_words)
    assert all(not s.text.endswith("کە لە") and not s.text.endswith("کە") for s in sents[:-1])

    # Also verify 'بۆ لە' and 'و لە' double-particle chains carry forward together (never split).
    for p1, p2 in (("بۆ", "لە"), ("و", "لە"), ("کە", "لە")):
        chain_words = (
            Word("ئەمڕۆ", 0, 380, 0.99),
            Word("خەڵکێک", 380, 760, 0.99),
            Word(p1, 760, 1_020, 0.99),
            Word(p2, 1_020, 1_280, 0.99),
            Word("کوردستان", 1_280, 1_760, 0.99),
            Word("کار", 1_760, 2_100, 0.99),
            Word("دەکەن", 2_100, 2_500, 0.99),
        )
        chain_chunks = pace_viral_captions(chain_words, duration_ms=2_600, hard_breaks_ms=())
        assert chain_chunks
        for ch in chain_chunks[:-1]:
            assert 1 <= len(ch.words) <= 3
            assert _clean(ch.words[-1].text) not in _CAPTION_NON_TRAILING, (p1, p2, ch.text)
        assert any(f"{p1} {p2} کوردستان" in ch.text for ch in chain_chunks), (
            p1,
            p2,
            [c.text for c in chain_chunks],
        )
