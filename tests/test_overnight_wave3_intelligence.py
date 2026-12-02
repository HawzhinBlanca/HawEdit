"""Regression tests for Overnight Wave 3: Content-aware Kurdish intelligence upgrades."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from hawedit.caption_layout import (
    CaptionPlacement,
    detect_protected_visual_regions,
    plan_caption_layout,
)
from hawedit.shot_plan import ProtectedContentRegion, ProtectedRegionKind
from hawedit.transcripts import Word
from hawedit.v8 import doctor as doctor_mod
from hawedit.v8 import visual_aware
from hawedit.v8.story_editor import (
    StoryEditorError,
    compute_block_visual_motion,
    format_episode_transcript_dom,
)


def _write_synthetic_video(
    path: Path, frames_bgr: list[np.ndarray[Any, Any]], fps: float = 10.0
) -> Path:
    h, w = frames_bgr[0].shape[:2]
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter.fourcc(*"mp4v"), fps, (w, h))
    assert writer.isOpened()
    try:
        for frame in frames_bgr:
            writer.write(frame)
    finally:
        writer.release()
    return path


def test_caption_layout_needs_review_includes_mid_upper_colliding_regions() -> None:
    words = (Word("سڵاو", 0, 500, 0.99), Word("کوردستان", 550, 1200, 0.99))
    regions = (
        ProtectedContentRegion(
            region_id="r_bottom",
            kind=ProtectedRegionKind.SOURCE_ON_SCREEN_TEXT,
            start_ms=0,
            end_ms=1500,
            box=(0.05, 0.72, 0.95, 0.90),
            description="bottom banner",
        ),
        ProtectedContentRegion(
            region_id="r_top",
            kind=ProtectedRegionKind.SPEAKER_FACE,
            start_ms=0,
            end_ms=1500,
            box=(0.10, 0.08, 0.90, 0.25),
            description="top face",
        ),
        ProtectedContentRegion(
            region_id="r_mid",
            kind=ProtectedRegionKind.GRAPHIC_OR_CHART,
            start_ms=0,
            end_ms=1500,
            box=(0.10, 0.26, 0.90, 0.48),
            description="mid graphic",
        ),
    )
    plan = plan_caption_layout(
        words,
        protected_regions=regions,
        clip_in_ms=0,
        clip_out_ms=1500,
    )
    assert plan.status == "needs_review"
    assert plan.cues[0].placement is CaptionPlacement.NEEDS_REVIEW
    assert "r_mid" in plan.cues[0].colliding_regions
    assert {"r_bottom", "r_top", "r_mid"}.issubset(set(plan.cues[0].colliding_regions))


def test_detect_protected_visual_regions_detects_non_blue_red_lower_third_banner(
    tmp_path: Path,
) -> None:
    # 640x360 studio frame with a solid crimson/red lower-third news chyron bar + white text strokes
    frames: list[np.ndarray[Any, Any]] = []
    for _ in range(12):
        frame = np.full((360, 640, 3), (45, 55, 65), dtype=np.uint8)
        frame[260:325, 40:600] = (30, 35, 195)
        for x in range(80, 560, 26):
            cv2.rectangle(frame, (x, 280), (x + 16, 304), (245, 245, 245), -1)
        frames.append(frame)
    vid = _write_synthetic_video(tmp_path / "red_chyron.mp4", frames, fps=10.0)
    regions = detect_protected_visual_regions(
        vid,
        clip_in_ms=0,
        clip_out_ms=1200,
        source_dimensions=(640, 360),
        sample_step_ms=300,
    )
    assert any(r.kind is ProtectedRegionKind.SOURCE_ON_SCREEN_TEXT for r in regions)


def test_compute_block_visual_motion_activates_gesture_high_dom_tag(tmp_path: Path) -> None:
    # Block 0: still frames (low motion); Block 1: dramatic alternating movement (high motion)
    frames: list[np.ndarray[Any, Any]] = []
    for i in range(40):
        frame = np.full((180, 320, 3), 40, dtype=np.uint8)
        if i >= 20 and (i % 2 == 0):
            cv2.rectangle(frame, (50, 40), (270, 160), (235, 235, 235), -1)
        frames.append(frame)
    vid = _write_synthetic_video(tmp_path / "gestures.mp4", frames, fps=10.0)

    words = [
        *[Word(f"وشە{k}", k * 180, (k + 1) * 180 - 20, 0.99) for k in range(9)],
        *[Word(f"دەست{k}", 2100 + k * 200, 2100 + (k + 1) * 200 - 20, 0.99) for k in range(9)],
    ]
    scores = compute_block_visual_motion(vid, words)
    assert len(scores) == 2
    assert scores[0] < 0.1
    assert scores[1] > 0.5

    dom_text, blocks = format_episode_transcript_dom(words, visual_motion_by_block=scores)
    assert len(blocks) == 2
    assert blocks[1].visual_motion_score == scores[1]
    assert "[GESTURE:HIGH]" in dom_text

    with pytest.raises(StoryEditorError, match="not found"):
        compute_block_visual_motion(tmp_path / "missing.mp4", words)


def test_visual_aware_worker_caps_videochat3_at_8_frames() -> None:
    assert "if len(frames) > 8:" in visual_aware._LOCAL_GPU_GROUNDING_WORKER
    assert "vc_frames" in visual_aware._LOCAL_GPU_GROUNDING_WORKER


def test_doctor_vram_headroom_warns_when_no_gpu_meets_9000mib_vlm_floor() -> None:
    # GPU 0 >= 4096 MiB, GPU 1 = 7200 MiB: neither GPU reaches MIN_LOCAL_VLM_FREE_VRAM_MIB (9000)
    gpus = [
        {"index": 0, "name": "RTX 3090 Ti", "memory_total_mib": 24564, "memory_free_mib": 4460},
        {"index": 1, "name": "RTX 3090 Ti", "memory_total_mib": 24564, "memory_free_mib": 7200},
    ]
    chk = doctor_mod._check_vram_headroom(gpus)
    assert chk.status == "warn"
    assert chk.details["local_vlm_ready"] is False
    assert chk.details["best_free_mib"] == 7200
    assert chk.details["recommend_no_local_vlm"] is True
    assert "--no-local-vlm" in chk.summary
