"""Unit & real-FFmpeg pixel tests for Track A (P1 face occlusion, dual-pane layout & Skia pipe)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
from numpy.typing import NDArray

from hawedit.captions import ffprobe_for, find_ffmpeg
from hawedit.transcripts import Word
from hawedit.v8.face_occlusion import (
    SPLIT_SCREEN_SAFE_HOOK_Y_TOP_PX,
    audit_overlay_face_occlusion,
    classify_double_cut_causes,
    defer_split_windows_past_hook,
    resolve_split_screen_caption_y,
    synthesize_dual_pane_face_boxes,
)
from hawedit.v8.hyperframes_subs import _build_overlay_payload, build_hyperframes_overlay_html
from hawedit.v8.styles import get_client_style_preset
from hawedit.v8.tiktok_subs import (
    OverlayBandMetadata,
    TikTokSubtitleError,
    ViralCaptionChunk,
    ViralCaptionWord,
    _resolve_chunk_y_center,
    build_viral_tiktok_ass,
    chunk_viral_kurdish_words,
    compute_active_overlay_y_band,
    overlay_band_metadata_path,
    read_overlay_band_metadata,
    render_tiktok_overlay_video,
)
from hawedit.visual_saliency import resolve_chunk_safe_y_centers

REPO_ROOT = Path(__file__).resolve().parents[1]
VAZIRMATN_FONT = REPO_ROOT / "assets" / "fonts" / "Vazirmatn.ttf"
MONITOR_SCRIPT = (
    REPO_ROOT
    / ".agents"
    / "skills"
    / "hawedit-zarpodcast-stress-test"
    / "scripts"
    / "hawedit_stress_monitor.py"
)


def _load_stress_monitor_module(monkeypatch: pytest.MonkeyPatch) -> object:
    spec = importlib.util.spec_from_file_location("hawedit_stress_monitor_p1_test", MONITOR_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod


def test_split_screen_safe_hook_constant_and_defer_split_windows_past_hook() -> None:
    """defer_split_windows_past_hook clips overlapping windows and drops short stubs."""
    assert SPLIT_SCREEN_SAFE_HOOK_Y_TOP_PX == 110.0

    # 4-tuple form preserves exact top/bot crop payloads.
    raw_4 = (
        (0, 2_200, "top_drop_inside", "bot_drop_inside"),  # fully inside [0, 2600) -> drop
        (400, 4_000, "top_short_stub", "bot_short_stub"),  # 1400 ms < 1500 ms -> drop
        (0, 5_100, "top_keep", "bot_keep"),  # 2500 ms remainder -> clip to 2600..5100
        (2_600, 3_200, "top_after", "bot_after"),  # already >= 2600 -> keep verbatim
        (6_000, 9_500, "top_late", "bot_late"),
        (7_000, 7_000, "top_deg", "bot_deg"),  # degenerate -> drop
    )
    deferred_4 = defer_split_windows_past_hook(raw_4, hook_end_ms=2_600, min_remainder_ms=1_500)
    assert deferred_4 == (
        (2_600, 5_100, "top_keep", "bot_keep"),
        (2_600, 3_200, "top_after", "bot_after"),
        (6_000, 9_500, "top_late", "bot_late"),
    )

    # 2-tuple form behaves identically.
    raw_2 = ((0, 5_000), (100, 3_900), (4_500, 8_000))
    assert defer_split_windows_past_hook(raw_2) == ((2_600, 5_000), (4_500, 8_000))
    assert defer_split_windows_past_hook(()) == ()

    with pytest.raises(ValueError, match="hook_end_ms"):
        defer_split_windows_past_hook(raw_2, hook_end_ms=-1)
    with pytest.raises(ValueError, match="min_remainder_ms"):
        defer_split_windows_past_hook(raw_2, min_remainder_ms=-5)


def test_synthesize_dual_pane_face_boxes_scaling_and_validation() -> None:
    """synthesize_dual_pane_face_boxes emits both top (200..540) and bottom (1160..1500) cores."""
    boxes_1920 = synthesize_dual_pane_face_boxes(
        ((0, 3_000), (6_000, 9_000, "crop_a", "crop_b"), (4_000, 4_000)),
        canvas_w=1080,
        canvas_h=1920,
    )
    assert boxes_1920 == (
        (0, 3_000, 200, 540),
        (0, 3_000, 1160, 1500),
        (6_000, 9_000, 200, 540),
        (6_000, 9_000, 1160, 1500),
    )

    boxes_960 = synthesize_dual_pane_face_boxes(((1_000, 2_500),), canvas_w=540, canvas_h=960)
    assert boxes_960 == (
        (1_000, 2_500, 100, 270),
        (1_000, 2_500, 580, 750),
    )

    with pytest.raises(ValueError, match="canvas_w"):
        synthesize_dual_pane_face_boxes(((0, 1_000),), canvas_w=0, canvas_h=1920)
    with pytest.raises(ValueError, match="canvas_h"):
        synthesize_dual_pane_face_boxes(((0, 1_000),), canvas_w=1080, canvas_h=-1)


def test_audit_overlay_face_occlusion_catches_split_hook_and_passes_clean_layout() -> None:
    """audit_overlay_face_occlusion flags legacy y=1310 split hook & passes zero-occlusion bands."""
    # Legacy broken y=1310..1490 hook hits bottom-pane face core (1160..1500) -> IoA = 180/340.
    bad_hook = audit_overlay_face_occlusion(
        duration_ms=10_000,
        hook_bbox_ms=(0, 2_400, 1310, 1490),
        split_screen_windows_ms=((0, 4_000),),
    )
    assert bad_hook.passed is False
    assert bad_hook.max_face_overlap_ratio == pytest.approx(180.0 / 340.0, abs=1e-4)
    assert len(bad_hook.defects) == 1
    assert "overlay_face_overlap(hook)" in bad_hook.defects[0]

    # Top safe-band hook (y=110..240 -> 40/340 = 0.1176 <= 0.15) + seam caption (870..1050) passes.
    good_layout = audit_overlay_face_occlusion(
        duration_ms=10_000,
        hook_bbox_ms=(0, 2_400, 110, 240),
        caption_bboxes_ms=((0, 4_000, 870, 1050), (4_500, 8_000, 1290, 1470)),
        card_bboxes_ms=((4_500, 6_500, 100, 260),),
        face_boxes_ms=((0, 10_000, 280, 900),),  # solo close-up replaced during split [0, 4000]
        split_screen_windows_ms=((0, 4_000),),
    )
    assert good_layout.passed is True
    assert good_layout.defects == ()
    assert good_layout.max_face_overlap_ratio <= 0.15

    # Brief <200 ms overlap passes; contiguous split face slices summing to >=200 ms fail.
    brief = audit_overlay_face_occlusion(
        duration_ms=5_000,
        card_bboxes_ms=((1_000, 1_150, 300, 600),),
        face_boxes_ms=((0, 5_000, 250, 650),),
        min_overlap_ms=200,
    )
    assert brief.passed is True

    contiguous = audit_overlay_face_occlusion(
        duration_ms=5_000,
        card_bboxes_ms=((1_000, 1_250, 300, 600),),
        face_boxes_ms=((1_000, 1_120, 250, 650), (1_120, 1_250, 250, 650)),
        min_overlap_ms=200,
    )
    assert contiguous.passed is False
    assert "overlay_face_overlap(card#0)" in contiguous.defects[0]

    # 2D 6-tuple box placed strictly to the left of face core (x=0..180 vs face x=238..842) passes.
    side_card = audit_overlay_face_occlusion(
        duration_ms=5_000,
        card_bboxes_ms=((1_000, 2_500, 20, 300, 180, 520),),
        face_boxes_ms=((0, 5_000, 250, 650),),
    )
    assert side_card.passed is True
    assert side_card.max_face_overlap_ratio == 0.0


def test_classify_double_cut_causes_attributes_each_layer_precisely() -> None:
    """classify_double_cut_causes separates camera, split, broll, and immutable source splices."""
    # Source-splice-only flash must NOT blame camera_move (blocks doomed camera_moves=[] retries).
    splice_only = classify_double_cut_causes(
        ((4.95, 5.15),),
        camera_move_ms=(15_000,),
        broll_windows_ms=((18_000, 21_000),),
        split_windows_ms=((10_000, 14_000),),
        span_splice_ms=(5_000,),
        tolerance_ms=400,
    )
    assert splice_only.causes == ("source_splice",)
    assert splice_only.has_source_splice_cause is True
    assert splice_only.has_camera_cause is False
    assert splice_only.has_split_cause is False
    assert splice_only.has_broll_cause is False
    assert splice_only.offending_splice_ms == (5_000,)

    # Split boundary colliding with a source splice prioritizes editable split_boundary.
    split_and_splice = classify_double_cut_causes(
        ((5.0, 5.2),),
        camera_move_ms=((15_000, 18_000),),
        split_windows_ms=((5_200, 9_500, "top", "bot"),),
        span_splice_ms=(5_000,),
    )
    assert split_and_splice.matches[0].primary_cause == "split_boundary"
    assert split_and_splice.matches[0].matched_causes == ("split_boundary", "source_splice")
    assert split_and_splice.offending_split_indices == (0,)
    assert split_and_splice.has_camera_cause is False
    assert split_and_splice.has_split_cause is True

    # Camera move and B-roll boundaries attributed to exact indices.
    mixed = classify_double_cut_causes(
        ((10.0, 10.2), (20.1, 20.3), (30.0, 30.2)),
        camera_move_ms=((10_050, 13_000),),
        broll_windows_ms=((17_000, 20_000),),
    )
    assert [m.primary_cause for m in mixed.matches] == [
        "camera_move",
        "broll_boundary",
        "unknown",
    ]
    assert mixed.offending_camera_indices == (0,)
    assert mixed.offending_broll_indices == (0,)
    assert mixed.has_camera_cause is True
    assert mixed.has_broll_cause is True

    empty = classify_double_cut_causes(())
    assert empty.matches == () and empty.causes == ()


def test_dual_pane_split_screen_caption_and_hook_geometry_parity() -> None:
    """visual_saliency, Skia, ASS & HyperFrames avoid overlapping dual-pane faces cleanly."""
    chunk = ViralCaptionChunk(
        words=(ViralCaptionWord(0, "بەڵام", 1_000, 1_800),),
        start_ms=1_000,
        end_ms=1_800,
    )
    splits = ((0, 4_000),)

    # 1. Standard dual-pane faces (200..540, 1160..1500) clear y=960 -> stays 960.
    std_faces = synthesize_dual_pane_face_boxes(splits)
    assert resolve_chunk_safe_y_centers(
        (chunk,),
        y_center_px=1380,
        height=1920,
        duration_ms=6_000,
        has_end_card=False,
        split_screen_windows_ms=splits,
        avoid_boxes_ms=std_faces,
    ) == (960,)
    assert (
        _resolve_chunk_y_center(
            chunk,
            y_center_px=1380,
            height=1920,
            duration_ms=6_000,
            has_end_card=False,
            split_screen_windows_ms=splits,
            face_boxes_ms=std_faces,
        )
        == 960
    )

    # 2. Low top-pane face (200..895) encroaches on 960 -> generic shifts cleanly to 1590
    #    (1590+90 <= 1690), while Reels excludes 1590 (1590+90 > 1536) and stays clear of chrome.
    low_top_faces = ((0, 4_000, 200, 895), (0, 4_000, 1160, 1500))
    assert resolve_chunk_safe_y_centers(
        (chunk,),
        y_center_px=1380,
        height=1920,
        duration_ms=6_000,
        has_end_card=False,
        split_screen_windows_ms=splits,
        avoid_boxes_ms=low_top_faces,
        platform_profile="generic",
    ) == (1590,)
    assert (
        _resolve_chunk_y_center(
            chunk,
            y_center_px=1380,
            height=1920,
            duration_ms=6_000,
            has_end_card=False,
            split_screen_windows_ms=splits,
            face_boxes_ms=low_top_faces,
            platform_profile="generic",
        )
        == 1590
    )
    ass_shifted = build_viral_tiktok_ass(
        (chunk,),
        clip_duration_ms=6_000,
        split_screen_windows_ms=splits,
        face_boxes_ms=low_top_faces,
        platform_profile="generic",
    )
    assert r"\an5\pos(540,1590)" in ass_shifted
    assert resolve_chunk_safe_y_centers(
        (chunk,),
        y_center_px=1380,
        height=1920,
        duration_ms=6_000,
        has_end_card=False,
        split_screen_windows_ms=splits,
        avoid_boxes_ms=low_top_faces,
        platform_profile="reels",
    ) == (960,)

    # 3. High bottom-pane face (1010..1460) + normal top face: Reels picks 820 (0 chrome overlap),
    #    Generic picks 1590 (0 chrome overlap, preferred candidate order).
    assert (
        resolve_split_screen_caption_y(
            height=1920,
            obstacles=((200, 540), (1010, 1460)),
            platform_top_px=211,
            platform_bot_px=1536,
        )
        == 820
    )
    assert (
        resolve_split_screen_caption_y(
            height=1920,
            obstacles=((200, 540), (1010, 1460)),
            platform_top_px=115,
            platform_bot_px=1690,
        )
        == 1590
    )

    # 4. HyperFrames never snaps split_y_top_px low onto bottom-pane eyes (even for legacy 1310.0).
    hf_generic = _build_overlay_payload(
        (chunk,),
        duration_ms=6_000,
        hook_title_ckb="بۆچی ئەمە گرنگە؟",
        visual_interrupts=(),
        style=get_client_style_preset("viral_gold"),
        speaker_bio=None,
        end_card=None,
        fps=25.0,
        width=1080,
        height=1920,
        y_center_px=1380,
        hook_y_top_px=1310.0,
        split_screen_windows_ms=splits,
        face_boxes_ms=low_top_faces,
        protected_boxes_ms=(),
        cold_open_end_ms=None,
        platform_profile="generic",
    )
    assert hf_generic["hook"] is not None
    assert 110 <= hf_generic["hook"]["split_y_top_px"] <= 150

    hf_reels = _build_overlay_payload(
        (chunk,),
        duration_ms=6_000,
        hook_title_ckb="بۆچی ئەمە گرنگە؟",
        visual_interrupts=(),
        style=get_client_style_preset("viral_gold"),
        speaker_bio=None,
        end_card=None,
        fps=25.0,
        width=1080,
        height=1920,
        y_center_px=1380,
        hook_y_top_px=1310.0,
        split_screen_windows_ms=splits,
        face_boxes_ms=low_top_faces,
        protected_boxes_ms=(),
        cold_open_end_ms=None,
        platform_profile="reels",
    )
    assert hf_reels["hook"] is not None
    assert 180 <= hf_reels["hook"]["split_y_top_px"] <= 240

    html_doc = build_hyperframes_overlay_html(
        (chunk,),
        duration_ms=6_000,
        hook_title_ckb="بۆچی ئەمە گرنگە؟",
        hook_y_top_px=1310.0,
        split_screen_windows_ms=splits,
        face_boxes_ms=low_top_faces,
        protected_boxes_ms=((0, 4_000, 860, 1060),),
        platform_profile="reels",
    )
    assert 'lang="ckb" dir="rtl"' in html_doc
    assert "0.828" in html_doc and "0.427" in html_doc
    assert '"protected_boxes": [[0, 4000, 860, 1060]]' in html_doc


def test_compute_active_overlay_y_band_and_real_ffmpeg_pixel_exact_equivalence(
    tmp_path: Path,
) -> None:
    """Cropped active-band Skia pipe shrinks RGBA height >3x and matches full canvas bit-exact."""
    assert compute_active_overlay_y_band((), canvas_height=1920) == (0, 1920)
    assert compute_active_overlay_y_band(((1201, 1519),), canvas_height=1920) == (1200, 1520)
    assert compute_active_overlay_y_band(
        ((1201, 1519), (105, 291)), canvas_height=1920, pad_px=4
    ) == (100, 1524)
    with pytest.raises(ValueError, match="canvas_height"):
        compute_active_overlay_y_band(((0, 100),), canvas_height=0)
    with pytest.raises(ValueError, match="band"):
        OverlayBandMetadata(1080, 1920, 1800, 200, True)

    ffmpeg = find_ffmpeg()
    assert ffmpeg is not None, "pinned FFmpeg is required for Skia band pipe test"
    ffprobe = ffprobe_for(ffmpeg)

    words = (
        Word("کوردستان", 0, 380, 0.99),
        Word("داهاتووی", 400, 820, 0.99),
        Word("تەکنەلۆژیایە", 840, 1300, 0.99),
    )
    chunks = chunk_viral_kurdish_words(words, power_word_indices={2})

    full_mov = tmp_path / "full.mov"
    crop_mov = tmp_path / "cropped.mov"

    render_tiktok_overlay_video(
        chunks,
        duration_ms=1400,
        output_mov_or_mkv=full_mov,
        font_path=VAZIRMATN_FONT,
        fps=25.0,
        ffmpeg=ffmpeg,
        crop_to_active_band=False,
    )
    assert read_overlay_band_metadata(full_mov) is None

    render_tiktok_overlay_video(
        chunks,
        duration_ms=1400,
        output_mov_or_mkv=crop_mov,
        font_path=VAZIRMATN_FONT,
        fps=25.0,
        ffmpeg=ffmpeg,
        crop_to_active_band=True,
    )
    meta = read_overlay_band_metadata(crop_mov)
    assert meta is not None
    assert meta.cropped is True
    assert meta.canvas_width == 1080 and meta.canvas_height == 1920
    assert meta.overlay_y_offset_px > 0
    assert meta.band_height_px < 600  # >3x vertical reduction over full 1920p canvas

    probe_raw = subprocess.check_output(
        [
            str(ffprobe),
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height,pix_fmt",
            "-of",
            "json",
            str(crop_mov),
        ],
        text=True,
    )
    stream = json.loads(probe_raw)["streams"][0]
    assert stream["width"] == 1080
    assert stream["height"] == meta.band_height_px
    assert stream["pix_fmt"] == "argb"

    def _decode_frame(path: Path, h: int) -> NDArray[np.uint8]:
        raw = subprocess.check_output(
            [
                str(ffmpeg),
                "-v",
                "error",
                "-ss",
                "0.92",
                "-i",
                str(path),
                "-frames:v",
                "1",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgba",
                "pipe:1",
            ]
        )
        return np.frombuffer(raw, dtype=np.uint8).reshape((h, 1080, 4))

    full_frame = _decode_frame(full_mov, 1920)
    crop_frame = _decode_frame(crop_mov, meta.band_height_px)
    y0 = meta.overlay_y_offset_px
    y1 = y0 + meta.band_height_px
    assert np.array_equal(full_frame[y0:y1, :, :], crop_frame)
    assert int(full_frame[:y0, :, 3].max()) == 0
    assert int(full_frame[y1:, :, 3].max()) == 0

    # Re-rendering to the same path with crop_to_active_band=False clears stale sidecar.
    render_tiktok_overlay_video(
        chunks,
        duration_ms=400,
        output_mov_or_mkv=crop_mov,
        font_path=VAZIRMATN_FONT,
        fps=10.0,
        ffmpeg=ffmpeg,
        crop_to_active_band=False,
    )
    assert read_overlay_band_metadata(crop_mov) is None

    # Corrupt sidecar raises strict fail-stop TikTokSubtitleError.
    overlay_band_metadata_path(crop_mov).write_text("{bad json", encoding="utf-8")
    with pytest.raises(TikTokSubtitleError, match="Invalid overlay band metadata"):
        read_overlay_band_metadata(crop_mov)


def test_bit_8_stress_monitor_rejects_split_screen_bottom_face_hook_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bit 8 fails when split-screen hook_y_top_px hits bottom-pane face core (1160..1500 px)."""
    mon = _load_stress_monitor_module(monkeypatch)
    sal_missing = tmp_path / "absent.saliency.json"

    bad_1920 = mon._check_bit_8_saliency_and_platform(  # type: ignore[attr-defined]
        sal_missing,
        {
            "platform_profile": "reels",
            "protected_boxes_ms": [],
            "height": 1920,
            "show_hook_banner": True,
            "hook_title_ckb": "بۆچی ئەمە گرنگە؟",
            "hook_y_top_px": 1310.0,
            "split_screen_windows_ms": [[0, 4_000]],
        },
    )
    assert bad_1920.bit == 8
    assert bad_1920.passed is False
    assert bad_1920.details["split_hook_face_overlap"] is True
    assert "1160..1500px" in bad_1920.summary

    # Scaled canvas height (960p -> bottom face core 580..750 px).
    bad_960 = mon._check_bit_8_saliency_and_platform(  # type: ignore[attr-defined]
        sal_missing,
        {
            "platform_profile": "reels",
            "protected_boxes_ms": [],
            "height": 960,
            "hook_y_top_px": 655.0,
            "split_screen_windows_ms": [[500, 3_000]],
        },
    )
    assert bad_960.passed is False
    assert "580..750px" in bad_960.summary

    # Safe top-band hook (110.0 px) passes Bit 8 cleanly.
    good_top = mon._check_bit_8_saliency_and_platform(  # type: ignore[attr-defined]
        sal_missing,
        {
            "platform_profile": "reels",
            "protected_boxes_ms": [],
            "height": 1920,
            "show_hook_banner": True,
            "hook_title_ckb": "بۆچی ئەمە گرنگە؟",
            "hook_y_top_px": SPLIT_SCREEN_SAFE_HOOK_Y_TOP_PX,
            "split_screen_windows_ms": [[0, 4_000]],
        },
    )
    assert good_top.passed is True
    assert good_top.details["split_hook_face_overlap"] is False

    # Deferred split window (>= 2600 ms) passes Bit 8 cleanly even with lower solo hook.
    good_deferred = mon._check_bit_8_saliency_and_platform(  # type: ignore[attr-defined]
        sal_missing,
        {
            "platform_profile": "reels",
            "protected_boxes_ms": [],
            "height": 1920,
            "hook_y_top_px": 1310.0,
            "split_screen_windows_ms": [[2_600, 6_000]],
        },
    )
    assert good_deferred.passed is True

    # Disabled hook banner passes Bit 8 cleanly.
    good_hidden = mon._check_bit_8_saliency_and_platform(  # type: ignore[attr-defined]
        sal_missing,
        {
            "platform_profile": "reels",
            "protected_boxes_ms": [],
            "height": 1920,
            "show_hook_banner": False,
            "hook_y_top_px": 1310.0,
            "split_screen_windows_ms": [[0, 4_000]],
        },
    )
    assert good_hidden.passed is True
