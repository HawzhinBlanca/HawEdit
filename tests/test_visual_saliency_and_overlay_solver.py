"""Behavioral & real CPU-ONNX tests for zero-VRAM visual saliency & unified 2D overlay solver."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from hawedit.atomic_fs import sha256_file
from hawedit.caption_layout import (
    CaptionPlacement,
    detect_protected_visual_regions,
)
from hawedit.shot_plan import ProtectedContentRegion, ProtectedRegionKind
from hawedit.transcripts import Word
from hawedit.v8.asd import FaceDetectionFrame, LockedShotCrop
from hawedit.v8.compiler import (
    DefaultV8SubtitleRenderer,
    V8CompileConfig,
    V8CompileError,
)
from hawedit.v8.hyperframes_subs import build_hyperframes_overlay_html
from hawedit.v8.schema import VisualInterrupt
from hawedit.v8.tiktok_subs import (
    ViralCaptionChunk,
    ViralCaptionWord,
    _resolve_chunk_y_center,
    build_viral_tiktok_ass,
)
from hawedit.v8.visual_aware import ShotVisualProfile
from hawedit.visual_saliency import (
    PpOcrDetOnnxDetector,
    RtmPoseOnnxDetector,
    VisualSaliencyError,
    analyze_visual_saliency,
    compute_landmark_reaction_energy,
    detect_temporal_graphics_and_overlays,
    project_regions_to_vertical_boxes,
    resolve_chunk_safe_y_centers,
    solve_caption_band_layout,
    solve_overlay_card_placements,
    verify_onnx_model_file,
)

# ---------------------------------------------------------------------------
# Minimal pure-stdlib ONNX opset-13 protobuf builder (runs on REAL onnxruntime)
# ---------------------------------------------------------------------------


def _pb_varint(val: int) -> bytes:
    out = bytearray()
    while val >= 0x80:
        out.append((val & 0x7F) | 0x80)
        val >>= 7
    out.append(val)
    return bytes(out)


def _pb_bytes(field: int, payload: bytes) -> bytes:
    return _pb_varint((field << 3) | 2) + _pb_varint(len(payload)) + payload


def _pb_int(field: int, val: int) -> bytes:
    return _pb_varint((field << 3) | 0) + _pb_varint(val)


def _onnx_tensor_vi(name: str, dims: list[int], elem_type: int = 1) -> bytes:
    shape = b"".join(_pb_bytes(1, _pb_int(1, d)) for d in dims)
    tensor_type = _pb_int(1, elem_type) + _pb_bytes(2, shape)
    return _pb_bytes(1, name.encode()) + _pb_bytes(2, _pb_bytes(1, tensor_type))


def _onnx_tensor_proto(name: str, arr: np.ndarray[Any, Any], elem_type: int = 1) -> bytes:
    raw = arr.astype(np.float32 if elem_type == 1 else np.int64).tobytes()
    parts = [_pb_int(1, int(d)) for d in arr.shape]
    parts.extend((_pb_int(2, elem_type), _pb_bytes(8, name.encode()), _pb_bytes(9, raw)))
    return b"".join(parts)


def _onnx_attr_ints(name: str, vals: list[int]) -> bytes:
    return _pb_bytes(1, name.encode()) + b"".join(_pb_int(8, v) for v in vals) + _pb_int(20, 7)


def _onnx_attr_int(name: str, val: int) -> bytes:
    return _pb_bytes(1, name.encode()) + _pb_int(3, val) + _pb_int(20, 2)


def _onnx_node(
    op: str,
    inputs: list[str],
    outputs: list[str],
    attrs: list[bytes] = (),  # type: ignore[assignment]
) -> bytes:
    parts = [_pb_bytes(1, i.encode()) for i in inputs]
    parts.extend(_pb_bytes(2, o.encode()) for o in outputs)
    parts.append(_pb_bytes(4, op.encode()))
    parts.extend(_pb_bytes(5, a) for a in attrs)
    return b"".join(parts)


def _onnx_model(
    nodes: list[bytes],
    inputs: list[bytes],
    outputs: list[bytes],
    initializers: list[bytes] = (),  # type: ignore[assignment]
) -> bytes:
    graph = b"".join(
        [_pb_bytes(1, n) for n in nodes]
        + [_pb_bytes(2, b"hawedit_test_graph")]
        + [_pb_bytes(5, init) for init in initializers]
        + [_pb_bytes(11, inp) for inp in inputs]
        + [_pb_bytes(12, out) for out in outputs]
    )
    return _pb_int(1, 7) + _pb_bytes(8, _pb_int(2, 13)) + _pb_bytes(7, graph)


def _write_real_dbnet_onnx(path: Path, *, h: int = 64, w: int = 64) -> str:
    """Write a real opset-13 DBNet-shaped ONNX graph responding to bright pixels."""
    model_bytes = _onnx_model(
        nodes=[
            _onnx_node(
                "ReduceMean",
                ["x"],
                ["m"],
                [_onnx_attr_ints("axes", [1]), _onnx_attr_int("keepdims", 1)],
            ),
            _onnx_node("Mul", ["m", "gain"], ["scaled"]),
            _onnx_node("Sigmoid", ["scaled"], ["prob"]),
        ],
        inputs=[_onnx_tensor_vi("x", [1, 3, h, w])],
        outputs=[_onnx_tensor_vi("prob", [1, 1, h, w])],
        initializers=[_onnx_tensor_proto("gain", np.array([3.5], dtype=np.float32))],
    )
    path.write_bytes(model_bytes)
    return sha256_file(path)


def _write_real_simcc_pose_onnx(path: Path, *, num_kpts: int = 17, h: int = 64, w: int = 48) -> str:
    """Write a real opset-13 SimCC 2-output ONNX graph tracking the brightest X/Y column/row."""
    bias_x = np.full((1, num_kpts, w), 5.0, dtype=np.float32)
    bias_y = np.full((1, num_kpts, h), 5.0, dtype=np.float32)
    # Give shoulders (indices 5, 6) stable distinct X peaks so shoulder-width normalization works.
    bias_x[0, 5, :] = -2.0
    bias_x[0, 5, w // 4] = 12.0
    bias_x[0, 6, :] = -2.0
    bias_x[0, 6, (3 * w) // 4] = 12.0
    model_bytes = _onnx_model(
        nodes=[
            _onnx_node(
                "ReduceMean",
                ["x"],
                ["mx"],
                [_onnx_attr_ints("axes", [1, 2]), _onnx_attr_int("keepdims", 0)],
            ),
            _onnx_node("Unsqueeze", ["mx", "ax1"], ["mx3"]),
            _onnx_node("Mul", ["mx3", "scale"], ["mxs"]),
            _onnx_node("Add", ["mxs", "bx"], ["simcc_x"]),
            _onnx_node(
                "ReduceMean",
                ["x"],
                ["my"],
                [_onnx_attr_ints("axes", [1, 3]), _onnx_attr_int("keepdims", 0)],
            ),
            _onnx_node("Unsqueeze", ["my", "ax1"], ["my3"]),
            _onnx_node("Mul", ["my3", "scale"], ["mys"]),
            _onnx_node("Add", ["mys", "by"], ["simcc_y"]),
        ],
        inputs=[_onnx_tensor_vi("x", [1, 3, h, w])],
        outputs=[
            _onnx_tensor_vi("simcc_x", [1, num_kpts, w]),
            _onnx_tensor_vi("simcc_y", [1, num_kpts, h]),
        ],
        initializers=[
            _onnx_tensor_proto("bx", bias_x),
            _onnx_tensor_proto("by", bias_y),
            _onnx_tensor_proto("scale", np.array([3.0], dtype=np.float32)),
            _onnx_tensor_proto("ax1", np.array([1], dtype=np.int64), elem_type=7),
        ],
    )
    path.write_bytes(model_bytes)
    return sha256_file(path)


def _write_real_heatmap_pose_onnx(
    path: Path, *, num_kpts: int = 17, h: int = 32, w: int = 24
) -> str:
    """Write a real opset-13 single-output heatmap pose ONNX ``(1, K, H, W)``."""
    bias = np.full((1, num_kpts, h, w), 1.0, dtype=np.float32)
    model_bytes = _onnx_model(
        nodes=[
            _onnx_node(
                "ReduceMean",
                ["x"],
                ["m"],
                [_onnx_attr_ints("axes", [1]), _onnx_attr_int("keepdims", 1)],
            ),
            _onnx_node("Add", ["m", "b"], ["hm"]),
        ],
        inputs=[_onnx_tensor_vi("x", [1, 3, h, w])],
        outputs=[_onnx_tensor_vi("hm", [1, num_kpts, h, w])],
        initializers=[_onnx_tensor_proto("b", bias)],
    )
    path.write_bytes(model_bytes)
    return sha256_file(path)


def _write_mp4(path: Path, frames: list[np.ndarray[Any, Any]], *, fps: float = 4.0) -> Path:
    assert frames, "frames must be non-empty"
    h, w = frames[0].shape[:2]
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter.fourcc(*"mp4v"), fps, (w, h))
    assert writer.isOpened(), f"failed to open VideoWriter for {path}"
    try:
        for fr in frames:
            writer.write(fr)
    finally:
        writer.release()
    return path


# ---------------------------------------------------------------------------
# 1. Strict fail-stop ONNX verification & V8CompileConfig preflight
# ---------------------------------------------------------------------------


def test_verify_onnx_model_file_strict_fail_stop_and_sha_check(tmp_path: Path) -> None:
    missing = tmp_path / "missing.onnx"
    with pytest.raises(VisualSaliencyError, match="not found"):
        verify_onnx_model_file(missing)

    empty = tmp_path / "empty.onnx"
    empty.write_bytes(b"")
    with pytest.raises(VisualSaliencyError, match="empty"):
        verify_onnx_model_file(empty)

    with pytest.raises(VisualSaliencyError, match="not found"):
        verify_onnx_model_file(tmp_path)

    valid = tmp_path / "det.onnx"
    good_sha = _write_real_dbnet_onnx(valid)
    resolved, actual = verify_onnx_model_file(valid, expected_sha256=good_sha)
    assert resolved == valid.resolve()
    assert actual == good_sha

    with pytest.raises(ValueError, match="64-char"):
        verify_onnx_model_file(valid, expected_sha256="not-a-sha")

    bad_sha = ("0" if good_sha[0] != "0" else "1") + good_sha[1:]
    with pytest.raises(VisualSaliencyError, match="SHA-256 mismatch"):
        verify_onnx_model_file(valid, expected_sha256=bad_sha)


def test_corrupt_onnx_and_v8_config_preflight_fail_loudly(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.onnx"
    corrupt.write_bytes(b"corrupted-not-protobuf-onnx")
    with pytest.raises(VisualSaliencyError, match="Failed to load CPU-ONNX"):
        PpOcrDetOnnxDetector(corrupt)
    with pytest.raises(VisualSaliencyError, match="Failed to load CPU-ONNX"):
        RtmPoseOnnxDetector(corrupt)

    with pytest.raises(V8CompileError, match="graphic_det_sha256 requires graphic_det_onnx"):
        V8CompileConfig(graphic_det_sha256="a" * 64)
    with pytest.raises(V8CompileError, match="pose_onnx_sha256 requires pose_onnx"):
        V8CompileConfig(pose_onnx_sha256="b" * 64)
    with pytest.raises(V8CompileError, match="Visual saliency ONNX preflight failed"):
        V8CompileConfig(graphic_det_onnx=tmp_path / "nope.onnx")

    det_path = tmp_path / "good_det.onnx"
    good_sha = _write_real_dbnet_onnx(det_path)
    cfg = V8CompileConfig(graphic_det_onnx=det_path, graphic_det_sha256=good_sha)
    assert cfg.graphic_det_onnx == det_path

    wrong_sha = ("f" if good_sha[0] != "f" else "0") + good_sha[1:]
    with pytest.raises(V8CompileError, match="SHA-256 mismatch"):
        V8CompileConfig(graphic_det_onnx=det_path, graphic_det_sha256=wrong_sha)


# ---------------------------------------------------------------------------
# 2. REAL CPU-ONNX DBNet & RTMPose/RTMW execution (0 MiB GPU VRAM)
# ---------------------------------------------------------------------------


def test_real_cpu_onnx_ppocr_det_detects_lower_third_box_and_wires_caption_layout(
    tmp_path: Path,
) -> None:
    model_path = tmp_path / "ppocrv5_det_real.onnx"
    sha = _write_real_dbnet_onnx(model_path)
    detector = PpOcrDetOnnxDetector(model_path, expected_sha256=sha)
    assert detector._session.get_providers() == ["CPUExecutionProvider"]

    # Dark frame -> zero boxes.
    dark = np.full((192, 108, 3), 15, dtype=np.uint8)
    assert detector.detect_frame(dark) == ()

    # Frame with bright burned-in lower-third text strip -> tight lower-third box.
    banner = dark.copy()
    cv2.rectangle(banner, (12, 140), (96, 168), (245, 245, 245), -1)
    hits = detector.detect_frame(banner)
    assert len(hits) == 1
    x0, y0, x1, y1 = hits[0].box
    assert 0.05 <= x0 <= 0.20 and 0.80 <= x1 <= 0.98
    assert 0.65 <= y0 <= 0.78 and 0.82 <= y1 <= 0.95

    # Video end-to-end: 0..2s dark, 2..4s bright lower-third banner, 4..6s dark.
    frames: list[np.ndarray[Any, Any]] = []
    for idx in range(24):  # 4 fps => 6.0s
        fr = np.full((360, 640, 3), 18, dtype=np.uint8)
        if 8 <= idx < 16:
            # Inside center 9:16 crop (x in 218..422)
            cv2.rectangle(fr, (240, 265), (400, 312), (245, 245, 245), -1)
        frames.append(fr)
    vid = _write_mp4(tmp_path / "onnx_banner.mp4", frames, fps=4.0)

    regions = detect_protected_visual_regions(
        vid,
        0,
        6_000,
        source_dimensions=(640, 360),
        sample_step_ms=500,
        graphic_det_onnx=model_path,
        expected_graphic_sha256=sha,
        enable_temporal_graphics=False,
    )
    onnx_regs = [r for r in regions if r.region_id.startswith("onnx_text_")]
    assert len(onnx_regs) >= 1
    assert onnx_regs[0].kind == ProtectedRegionKind.SOURCE_ON_SCREEN_TEXT
    assert onnx_regs[0].start_ms is not None and 1_500 <= onnx_regs[0].start_ms <= 2_500
    assert onnx_regs[0].box[1] >= 0.65


def test_real_cpu_onnx_rtmpose_simcc_heatmap_and_wholebody133_gestures(tmp_path: Path) -> None:
    # A. COCO-17 SimCC 2-output model tracking moving bright wrist blob.
    simcc_path = tmp_path / "rtmpose_simcc17.onnx"
    simcc_sha = _write_real_simcc_pose_onnx(simcc_path, num_kpts=17)
    pose_det = RtmPoseOnnxDetector(simcc_path, expected_sha256=simcc_sha)
    assert pose_det._session.get_providers() == ["CPUExecutionProvider"]

    # Static video: bright hand marker fixed -> zero active gestures.
    static_frames: list[np.ndarray[Any, Any]] = []
    for _ in range(12):
        fr = np.full((192, 108, 3), 12, dtype=np.uint8)
        cv2.circle(fr, (54, 100), 14, (250, 250, 250), -1)
        static_frames.append(fr)
    static_vid = _write_mp4(tmp_path / "static_pose.mp4", static_frames, fps=4.0)
    obs_static, regs_static = pose_det.detect_video_gestures(
        static_vid, 0, 3_000, sample_step_ms=500
    )
    assert len(obs_static) >= 4
    assert all(not o.active_gesture for o in obs_static)
    assert regs_static == ()

    # Active gesturing video: bright hand marker sweeps strongly across chest between samples.
    moving_frames: list[np.ndarray[Any, Any]] = []
    for idx in range(12):
        fr = np.full((192, 108, 3), 12, dtype=np.uint8)
        cx = 22 if (idx // 2) % 2 == 0 else 86
        cy = 104 if (idx // 2) % 2 == 0 else 76
        cv2.circle(fr, (cx, cy), 14, (250, 250, 250), -1)
        moving_frames.append(fr)
    moving_vid = _write_mp4(tmp_path / "moving_pose.mp4", moving_frames, fps=4.0)
    obs_mov, regs_mov = pose_det.detect_video_gestures(moving_vid, 0, 3_000, sample_step_ms=500)
    assert any(o.active_gesture and o.gesture_energy >= 0.18 for o in obs_mov)
    assert len(regs_mov) >= 1
    assert all(r.kind == ProtectedRegionKind.DEMONSTRATION for r in regs_mov)

    # B. COCO-WholeBody-133 SimCC 2-output model extracts finger-cluster hand boxes (91..132).
    wb_path = tmp_path / "rtmw_133.onnx"
    wb_sha = _write_real_simcc_pose_onnx(wb_path, num_kpts=133)
    wb_det = RtmPoseOnnxDetector(wb_path, expected_sha256=wb_sha)
    wb_obs = wb_det.detect_frame(moving_frames[0], at_ms=0)
    assert len(wb_obs.keypoints_norm) == 133
    assert len(wb_obs.hand_boxes_norm) >= 1

    # C. Single-output heatmap pose ONNX (1, 17, 32, 24).
    hm_path = tmp_path / "pose_hm17.onnx"
    hm_sha = _write_real_heatmap_pose_onnx(hm_path, num_kpts=17)
    hm_det = RtmPoseOnnxDetector(hm_path, expected_sha256=hm_sha)
    hm_obs = hm_det.detect_frame(moving_frames[0], at_ms=250)
    assert len(hm_obs.keypoints_norm) == 17
    assert len(hm_obs.hand_boxes_norm) >= 1


def test_onnx_non_finite_output_fails_loudly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model_path = tmp_path / "nan_det.onnx"
    _write_real_dbnet_onnx(model_path)
    det = PpOcrDetOnnxDetector(model_path)

    class _NanSession:
        def run(self, *_args: Any, **_kwargs: Any) -> list[np.ndarray[Any, Any]]:
            return [np.full((1, 1, 16, 16), np.nan, dtype=np.float32)]

    monkeypatch.setattr(det, "_session", _NanSession())
    frame = np.zeros((64, 64, 3), dtype=np.uint8)
    with pytest.raises(VisualSaliencyError, match="non-finite"):
        det.detect_frame(frame)


# ---------------------------------------------------------------------------
# 3. YuNet 5-point landmarks & reaction kinematics (0 VRAM)
# ---------------------------------------------------------------------------


def test_face_detection_frame_landmarks_validation_and_reaction_kinematics() -> None:
    with pytest.raises(ValueError, match="10-float tuple"):
        FaceDetectionFrame(
            at_ms=0, track_id=1, cx=100.0, cy=100.0, w=50.0, h=60.0, landmarks=(1.0,)
        )
    with pytest.raises(TypeError, match="finite number"):
        FaceDetectionFrame(
            at_ms=0,
            track_id=1,
            cx=100.0,
            cy=100.0,
            w=50.0,
            h=60.0,
            landmarks=(10.0, 20.0, 40.0, 20.0, 25.0, 35.0, 15.0, 48.0, 35.0, float("nan")),
        )

    # Without landmarks -> empty cleanly.
    no_lm = (
        FaceDetectionFrame(at_ms=0, track_id=1, cx=100.0, cy=100.0, w=50.0, h=60.0),
        FaceDetectionFrame(at_ms=500, track_id=1, cx=100.0, cy=100.0, w=50.0, h=60.0),
    )
    assert compute_landmark_reaction_energy(no_lm) == ()

    # Calm baseline (iod=40, mouth_w=18 => ratio 0.45, nose drop=16 => ratio 0.40) -> no reactions.
    calm_lm = (80.0, 90.0, 120.0, 90.0, 100.0, 106.0, 91.0, 122.0, 109.0, 122.0)
    calm_dets = tuple(
        FaceDetectionFrame(
            at_ms=t, track_id=1, cx=100.0, cy=105.0, w=70.0, h=85.0, landmarks=calm_lm
        )
        for t in range(0, 3_000, 500)
    )
    assert compute_landmark_reaction_energy(calm_dets) == ()

    # Wide smile reaction at 1500..2000 ms (mouth width expands 18 -> 32 px).
    smile_lm = (80.0, 90.0, 120.0, 90.0, 100.0, 106.0, 84.0, 122.0, 116.0, 122.0)
    # Sharp head nod at 3500 ms (nose drops 106 -> 117 px).
    nod_lm = (80.0, 90.0, 120.0, 90.0, 100.0, 117.0, 91.0, 128.0, 109.0, 128.0)
    mixed_dets = (
        FaceDetectionFrame(
            at_ms=0, track_id=1, cx=100.0, cy=105.0, w=70.0, h=85.0, landmarks=calm_lm
        ),
        FaceDetectionFrame(
            at_ms=500, track_id=1, cx=100.0, cy=105.0, w=70.0, h=85.0, landmarks=calm_lm
        ),
        FaceDetectionFrame(
            at_ms=1000, track_id=1, cx=100.0, cy=105.0, w=70.0, h=85.0, landmarks=calm_lm
        ),
        FaceDetectionFrame(
            at_ms=1500, track_id=1, cx=100.0, cy=105.0, w=70.0, h=85.0, landmarks=smile_lm
        ),
        FaceDetectionFrame(
            at_ms=2000, track_id=1, cx=100.0, cy=105.0, w=70.0, h=85.0, landmarks=smile_lm
        ),
        FaceDetectionFrame(
            at_ms=2500, track_id=1, cx=100.0, cy=105.0, w=70.0, h=85.0, landmarks=calm_lm
        ),
        FaceDetectionFrame(
            at_ms=3000, track_id=1, cx=100.0, cy=105.0, w=70.0, h=85.0, landmarks=calm_lm
        ),
        FaceDetectionFrame(
            at_ms=3500, track_id=1, cx=100.0, cy=105.0, w=70.0, h=85.0, landmarks=nod_lm
        ),
        FaceDetectionFrame(
            at_ms=4000, track_id=1, cx=100.0, cy=105.0, w=70.0, h=85.0, landmarks=calm_lm
        ),
    )
    spans = compute_landmark_reaction_energy(mixed_dets)
    kinds = [s.kind for s in spans]
    assert "smile_reaction" in kinds
    assert "head_nod" in kinds


# ---------------------------------------------------------------------------
# 4. Tier 0/1 temporal chart/slide detector (TP vs studio desk/moving speaker FP)
# ---------------------------------------------------------------------------


def test_temporal_graphics_detects_persistent_chart_and_rejects_desk_and_speaker(
    tmp_path: Path,
) -> None:
    # A. True Positive: moving speaker in upper half + static bar chart with grid in lower half.
    chart_frames: list[np.ndarray[Any, Any]] = []
    for idx in range(20):  # 4 fps => 5.0s
        fr = np.full((640, 360, 3), 26, dtype=np.uint8)
        # Moving speaker circle in upper half (y=80..220)
        sx = 120 + (idx % 6) * 20
        cv2.circle(fr, (sx, 150), 52, (165, 130, 115), -1)
        cv2.circle(fr, (sx - 18, 138), 7, (30, 30, 30), -1)
        cv2.circle(fr, (sx + 18, 138), 7, (30, 30, 30), -1)
        # Persistent white chart card in lower third (y=420..580, x=35..325)
        cv2.rectangle(fr, (35, 420), (325, 580), (240, 240, 240), -1)
        cv2.rectangle(fr, (35, 420), (325, 580), (20, 20, 20), 2)
        for bx, bh in ((60, 45), (105, 85), (150, 120), (195, 70), (240, 105), (280, 60)):
            cv2.rectangle(fr, (bx, 560 - bh), (bx + 24, 560), (20, 80, 190), -1)
            cv2.rectangle(fr, (bx, 560 - bh), (bx + 24, 560), (15, 15, 15), 2)
        for gy in (445, 475, 505, 535):
            cv2.line(fr, (45, gy), (315, gy), (80, 80, 80), 1)
        chart_frames.append(fr)

    chart_vid = _write_mp4(tmp_path / "persistent_chart.mp4", chart_frames, fps=4.0)
    chart_regs = detect_temporal_graphics_and_overlays(
        chart_vid, 0, 5_000, sample_step_ms=500, min_persist_frames=3
    )
    assert len(chart_regs) >= 1
    assert all(r.kind == ProtectedRegionKind.GRAPHIC_OR_CHART for r in chart_regs)
    # Must localize to the lower chart, NOT the moving speaker in the upper half.
    assert any(r.box[1] >= 0.55 and r.box[3] >= 0.80 for r in chart_regs)
    assert all(r.box[1] >= 0.45 for r in chart_regs)

    # B. Zero False Positives: moving speaker + plain wooden desk with a bright horizontal seam.
    desk_frames: list[np.ndarray[Any, Any]] = []
    for idx in range(20):
        fr = np.full((640, 360, 3), 28, dtype=np.uint8)
        sx = 120 + (idx % 6) * 20
        cv2.circle(fr, (sx, 160), 50, (160, 130, 110), -1)
        # Solid wooden desk across bottom + horizontal groove line (zero vertical graphic edges)
        cv2.rectangle(fr, (0, 440), (360, 640), (68, 92, 122), -1)
        cv2.line(fr, (0, 440), (360, 440), (190, 210, 230), 3)
        cv2.line(fr, (0, 515), (360, 515), (42, 58, 78), 2)
        desk_frames.append(fr)

    desk_vid = _write_mp4(tmp_path / "plain_desk.mp4", desk_frames, fps=4.0)
    assert (
        detect_temporal_graphics_and_overlays(
            desk_vid, 0, 5_000, sample_step_ms=500, min_persist_frames=3
        )
        == ()
    )

    # C. Face-overlap guard: if a detected static box overlaps a known speaker face (> 0.55 IoU),
    # it must NOT be reported as a chart/graphic.
    guarded = detect_temporal_graphics_and_overlays(
        chart_vid,
        0,
        5_000,
        sample_step_ms=500,
        min_persist_frames=3,
        face_boxes_norm=[(0, 5_000, chart_regs[0].box)],
    )
    assert guarded == ()


# ---------------------------------------------------------------------------
# 5. Unified 2D Overlay & Card Solver + V8 Skia / HyperFrames / ASS wiring
# ---------------------------------------------------------------------------


def test_solve_caption_band_layout_hysteresis_review_and_kurdish_immutability() -> None:
    words = (
        Word("بە", 0, 400, 0.99),
        Word("گوێرەی", 450, 900, 0.98),
        Word("ئەم", 1000, 1300, 0.99),
        Word("نەخشەیە", 1350, 1750, 0.97),
        # 600 ms gap after first banner (ends at 1800ms) -> cue [1900..2500] in hysteresis window
        Word("ڕێژەکە", 1900, 2200, 0.98),
        Word("زۆر", 2250, 2500, 0.98),
        # Second banner covers [2600..3600]
        Word("بەرز", 2650, 3100, 0.97),
        Word("بووەتەوە.", 3150, 3550, 0.99),
        # Well after hysteresis (> 1500 ms after 3600 ms => >= 5200 ms) -> returns to BOTTOM
        Word("ئەنجامەکە", 5300, 5800, 0.98),
        Word("ڕوونە.", 5850, 6300, 0.99),
    )
    expected_canonical = " ".join(w.w for w in words)

    banner_1 = ProtectedContentRegion(
        region_id="banner_1",
        kind=ProtectedRegionKind.GRAPHIC_OR_CHART,
        box=(0.05, 0.70, 0.95, 0.86),
        start_ms=0,
        end_ms=1_800,
    )
    banner_2 = ProtectedContentRegion(
        region_id="banner_2",
        kind=ProtectedRegionKind.SOURCE_ON_SCREEN_TEXT,
        box=(0.05, 0.70, 0.95, 0.86),
        start_ms=2_600,
        end_ms=3_600,
    )

    plan = solve_caption_band_layout(
        words,
        (banner_1, banner_2),
        hysteresis_ms=1_500,
        max_words_per_cue=2,
    )
    assert plan.status == "approved"
    assert plan.canonical_text == expected_canonical
    assert " ".join(c.text for c in plan.cues) == expected_canonical
    assert len(plan.cues) == 5
    # Cues 0 & 1 collide with banner_1 -> TOP
    assert plan.cues[0].placement == CaptionPlacement.TOP
    assert plan.cues[1].placement == CaptionPlacement.TOP
    # Cue 2 [1900..2500] is inside 1500 ms hysteresis hold -> STAYS at TOP (no ping-pong!)
    assert plan.cues[2].placement == CaptionPlacement.TOP
    # Cue 3 [2650..3550] collides with banner_2 -> TOP
    assert plan.cues[3].placement == CaptionPlacement.TOP
    # Cue 4 [5300..6300] is > 1500 ms after last collision -> smoothly returns to BOTTOM
    assert plan.cues[4].placement == CaptionPlacement.BOTTOM

    # Without hysteresis (hysteresis_ms=0), cue 2 drops back to BOTTOM immediately.
    no_hyst = solve_caption_band_layout(
        words, (banner_1, banner_2), hysteresis_ms=0, max_words_per_cue=2
    )
    assert no_hyst.cues[2].placement == CaptionPlacement.BOTTOM

    # Unresolvable 3-band collision -> NEEDS_REVIEW listing ALL colliding regions.
    all_blocked = (
        ProtectedContentRegion(
            "r_bot", ProtectedRegionKind.GRAPHIC_OR_CHART, (0.05, 0.68, 0.95, 0.88)
        ),
        ProtectedContentRegion("r_top", ProtectedRegionKind.SPEAKER_FACE, (0.10, 0.06, 0.90, 0.27)),
        ProtectedContentRegion(
            "r_mid", ProtectedRegionKind.DEMONSTRATION, (0.10, 0.27, 0.90, 0.48)
        ),
    )
    conflict_plan = solve_caption_band_layout(words[:2], all_blocked, max_words_per_cue=2)
    assert conflict_plan.status == "needs_review"
    assert conflict_plan.cues[0].placement == CaptionPlacement.NEEDS_REVIEW
    assert set(conflict_plan.cues[0].colliding_regions) == {"r_bot", "r_top", "r_mid"}
    assert conflict_plan.canonical_text == "بە گوێرەی"


def test_v8_skia_hyperframes_and_ass_avoid_protected_boxes_with_hysteresis() -> None:
    chunks = (
        ViralCaptionChunk(
            words=(ViralCaptionWord(0, "نەخشەی", 100, 900),), start_ms=100, end_ms=900
        ),
        ViralCaptionChunk(
            words=(ViralCaptionWord(1, "سەرەکی", 1_300, 1_900),), start_ms=1_300, end_ms=1_900
        ),
        ViralCaptionChunk(
            words=(ViralCaptionWord(2, "ئەنجام", 3_800, 4_600),), start_ms=3_800, end_ms=4_600
        ),
    )
    # Lower-third graphic occupies y=1280..1620 during [0..1000] ms.
    protected_boxes = ((0, 1_000, 1280, 1620),)

    ys = resolve_chunk_safe_y_centers(
        chunks,
        y_center_px=1380,
        height=1920,
        duration_ms=5_000,
        has_end_card=False,
        protected_boxes_ms=protected_boxes,
        hysteresis_ms=1_500,
    )
    assert ys[0] < 600  # Escaped lower-third graphic cleanly
    assert ys[1] == ys[0]  # Held across 400 ms gap (< 1500 ms hysteresis)
    assert ys[2] == 1380  # Returned cleanly after > 1500 ms clear

    # Skia single-chunk resolver escapes too.
    assert (
        _resolve_chunk_y_center(
            chunks[0],
            y_center_px=1380,
            height=1920,
            duration_ms=5_000,
            has_end_card=False,
            split_screen_windows_ms=(),
            protected_boxes_ms=protected_boxes,
        )
        < 600
    )

    # V8 libass ASS builder emits explicit \an5\pos(540, <safe_y>) for escaped chunks.
    ass = build_viral_tiktok_ass(
        chunks,
        clip_duration_ms=5_000,
        protected_boxes_ms=protected_boxes,
    )
    assert rf"\an5\pos(540,{ys[0]})" in ass

    # V8 HyperFrames HTML builder embeds safe_y_px on escaped chunks while leaving face_boxes pure.
    html = build_hyperframes_overlay_html(
        chunks,
        duration_ms=5_000,
        y_center_px=1380,
        protected_boxes_ms=protected_boxes,
    )
    m = re.search(r"const DATA = (\{.*?\});", html, flags=re.DOTALL)
    assert m is not None
    data = json.loads(m.group(1))
    assert data["face_boxes"] == []
    assert data["chunks"][0]["safe_y_px"] == ys[0]
    assert data["chunks"][1]["safe_y_px"] == ys[1]
    assert "safe_y_px" not in data["chunks"][2]

    # DefaultV8SubtitleRenderer stores filtered protected boxes cleanly.
    sub = DefaultV8SubtitleRenderer()
    sub.set_protected_boxes([(0, 1000, 1200, 1600), (500, 500, 100, 200), (0, 500, 800, 700)])
    assert sub._protected_boxes_ms == ((0, 1000, 1200, 1600),)


def test_solve_overlay_card_placements_relocates_and_suppresses_collisions() -> None:
    vi_top = VisualInterrupt(start_ms=3_000, end_ms=5_000, text_ckb="٩٠٪ گەشەکردن", position="top")
    vi_chest = VisualInterrupt(
        start_ms=7_000, end_ms=9_000, text_ckb="خاڵی دووەم", position="chest"
    )
    vi_split = VisualInterrupt(start_ms=11_000, end_ms=13_000, text_ckb="بەراورد", position="top")

    # 1. Closeup face blocks TOP, chest is clear -> relocates top -> chest.
    crops = (
        LockedShotCrop(
            start_ms=0,
            end_ms=15_000,
            focus_x_px=960,
            face_center_y_px=340,
            face_height_px=280,  # 280 / 1080 = 0.259 >= 0.22 closeup
            active_track_id=1,
        ),
    )
    closeup_clear_chest = (
        ShotVisualProfile(
            start_ms=0,
            end_ms=6_000,
            shot_scale="closeup",
            track_ids=(1,),
            dual_active_banter=False,
            hand_motion_energy=0.05,
            safe_overlay_zone="chest",
        ),
    )
    placed_1, dec_1 = solve_overlay_card_placements(
        (vi_top,), (), shot_profiles=closeup_clear_chest, locked_crops=crops, source_height=1080
    )
    assert len(placed_1) == 1 and placed_1[0].position == "chest"
    assert dec_1[0].action == "relocated"

    # 2. Closeup face blocks TOP AND active ONNX hand gesture blocks CHEST -> suppressed cleanly!
    hand_region = ProtectedContentRegion(
        region_id="onnx_hand_gesture_00",
        kind=ProtectedRegionKind.DEMONSTRATION,
        box=(0.20, 0.50, 0.80, 0.68),
        start_ms=2_500,
        end_ms=5_500,
    )
    placed_2, dec_2 = solve_overlay_card_placements(
        (vi_top,),
        (hand_region,),
        shot_profiles=closeup_clear_chest,
        locked_crops=crops,
        source_height=1080,
    )
    assert placed_2 == ()
    assert dec_2[0].action == "suppressed"
    assert dec_2[0].reason == "all_card_zones_occluded"
    assert "onnx_hand_gesture_00" in dec_2[0].colliding_regions

    # 3. Medium shot where CHEST has chart graphic, TOP is clear -> relocates chest -> top.
    med_crops = (
        LockedShotCrop(
            start_ms=0,
            end_ms=15_000,
            focus_x_px=960,
            face_center_y_px=340,
            face_height_px=150,  # medium shot
            active_track_id=1,
        ),
    )
    chart_chest = ProtectedContentRegion(
        region_id="temporal_graphic_00",
        kind=ProtectedRegionKind.GRAPHIC_OR_CHART,
        box=(0.15, 0.46, 0.85, 0.66),
        start_ms=6_500,
        end_ms=9_500,
    )
    placed_3, dec_3 = solve_overlay_card_placements(
        (vi_chest, vi_split),
        (chart_chest,),
        locked_crops=med_crops,
        source_height=1080,
        split_windows_ms=((10_500, 14_000),),
    )
    assert len(placed_3) == 1 and placed_3[0].position == "top"
    assert dec_3[0].action == "relocated"
    assert dec_3[1].action == "suppressed" and dec_3[1].reason == "split_screen_active"


# ---------------------------------------------------------------------------
# 6. Unified analyze_visual_saliency end-to-end integration
# ---------------------------------------------------------------------------


def test_analyze_visual_saliency_unifies_tier01_and_real_cpu_onnx_detectors(
    tmp_path: Path,
) -> None:
    det_path = tmp_path / "det.onnx"
    det_sha = _write_real_dbnet_onnx(det_path)
    pose_path = tmp_path / "pose.onnx"
    pose_sha = _write_real_simcc_pose_onnx(pose_path, num_kpts=17)

    # Synthetic 4s portrait clip with moving bright wrist marker + persistent chart + lower text.
    frames: list[np.ndarray[Any, Any]] = []
    for idx in range(16):  # 4 fps => 4.0s
        fr = np.full((640, 360, 3), 20, dtype=np.uint8)
        # Moving bright gesture marker in upper-mid band
        cx = 75 if (idx // 2) % 2 == 0 else 285
        cv2.circle(fr, (cx, 240), 34, (248, 248, 248), -1)
        # Persistent crisp bar chart in lower-third
        cv2.rectangle(fr, (36, 440), (324, 584), (242, 242, 242), -1)
        for bx, bh in ((60, 50), (110, 95), (160, 115), (210, 80), (260, 100)):
            cv2.rectangle(fr, (bx, 570 - bh), (bx + 26, 570), (25, 65, 185), -1)
            cv2.rectangle(fr, (bx, 570 - bh), (bx + 26, 570), (10, 10, 10), 2)
        frames.append(fr)
    vid = _write_mp4(tmp_path / "unified_saliency.mp4", frames, fps=4.0)

    calm_lm = (80.0, 90.0, 120.0, 90.0, 100.0, 106.0, 91.0, 122.0, 109.0, 122.0)
    smile_lm = (80.0, 90.0, 120.0, 90.0, 100.0, 106.0, 82.0, 122.0, 118.0, 122.0)
    dets = (
        FaceDetectionFrame(
            at_ms=0, track_id=1, cx=100.0, cy=105.0, w=70.0, h=85.0, landmarks=calm_lm
        ),
        FaceDetectionFrame(
            at_ms=500, track_id=1, cx=100.0, cy=105.0, w=70.0, h=85.0, landmarks=calm_lm
        ),
        FaceDetectionFrame(
            at_ms=1500, track_id=1, cx=100.0, cy=105.0, w=70.0, h=85.0, landmarks=smile_lm
        ),
        FaceDetectionFrame(
            at_ms=2500, track_id=1, cx=100.0, cy=105.0, w=70.0, h=85.0, landmarks=calm_lm
        ),
    )

    timeline = analyze_visual_saliency(
        vid,
        0,
        4_000,
        detections=dets,
        graphic_det_onnx=det_path,
        expected_graphic_sha256=det_sha,
        pose_onnx=pose_path,
        expected_pose_sha256=pose_sha,
        sample_step_ms=500,
    )
    assert set(timeline.backends_used) == {
        "yunet_landmark_kinematics",
        "temporal_graphic_persistence",
        "ppocr_det_cpu_onnx",
        "rtmpose_cpu_onnx",
    }
    region_kinds = {r.kind for r in timeline.protected_regions}
    assert ProtectedRegionKind.GRAPHIC_OR_CHART in region_kinds
    assert ProtectedRegionKind.SOURCE_ON_SCREEN_TEXT in region_kinds
    assert ProtectedRegionKind.DEMONSTRATION in region_kinds
    assert len(timeline.reaction_spans) >= 1
    assert len(timeline.emphasis_peaks_ms) >= 1

    vboxes = project_regions_to_vertical_boxes(
        timeline.protected_regions, canvas_height=1920, default_duration_ms=4_000
    )
    assert len(vboxes) >= 1
    assert all(0 <= top < bot <= 1920 and s < e for s, e, top, bot in vboxes)

    payload = timeline.to_dict()
    assert payload["pose_frame_count"] == len(timeline.pose_observations)
    assert len(payload["protected_regions"]) == len(timeline.protected_regions)


def test_multi_shot_card_overlap_and_landmark_projection_and_midclip_chart(
    tmp_path: Path,
) -> None:
    """Catch cross-cut card collisions, spliced landmark preservation, and mid-clip charts."""
    from hawedit.v8.asd import ActiveSpeakerScore
    from hawedit.v8.compiler import _project_detections_and_scores_to_intervals

    # 1. Card spans [2500..4500] across medium shot [0..3000] into closeup shot [3000..6000]:
    # must detect the closeup overlap on the second half and relocate top -> chest!
    vi = VisualInterrupt(start_ms=2_500, end_ms=4_500, text_ckb="خاڵی گرنگ", position="top")
    crops = (
        LockedShotCrop(0, 3_000, 960, 340, 140, active_track_id=1),
        LockedShotCrop(3_000, 6_000, 960, 340, 290, active_track_id=1),
    )
    placed, decs = solve_overlay_card_placements((vi,), (), locked_crops=crops, source_height=1080)
    assert len(placed) == 1 and placed[0].position == "chest"
    assert decs[0].action == "relocated"

    # 2. _project_detections_and_scores_to_intervals preserves YuNet 5-point landmarks.
    lm = (80.0, 90.0, 120.0, 90.0, 100.0, 106.0, 91.0, 122.0, 109.0, 122.0)
    det = FaceDetectionFrame(
        at_ms=2_400, track_id=1, cx=100.0, cy=105.0, w=70.0, h=85.0, landmarks=lm
    )
    sc = ActiveSpeakerScore(
        at_ms=2_400, track_id=1, score=0.8, is_speaking=True, backend="mouth_av_corr"
    )
    p_dets, _ = _project_detections_and_scores_to_intervals((det,), (sc,), ((2_000, 3_000),))
    assert len(p_dets) == 1
    assert p_dets[0].at_ms == 400
    assert p_dets[0].landmarks == lm

    # 3. Chart appears mid-clip for 3 sampled frames (1000..2500 ms) and disappears -> detected!
    frames: list[np.ndarray[Any, Any]] = []
    for idx in range(16):  # 4 fps => 4.0s
        fr = np.full((640, 360, 3), 24, dtype=np.uint8)
        if 4 <= idx < 10:  # 1.0s .. 2.5s (3 samples at 500ms step: 1000, 1500, 2000)
            cv2.rectangle(fr, (40, 440), (320, 580), (242, 242, 242), -1)
            for bx, bh in ((65, 50), (115, 90), (165, 115), (215, 80), (265, 95)):
                cv2.rectangle(fr, (bx, 565 - bh), (bx + 24, 565), (20, 60, 180), -1)
                cv2.rectangle(fr, (bx, 565 - bh), (bx + 24, 565), (10, 10, 10), 2)
        frames.append(fr)
    vid = _write_mp4(tmp_path / "midclip_chart.mp4", frames, fps=4.0)
    regs = detect_temporal_graphics_and_overlays(
        vid, 0, 4_000, sample_step_ms=500, min_persist_frames=3
    )
    assert len(regs) == 1
    assert regs[0].start_ms == 1_000 and regs[0].end_ms == 2_500
