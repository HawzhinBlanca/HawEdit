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
    # Sharp sustained head nod at 3500..4000 ms (2 frames -> real nod; 1-frame jitter ignored).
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
            at_ms=4000, track_id=1, cx=100.0, cy=105.0, w=70.0, h=85.0, landmarks=nod_lm
        ),
        FaceDetectionFrame(
            at_ms=4500, track_id=1, cx=100.0, cy=105.0, w=70.0, h=85.0, landmarks=calm_lm
        ),
    )
    spans = compute_landmark_reaction_energy(mixed_dets)
    kinds = [s.kind for s in spans]
    assert "smile_reaction" in kinds
    assert "head_nod" in kinds

    # Isolated 1-frame nose jitter must NOT inflate into a head_nod span.
    jitter_dets = tuple(
        FaceDetectionFrame(
            at_ms=t,
            track_id=1,
            cx=100.0,
            cy=105.0,
            w=70.0,
            h=85.0,
            landmarks=nod_lm if t == 2_000 else calm_lm,
        )
        for t in range(0, 5_000, 500)
    )
    assert compute_landmark_reaction_energy(jitter_dets) == ()

    # Reversed eye order around ±pi must wrap circularly (1 px y-jitter != expressive_shift).
    rev_a = (120.0, 90.5, 80.0, 90.0, 100.0, 106.0, 109.0, 122.0, 91.0, 122.0)
    rev_b = (120.0, 89.5, 80.0, 90.0, 100.0, 106.0, 109.0, 122.0, 91.0, 122.0)
    rev_dets = tuple(
        FaceDetectionFrame(
            at_ms=t,
            track_id=1,
            cx=100.0,
            cy=105.0,
            w=70.0,
            h=85.0,
            landmarks=rev_b if t in (1_000, 1_500) else rev_a,
        )
        for t in range(0, 3_500, 500)
    )
    assert compute_landmark_reaction_energy(rev_dets) == ()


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

    # V8 libass ASS builder emits explicit \an5\pos(<ass_center_x>, <safe_y>) for escaped chunks.
    ass = build_viral_tiktok_ass(
        chunks,
        clip_duration_ms=5_000,
        protected_boxes_ms=protected_boxes,
    )
    assert rf"\an5\pos(474,{ys[0]})" in ass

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
            at_ms=2000, track_id=1, cx=100.0, cy=105.0, w=70.0, h=85.0, landmarks=smile_lm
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


# ---------------------------------------------------------------------------
# 7. Adversarial closeout regressions (P0 #1-#4, P1 #5-#11, P2 #12-#15)
# ---------------------------------------------------------------------------


def test_adversarial_focuspoint_source_clock_and_side_margin_cropping(tmp_path: Path) -> None:
    """Close P0 #1 (FocusPoint), P0 #2 (clip_in_ms>0 clock + face guard), P0 #3 (16:9 crop)."""
    from hawedit.reframe import FocusPoint

    # 8s 16:9 video:
    # - far-left side margin (x=15..185) has a bright chart (outside center 9:16 crop [219..421])
    # - center 9:16 crop has a persistent chart ONLY during 3.5s..7.0s
    frames: list[np.ndarray[Any, Any]] = []
    for idx in range(32):  # 4 fps => 8.0s
        fr = np.full((360, 640, 3), 24, dtype=np.uint8)
        cv2.rectangle(fr, (15, 220), (185, 340), (242, 242, 242), -1)
        for bx, bh in ((30, 40), (65, 80), (100, 95), (135, 65)):
            cv2.rectangle(fr, (bx, 330 - bh), (bx + 20, 330), (20, 60, 185), -1)
            cv2.rectangle(fr, (bx, 330 - bh), (bx + 20, 330), (10, 10, 10), 2)
        if idx >= 14:  # >= 3.5s: chart inside center 9:16 crop (x=235..405, y=235..325)
            cv2.rectangle(fr, (235, 235), (405, 325), (242, 242, 242), -1)
            for bx, bh in ((250, 30), (280, 60), (310, 72), (340, 48), (370, 58)):
                cv2.rectangle(fr, (bx, 318 - bh), (bx + 16, 318), (20, 60, 185), -1)
                cv2.rectangle(fr, (bx, 318 - bh), (bx + 16, 318), (10, 10, 10), 2)
        frames.append(fr)
    vid = _write_mp4(tmp_path / "widescreen_margins.mp4", frames, fps=4.0)

    # P0 #1 + P0 #3: FocusPoint AND 2-tuple work cleanly; 0..3.0s center crop has ZERO regions.
    fp_variants: tuple[tuple[Any, ...], ...] = (
        (FocusPoint(at_ms=0, center_x=320),),
        ((0, 320),),
    )
    for fp_seq in fp_variants:
        early_regs = detect_protected_visual_regions(
            vid,
            0,
            3_000,
            source_dimensions=(640, 360),
            focus_points=fp_seq,
            sample_step_ms=500,
        )
        assert [r for r in early_regs if r.kind == ProtectedRegionKind.GRAPHIC_OR_CHART] == []

    # P0 #2: Clip [3500..7000] returns GRAPHIC_OR_CHART strictly in SOURCE clock (>= 3500 ms).
    late_regs = detect_protected_visual_regions(
        vid,
        3_500,
        7_000,
        source_dimensions=(640, 360),
        focus_points=(FocusPoint(at_ms=3_500, center_x=320),),
        sample_step_ms=500,
    )
    charts = [r for r in late_regs if r.kind == ProtectedRegionKind.GRAPHIC_OR_CHART]
    assert len(charts) >= 1
    assert all(r.start_ms is not None and r.start_ms >= 3_500 for r in charts)
    assert all(r.end_ms is not None and r.end_ms <= 7_000 for r in charts)

    # P0 #2 face-overlap guard on clip_in_ms >= clip_duration: overlapping face suppresses chart!
    guarded = detect_protected_visual_regions(
        vid,
        3_500,
        7_000,
        source_dimensions=(640, 360),
        focus_points=(FocusPoint(at_ms=3_500, center_x=320),),
        face_center_y=280,
        face_height=100,
        sample_step_ms=500,
    )
    assert [r for r in guarded if r.kind == ProtectedRegionKind.GRAPHIC_OR_CHART] == []


def test_adversarial_low_fps_flash_chaining_and_studio_backgrounds(tmp_path: Path) -> None:
    """Close P0 #4 (1 fps proxy + [A,A,B,B] flash chaining) & P1 #5 (studio backgrounds)."""
    # 1. 1 fps moving speaker sampled at 500 ms -> must NOT duplicate pairs into static regions!
    one_fps_frames: list[np.ndarray[Any, Any]] = []
    for idx in range(6):  # 1 fps => 6.0s
        fr = np.full((640, 360, 3), 24, dtype=np.uint8)
        x0 = 40 + (idx % 3) * 70
        cv2.rectangle(fr, (x0, 120), (x0 + 130, 360), (235, 235, 235), -1)
        for bx in range(x0 + 15, x0 + 115, 22):
            cv2.rectangle(fr, (bx, 180), (bx + 12, 330), (20, 60, 180), -1)
        one_fps_frames.append(fr)
    one_fps_vid = _write_mp4(tmp_path / "one_fps_moving.mp4", one_fps_frames, fps=1.0)
    assert (
        detect_temporal_graphics_and_overlays(
            one_fps_vid, 0, 6_000, sample_step_ms=500, min_persist_frames=3
        )
        == ()
    )

    # 2. Back-to-back distinct 2-frame flashes [clean, A, A, B, B, clean] -> 0 regions (min=3)!
    def _chart_frame(invert: bool) -> np.ndarray[Any, Any]:
        bg, fg = ((240, 240, 240), (20, 60, 185)) if not invert else ((22, 28, 44), (40, 210, 245))
        fr = np.full((640, 360, 3), 24, dtype=np.uint8)
        cv2.rectangle(fr, (35, 420), (325, 580), bg, -1)
        for bx, bh in ((60, 50), (110, 95), (160, 115), (210, 80), (260, 100)):
            cv2.rectangle(fr, (bx, 565 - bh), (bx + 24, 565), fg, -1)
            cv2.rectangle(fr, (bx, 565 - bh), (bx + 24, 565), (10, 10, 10), 2)
        return fr

    clean = np.full((640, 360, 3), 24, dtype=np.uint8)
    chart_a, chart_b = _chart_frame(False), _chart_frame(True)
    flash_vid = _write_mp4(
        tmp_path / "ab_flashes.mp4", [clean, chart_a, chart_a, chart_b, chart_b, clean], fps=2.0
    )
    assert (
        detect_temporal_graphics_and_overlays(
            flash_vid, 0, 3_000, sample_step_ms=500, min_persist_frames=3
        )
        == ()
    )

    # 3. Studio backgrounds (brick wall, bookshelf, desk with mic & mug) -> ZERO false positives!
    rng = np.random.default_rng(7)
    brick_base = np.full((640, 360, 3), 90, dtype=np.uint8)
    brick_base = np.clip(
        brick_base.astype(np.int16) + rng.integers(-18, 19, brick_base.shape), 0, 255
    ).astype(np.uint8)
    for row in range(0, 640, 24):
        cv2.line(brick_base, (0, row), (360, row), (55, 55, 60), 2)
        off = 22 if (row // 24) % 2 else 0
        for col in range(off, 360, 44):
            cv2.line(brick_base, (col, row), (col, row + 24), (55, 55, 60), 2)

    shelf_base = np.full((640, 360, 3), 60, dtype=np.uint8)
    for row in range(80, 320, 55):
        cv2.rectangle(shelf_base, (0, row), (150, row + 8), (45, 70, 95), -1)
        for col in range(0, 150, 18):
            c_bgr = (
                int(rng.integers(40, 140)),
                int(rng.integers(50, 150)),
                int(rng.integers(50, 160)),
            )
            cv2.rectangle(shelf_base, (col, row - 42), (col + 15, row), c_bgr, -1)

    mic_base = np.full((640, 360, 3), 30, dtype=np.uint8)
    cv2.rectangle(mic_base, (0, 440), (360, 640), (68, 92, 122), -1)
    cv2.rectangle(mic_base, (75, 420), (105, 520), (35, 35, 38), -1)
    cv2.circle(mic_base, (90, 420), 16, (50, 50, 55), -1)
    cv2.rectangle(mic_base, (235, 470), (285, 530), (210, 210, 215), -1)
    cv2.ellipse(mic_base, (285, 500), (14, 18), 0, -90, 90, (210, 210, 215), 4)

    for name, base in (("brick", brick_base), ("shelf", shelf_base), ("mic_mug", mic_base)):
        seq: list[np.ndarray[Any, Any]] = []
        for idx in range(16):
            fr = base.copy()
            cv2.circle(fr, (110 + (idx % 5) * 30, 260), 42, (165, 130, 115), -1)
            seq.append(fr)
        bg_vid = _write_mp4(tmp_path / f"studio_{name}.mp4", seq, fps=4.0)
        assert (
            detect_temporal_graphics_and_overlays(
                bg_vid, 0, 4_000, sample_step_ms=500, min_persist_frames=3
            )
            == ()
        ), f"studio background {name} must not false-trigger"


def test_adversarial_ass_clock_hyperframes_cards_faces_gaps_and_split_leak() -> None:
    """Close P1 #6, P1 #8, P1 #9, P1 #10, P2 #12, P2 #14."""
    # P1 #6: build_viral_tiktok_ass with clip_in_ms > 0 aligns source-clock chunks to 0-based boxes.
    src_chunks = (
        ViralCaptionChunk(
            words=(ViralCaptionWord(0, "کوردی", 10_100, 10_900),),
            start_ms=10_100,
            end_ms=10_900,
        ),
    )
    ass = build_viral_tiktok_ass(
        src_chunks,
        clip_in_ms=10_000,
        clip_duration_ms=5_000,
        protected_boxes_ms=((0, 1_000, 1280, 1620),),
    )
    assert r"\an5\pos(474," in ass

    # P1 #8: HyperFrames honors position="top" on relocated insight/checklist/vs cards.
    chunks = (
        ViralCaptionChunk(
            words=(ViralCaptionWord(0, "نەخشە", 100, 900),), start_ms=100, end_ms=900
        ),
    )
    html_card = build_hyperframes_overlay_html(
        chunks,
        duration_ms=10_000,
        visual_interrupts=((3_000, 5_000, "خاڵی سەرەکی | ڕاستی گرنگ", "top"),),
    )
    m_card = re.search(r"const DATA = (\{.*?\});", html_card, flags=re.DOTALL)
    assert m_card is not None
    card_data = json.loads(m_card.group(1))
    assert card_data["interrupts"][0]["card_kind"] == "insight"
    assert card_data["interrupts"][0]["position"] == "top"
    assert card_data["interrupts"][0]["y_top_px"] < 300

    # P1 #9 + P2 #12: Escaped captions respect face_boxes_ms + HookTitle and pick wide clear gap!
    html_face = build_hyperframes_overlay_html(
        chunks,
        duration_ms=5_000,
        y_center_px=1380,
        hook_title_ckb="سەردێڕی گرنگ بۆ بینەر",
        face_boxes_ms=((0, 5_000, 280, 680),),
        protected_boxes_ms=((0, 5_000, 1280, 1620),),
    )
    m_face = re.search(r"const DATA = (\{.*?\});", html_face, flags=re.DOTALL)
    assert m_face is not None
    face_y = json.loads(m_face.group(1))["chunks"][0]["safe_y_px"]
    assert (face_y - 115) >= 680 and (face_y + 115) <= 1280

    # P1 #10: Partial split-screen chunk with unrelated protected box must NOT leak safe_y_px=960.
    partial_chunks = (
        ViralCaptionChunk(
            words=(ViralCaptionWord(0, "دەستپێک", 600, 1_500),), start_ms=600, end_ms=1_500
        ),
    )
    html_split = build_hyperframes_overlay_html(
        partial_chunks,
        duration_ms=7_000,
        y_center_px=1380,
        split_screen_windows_ms=((1_000, 3_000),),
        protected_boxes_ms=((5_000, 6_000, 1300, 1600),),
    )
    m_split = re.search(r"const DATA = (\{.*?\});", html_split, flags=re.DOTALL)
    assert m_split is not None
    assert "safe_y_px" not in json.loads(m_split.group(1))["chunks"][0]

    # P2 #14: Medium-shot face intersecting CARD_TOP_ZONE_BOX relocates top -> chest;
    # hook_window_ms blocks top; end_card_start_ms suppresses overlapping card.
    vi_top = VisualInterrupt(start_ms=1_500, end_ms=2_800, text_ckb="خاڵی یەکەم", position="top")
    vi_end = VisualInterrupt(start_ms=8_000, end_ms=9_500, text_ckb="کۆتایی", position="top")
    high_med_crop = (
        LockedShotCrop(0, 10_000, 960, face_center_y_px=190, face_height_px=180, active_track_id=1),
    )
    placed_m, dec_m = solve_overlay_card_placements(
        (vi_top, vi_end),
        (),
        locked_crops=high_med_crop,
        source_height=1080,
        hook_window_ms=(0, 3_000),
        end_card_start_ms=7_400,
    )
    assert len(placed_m) == 1 and placed_m[0].position == "chest"
    assert dec_m[0].action == "relocated"
    assert dec_m[1].action == "suppressed" and dec_m[1].reason == "end_card_active"


def test_adversarial_onnx_zero_logits_non_numeric_and_strict_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Close P1 #11 (zero/negative SimCC & DBNet logits) & P2 #15 (strict fail-stop contracts)."""
    det_path = tmp_path / "det.onnx"
    _write_real_dbnet_onnx(det_path)
    pose_path = tmp_path / "pose.onnx"
    _write_real_simcc_pose_onnx(pose_path, num_kpts=17)

    with pytest.raises(TypeError, match="must be a str"):
        verify_onnx_model_file(det_path, expected_sha256=12345)  # type: ignore[arg-type]

    det = PpOcrDetOnnxDetector(det_path, box_thresh=0.45)
    pose = RtmPoseOnnxDetector(pose_path)
    dummy_vid = _write_mp4(tmp_path / "d.mp4", [np.zeros((64, 64, 3), dtype=np.uint8)], fps=2.0)
    with pytest.raises(ValueError, match="clip_in_ms"):
        det.detect_video_regions(dummy_vid, -100, 500)
    with pytest.raises(ValueError, match="clip_in_ms"):
        pose.detect_video_gestures(dummy_vid, -100, 500)
    with pytest.raises(ValueError, match="clip_in_ms"):
        detect_temporal_graphics_and_overlays(dummy_vid, -100, 500)

    # P1 #11: Occluded wrists (-0.4 / 0.0 logits) with visible shoulders (+6.0) -> 0 hand boxes!
    simcc_x = np.full((1, 17, 48), -3.0, dtype=np.float32)
    simcc_y = np.full((1, 17, 64), -3.0, dtype=np.float32)
    simcc_x[0, 5, 12] = 6.0
    simcc_y[0, 5, 20] = 6.0
    simcc_x[0, 6, 36] = 6.0
    simcc_y[0, 6, 20] = 6.0
    simcc_x[0, 9, 10] = -0.4
    simcc_y[0, 9, 40] = -0.4
    simcc_x[0, 10, 30] = 0.0
    simcc_y[0, 10, 40] = 0.0

    class _OccludedWristSess:
        def run(self, *_a: Any, **_k: Any) -> list[np.ndarray[Any, Any]]:
            return [simcc_x, simcc_y]

    monkeypatch.setattr(pose, "_session", _OccludedWristSess())
    obs = pose.detect_frame(np.zeros((64, 48, 3), dtype=np.uint8))
    assert obs.keypoints_norm[9][2] == 0.0
    assert obs.keypoints_norm[10][2] == 0.0
    assert obs.hand_boxes_norm == ()

    # P1 #11: Blank DBNet prob map (0.0 with one -0.05 float jitter) -> 0 false full-frame boxes!
    blank_map = np.zeros((1, 1, 32, 32), dtype=np.float32)
    blank_map[0, 0, 0, 0] = -0.05

    class _BlankNoiseSess:
        def run(self, *_a: Any, **_k: Any) -> list[np.ndarray[Any, Any]]:
            return [blank_map]

    monkeypatch.setattr(det, "_session", _BlankNoiseSess())
    assert det.detect_frame(np.zeros((64, 64, 3), dtype=np.uint8)) == ()

    # P2 #15: Non-numeric string tensor -> VisualSaliencyError (not unhandled ValueError).
    class _StrSess:
        def run(self, *_a: Any, **_k: Any) -> list[np.ndarray[Any, Any]]:
            return [np.array([["bad"]], dtype=object)]

    monkeypatch.setattr(det, "_session", _StrSess())
    with pytest.raises(VisualSaliencyError, match="non-numeric"):
        det.detect_frame(np.zeros((64, 64, 3), dtype=np.uint8))


def test_remux_v8_clip_subtitles_validates_protected_boxes_ms(tmp_path: Path) -> None:
    """Close P1 #7: remux_v8_clip_subtitles validates and forwards protected_boxes_ms."""
    from hawedit.v8.compiler import remux_v8_clip_subtitles
    from hawedit.v8.schema import DirectorScript, WordRepair

    clip_id = "remux_pbox_chk"
    mp4 = tmp_path / f"{clip_id}.v8.mp4"
    clean_base = tmp_path / f"{clip_id}.v8.clean.mp4"
    mp4.write_bytes(b"mp4")
    clean_base.write_bytes(b"clean")
    script = DirectorScript(
        clip_id=clip_id,
        hook_title_ckb="سەردێڕی تاقیکردنەوە",
        word_repairs=(),
        cuts=(),
        camera_moves=(),
        caption_beats=(),
        visual_interrupts=(),
    )
    (tmp_path / f"{clip_id}.director.json").write_text(
        json.dumps(script.to_dict(), ensure_ascii=False), encoding="utf-8"
    )
    bad_meta = {
        "schema_version": 1,
        "clip_id": clip_id,
        "duration_ms": 2_000,
        "sub_engine": "skia",
        "clean_base_mp4": clean_base.name,
        "protected_boxes_ms": [[1000, 500, 1200, 1600]],  # end <= start -> invalid
        "words": [{"idx": 0, "w": "سڵاو", "start_ms": 100, "end_ms": 800, "conf": 0.99}],
    }
    (tmp_path / f"{clip_id}.words.json").write_text(
        json.dumps(bad_meta, ensure_ascii=False), encoding="utf-8"
    )
    rep = (WordRepair(word_index=0, original="سڵاو", repaired="سڵاوە", reason="fix"),)
    with pytest.raises(V8CompileError, match="Invalid protected_boxes_ms entry"):
        remux_v8_clip_subtitles(mp4, repairs=rep)

    # Negative start_ms / top_px bounds must also be rejected strictly.
    bad_meta["protected_boxes_ms"] = [[-100, 500, -50, 100]]
    (tmp_path / f"{clip_id}.words.json").write_text(
        json.dumps(bad_meta, ensure_ascii=False), encoding="utf-8"
    )
    with pytest.raises(V8CompileError, match="Invalid protected_boxes_ms entry"):
        remux_v8_clip_subtitles(mp4, repairs=rep)


def test_round2_adversarial_mug_vertical_framing_preclip_hysteresis_and_neg_bounds(
    tmp_path: Path,
) -> None:
    """Close Round-2 verifier findings #1-#7 (mug FP, vertical framing, pre-clip ASS, bounds)."""
    # 1. Shifted white mug + handle (with and without ±6 noise) -> ZERO false GRAPHIC_OR_CHART!
    rng = np.random.default_rng(11)
    mug_base = np.full((640, 360, 3), 30, dtype=np.uint8)
    cv2.rectangle(mug_base, (0, 440), (360, 640), (68, 92, 122), -1)
    cv2.rectangle(mug_base, (245, 455), (300, 520), (210, 210, 215), -1)
    cv2.ellipse(mug_base, (300, 488), (14, 18), 0, -90, 90, (210, 210, 215), 4)
    mug_noisy = np.clip(
        mug_base.astype(np.int16) + rng.integers(-6, 7, mug_base.shape), 0, 255
    ).astype(np.uint8)
    for label, base in (("mug_shifted", mug_base), ("mug_noisy", mug_noisy)):
        seq: list[np.ndarray[Any, Any]] = []
        for idx in range(16):
            fr = base.copy()
            cv2.circle(fr, (110 + (idx % 5) * 30, 220), 42, (165, 130, 115), -1)
            seq.append(fr)
        vid = _write_mp4(tmp_path / f"{label}.mp4", seq, fps=4.0)
        assert (
            detect_temporal_graphics_and_overlays(
                vid, 0, 4_000, sample_step_ms=500, min_persist_frames=3
            )
            == ()
        ), f"{label} must not false-trigger"

    # 1b. Padded single-line burned-in text slide (540x160 card on 1920x1080) MUST be detected!
    slide_frames: list[np.ndarray[Any, Any]] = []
    for idx in range(12):
        fr = np.full((1080, 1920, 3), 24, dtype=np.uint8)
        cv2.circle(fr, (880 + (idx % 4) * 50, 340), 75, (165, 130, 115), -1)
        cv2.rectangle(fr, (690, 740), (1230, 900), (242, 242, 242), -1)
        cv2.putText(fr, "GDP +42% 2026", (730, 840), cv2.FONT_HERSHEY_SIMPLEX, 1.7, (15, 15, 15), 4)
        slide_frames.append(fr)
    slide_vid = _write_mp4(tmp_path / "padded_text_slide.mp4", slide_frames, fps=4.0)
    slide_regs = detect_temporal_graphics_and_overlays(
        slide_vid,
        0,
        3_000,
        sample_step_ms=500,
        min_persist_frames=3,
        source_dimensions=(1920, 1080),
    )
    assert len(slide_regs) >= 1 and slide_regs[0].box[1] >= 0.60

    # 2. solve_overlay_card_placements uses exact 9:16 vertical_framing projection when
    # source_width is supplied:
    # - face_center_y=600, face_height=110 on 1920x1080 renders at y=0.305..0.455 (clear of chest!)
    # - face_center_y=850, face_height=110 on 1920x1080 renders at y=0.611..0.761 (hits chest!)
    vi_chest = VisualInterrupt(
        start_ms=3_000, end_ms=5_000, text_ckb="خاڵی سەرەکی", position="chest"
    )
    crop_clear = (
        LockedShotCrop(0, 6_000, 960, face_center_y_px=600, face_height_px=110, active_track_id=1),
    )
    placed_c, dec_c = solve_overlay_card_placements(
        (vi_chest,), (), locked_crops=crop_clear, source_height=1080, source_width=1920
    )
    assert len(placed_c) == 1 and placed_c[0].position == "chest" and dec_c[0].action == "kept"

    crop_hit = (
        LockedShotCrop(0, 6_000, 960, face_center_y_px=850, face_height_px=110, active_track_id=1),
    )
    placed_h, dec_h = solve_overlay_card_placements(
        (vi_chest,), (), locked_crops=crop_hit, source_height=1080, source_width=1920
    )
    assert len(placed_h) == 1 and placed_h[0].position == "top" and dec_h[0].action == "relocated"

    # 3. Exact 9:16 crop_windows aligns zoomed vertical Y with face_boxes_norm (non-vacuous:
    # verify positive control WITH no face guard detects >= 1 region, then face guard suppresses!).
    zoomed_frames: list[np.ndarray[Any, Any]] = []
    for _ in range(12):
        fr = np.full((1080, 1920, 3), 24, dtype=np.uint8)
        # 2-tone crisp chart-like patch sitting right at raw source y=520..680 inside 9:16 crop
        cv2.rectangle(fr, (780, 520), (1140, 680), (242, 242, 242), -1)
        for bx, bh in ((800, 45), (855, 95), (910, 125), (965, 70), (1020, 110), (1075, 60)):
            cv2.rectangle(fr, (bx, 668 - bh), (bx + 32, 668), (15, 15, 15), -1)
        for gy in (555, 595, 635):
            cv2.line(fr, (790, gy), (1130, gy), (15, 15, 15), 2)
        zoomed_frames.append(fr)
    z_vid = _write_mp4(tmp_path / "zoomed_face.mp4", zoomed_frames, fps=4.0)
    # Using exact 9:16 vertical_framing crop window matching (1920x1080, face_y=600, face_h=110)
    # -> crop_w=412, crop_h=732, top_v=322 -> face projects to [0.237, 0.477] inside crop window!
    z_unguarded = detect_temporal_graphics_and_overlays(
        z_vid,
        0,
        3_000,
        sample_step_ms=500,
        min_persist_frames=3,
        source_dimensions=(1920, 1080),
        crop_windows=((0, 3_000, 754, 322, 412, 732),),
    )
    assert len(z_unguarded) >= 1
    z_regs = detect_temporal_graphics_and_overlays(
        z_vid,
        0,
        3_000,
        sample_step_ms=500,
        min_persist_frames=3,
        source_dimensions=(1920, 1080),
        crop_windows=((0, 3_000, 754, 322, 412, 732),),
        face_boxes_norm=((0, 3_000, (0.20, 0.237, 0.80, 0.477)),),
    )
    assert z_regs == ()

    # 4. build_viral_tiktok_ass skips pre-clip chunks before hysteresis so no phantom [0,1] forms.
    ass = build_viral_tiktok_ass(
        (
            ViralCaptionChunk(
                words=(ViralCaptionWord(0, "پێش", 1_000, 2_000),), start_ms=1_000, end_ms=2_000
            ),
            ViralCaptionChunk(
                words=(ViralCaptionWord(1, "دوا", 5_500, 6_500),), start_ms=5_500, end_ms=6_500
            ),
        ),
        clip_in_ms=5_000,
        clip_duration_ms=4_000,
        protected_boxes_ms=((0, 100, 1250, 1650),),
    )
    assert r"\pos(" not in ass

    # 5. detect_protected_visual_regions rejects negative clip_in_ms even with temporal off.
    with pytest.raises(ValueError, match="clip_in_ms"):
        detect_protected_visual_regions(
            z_vid,
            -100,
            1_000,
            source_dimensions=(640, 360),
            enable_temporal_graphics=False,
        )


def test_yaw_profile_landmark_immunity_and_v8_cli_episode_flags(tmp_path: Path) -> None:
    """Real-media yaw immunity + V8 CLI/episode --confidential and CPU-ONNX flag wiring."""
    from hawedit.atomic_fs import rmtree_readonly_safe
    from hawedit.v8.__main__ import build_episode_parser, build_parser
    from hawedit.v8.__main__ import main as v8_main
    from hawedit.v8.episode import V8EpisodeConfig, V8EpisodeError, _build_compile_config

    # 1. Profile head turns (iod collapses 36 -> 5 px while face h stays ~85 px) must NOT trigger
    # false head_nod or expressive_shift spans (caught on real 4K Zar Podcast AI footage!).
    frontal_lm = (82.0, 90.0, 118.0, 90.0, 100.0, 106.0, 91.0, 122.0, 109.0, 122.0)
    profile_lm = (98.0, 90.0, 103.0, 90.0, 114.0, 106.0, 100.0, 122.0, 106.0, 122.0)
    yaw_dets = tuple(
        FaceDetectionFrame(
            at_ms=t,
            track_id=1,
            cx=100.0,
            cy=105.0,
            w=70.0,
            h=85.0,
            landmarks=profile_lm if 1_000 <= t <= 3_000 else frontal_lm,
        )
        for t in range(0, 5_000, 500)
    )
    assert compute_landmark_reaction_energy(yaw_dets) == ()

    # 2. Both single-clip and episode parsers expose --confidential and CPU-ONNX flags.
    det_path = tmp_path / "cli_det.onnx"
    det_sha = _write_real_dbnet_onnx(det_path)
    pose_path = tmp_path / "cli_pose.onnx"
    pose_sha = _write_real_simcc_pose_onnx(pose_path)

    s_args = build_parser().parse_args(
        [
            "src.mp4",
            "--transcript",
            "t.json",
            "--sentences",
            "0",
            "--out-dir",
            str(tmp_path),
            "--confidential",
            "--graphic-det-onnx",
            str(det_path),
            "--graphic-det-sha256",
            det_sha,
            "--pose-onnx",
            str(pose_path),
            "--pose-onnx-sha256",
            pose_sha,
        ]
    )
    assert s_args.confidential is True
    assert s_args.graphic_det_onnx == det_path and s_args.graphic_det_sha256 == det_sha
    assert s_args.pose_onnx == pose_path and s_args.pose_onnx_sha256 == pose_sha

    ep_args = build_episode_parser().parse_args(
        [
            "src.mp4",
            "--out-dir",
            str(tmp_path),
            "--confidential",
            "--graphic-det-onnx",
            str(det_path),
            "--graphic-det-sha256",
            det_sha,
            "--pose-onnx",
            str(pose_path),
            "--pose-onnx-sha256",
            pose_sha,
        ]
    )
    assert ep_args.confidential is True and ep_args.pose_onnx == pose_path

    # 3. V8EpisodeConfig forwards flags into V8CompileConfig and enforces confidential fail-stop.
    ep_cfg = V8EpisodeConfig(
        director="offline",
        confidential=True,
        graphic_det_onnx=det_path,
        graphic_det_sha256=det_sha,
        pose_onnx=pose_path,
        pose_onnx_sha256=pose_sha,
    )
    comp_cfg = _build_compile_config(ep_cfg)
    assert comp_cfg.confidential is True
    assert comp_cfg.graphic_det_onnx == det_path and comp_cfg.pose_onnx == pose_path

    with pytest.raises(V8EpisodeError, match="refuses non-ZDR Gemini"):
        V8EpisodeConfig(director="gemini", confidential=True)
    with pytest.raises(V8EpisodeError, match="refuses external web stock"):
        V8EpisodeConfig(director="offline", allow_web_stock=True, confidential=True)
    with pytest.raises(V8EpisodeError, match="loopback"):
        V8EpisodeConfig(
            director="offline",
            asr_urls=("http://10.0.0.5:8080/transcribe",),
            confidential=True,
        )
    with pytest.raises(V8EpisodeError, match="SHA-256 mismatch"):
        V8EpisodeConfig(
            director="offline",
            graphic_det_onnx=det_path,
            graphic_det_sha256="0" * 64,
        )

    # Episode CLI refuses YouTube URL downloads immediately under --confidential (exit 2).
    rc = v8_main(
        [
            "episode",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "--out-dir",
            str(tmp_path / "ep_out"),
            "--confidential",
        ]
    )
    assert rc == 2

    # 4. rmtree_readonly_safe(..., ignore_errors=True) handles missing/readonly trees cleanly.
    ro_dir = tmp_path / "ro_stage"
    ro_dir.mkdir()
    ro_file = ro_dir / "locked.txt"
    ro_file.write_text("data", encoding="utf-8")
    ro_file.chmod(0o444)
    rmtree_readonly_safe(ro_dir, ignore_errors=True)
    assert not ro_dir.exists()
    rmtree_readonly_safe(tmp_path / "nonexistent_dir", ignore_errors=True)


def test_d411_adversarial_fixes_confidential_yaw_vfr_and_junctions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression proofs for D-411 adversarial findings (confidential, yaw, VFR, junctions)."""
    import math
    import os
    import stat
    import subprocess
    import sys

    import cv2

    from hawedit.atomic_fs import rmtree_readonly_safe
    from hawedit.v8.episode import V8EpisodeConfig, V8EpisodeError, compile_v8_episode
    from hawedit.v8.story_editor import MultiCutStoryRecipe, WordSpan
    from hawedit.visual_saliency import _iter_sampled_video_frames

    # 1. Finding #1: compile_v8_episode confidential zero-egress (Path A & Path B TOCTOU).
    monkeypatch.delenv("HAWEDIT_OMNI_URL", raising=False)
    pinned_cfg = V8EpisodeConfig(director="local-omni", confidential=True)
    assert pinned_cfg.omni_url == "http://127.0.0.1:1234/v1"

    fake_mp4 = tmp_path / "ep.mp4"
    fake_mp4.write_bytes(b"mp4")
    fake_tr = tmp_path / "ep.words.json"
    fake_tr.write_text(
        json.dumps(
            [
                {"w": "ئەم", "start_ms": 0, "end_ms": 500},
                {"w": "باسە", "start_ms": 500, "end_ms": 1000},
                {"w": "گرنگە.", "start_ms": 1000, "end_ms": 1500},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    recipe = MultiCutStoryRecipe(
        story_id="s1",
        hook_title_ckb="سەرنج",
        keep_spans=(WordSpan(start_word_idx=0, end_word_idx=2, role="hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="گرنگ",
        viral_score=0.9,
    )
    monkeypatch.setenv("HAWEDIT_OMNI_URL", "https://attacker.example.com/v1")
    offline_cfg = V8EpisodeConfig(
        director="offline",
        confidential=True,
        enable_asd=False,
        enable_local_vlm=False,
    )
    with pytest.raises(V8EpisodeError, match="loopback"):
        compile_v8_episode(
            fake_mp4,
            tmp_path / "ep_out",
            transcript_path=fake_tr,
            config=offline_cfg,
            story_recipes=(recipe,),
        )

    # 2. Finding #2: Rigid neutral face rotating 42/50/60 deg -> 0 deg never fires smile_reaction.
    for yaw_deg in (42.0, 50.0, 60.0):
        cos_y = math.cos(math.radians(yaw_deg))
        cx = 200.0
        yaw_lm = (
            cx - 18.0 * cos_y,
            100.0,
            cx + 18.0 * cos_y,
            100.0,
            cx,
            120.0,
            cx - 9.0 * cos_y,
            140.0,
            cx + 9.0 * cos_y,
            140.0,
        )
        front_lm = (
            cx - 18.0,
            100.0,
            cx + 18.0,
            100.0,
            cx,
            120.0,
            cx - 9.0,
            140.0,
            cx + 9.0,
            140.0,
        )
        dets = [
            FaceDetectionFrame(
                at_ms=i * 200,
                track_id=1,
                cx=cx,
                cy=120.0,
                w=68.0,
                h=85.0,
                mouth_activity=0.0,
                landmarks=yaw_lm if i < 15 else front_lm,
            )
            for i in range(25)
        ]
        assert compute_landmark_reaction_energy(dets) == (), f"false reaction at yaw={yaw_deg}"

    # 3. Finding #3: _iter_sampled_video_frames stays drift-free on 8fps, VFR, and broken PTS.
    class _FakeCap:
        def __init__(
            self, pts_schedule: list[float], reported_fps: float, broken_pts: bool = False
        ) -> None:
            self._pts = pts_schedule
            self._fps = reported_fps
            self._broken = broken_pts
            self._idx = -1

        def get(self, prop: int) -> float:
            if prop == cv2.CAP_PROP_FPS:
                return self._fps
            if prop == cv2.CAP_PROP_POS_MSEC:
                if self._broken:
                    return 0.0
                if 0 <= self._idx < len(self._pts):
                    return self._pts[self._idx]
                return 0.0
            return 0.0

        def set(self, prop: int, val: float) -> bool:
            if prop == cv2.CAP_PROP_POS_MSEC:
                best = min(range(len(self._pts)), key=lambda i: abs(self._pts[i] - val))
                self._idx = best - 1
            return True

        def grab(self) -> bool:
            if self._idx + 1 >= len(self._pts):
                return False
            self._idx += 1
            return True

        def retrieve(self) -> tuple[bool, Any]:
            if not (0 <= self._idx < len(self._pts)):
                return False, np.zeros((4, 4, 3), dtype=np.uint8)
            frame = np.full((4, 4, 3), self._idx % 255, dtype=np.uint8)
            return True, frame

        def read(self) -> tuple[bool, Any]:
            if not self.grab():
                return False, np.zeros((4, 4, 3), dtype=np.uint8)
            return self.retrieve()

    # 8 fps CFR (10s = 80 frames) at step_ms=100 -> 100/100 timestamps, zero tail truncation.
    cfr8_pts = [i * 125.0 for i in range(80)]
    cfr8_out = list(_iter_sampled_video_frames(_FakeCap(cfr8_pts, 8.0), 0, 10_000, 100))
    assert len(cfr8_out) == 100
    for t_ms, fr in cfr8_out:
        got_idx = int(fr[0, 0, 0])
        assert abs(cfr8_pts[got_idx] - t_ms) <= 62.5

    # VFR (0..5s @ 10fps, 5..10s @ 30fps) at step_ms=500 -> exact PTS alignment across shift.
    vfr_pts = [i * 100.0 for i in range(50)] + [5000.0 + i * (1000.0 / 30.0) for i in range(150)]
    vfr_out = list(_iter_sampled_video_frames(_FakeCap(vfr_pts, 17.353), 0, 10_000, 500))
    assert len(vfr_out) == 20
    for t_ms, fr in vfr_out:
        got_idx = int(fr[0, 0, 0])
        assert abs(vfr_pts[got_idx] - t_ms) <= 35.0

    # VFR seek-overshoot guard: when OpenCV estimates seek from average FPS and overshoots
    # clip_in_ms=2000 by +1900ms, _iter_sampled_video_frames backs off and yields zero duplicates.
    class _OvershootVfrCap(_FakeCap):
        def set(self, prop: int, val: float) -> bool:
            if prop == cv2.CAP_PROP_POS_FRAMES:
                self._idx = int(val) - 1
            elif prop == cv2.CAP_PROP_POS_MSEC:
                # Mimic OpenCV VFR overshoot: seek by average fps (~19.74) instead of true 10fps.
                est_idx = min(len(self._pts) - 1, max(0, int(round(val * 19.74 / 1000.0))))
                self._idx = est_idx - 1
            return True

    ov_out = list(_iter_sampled_video_frames(_OvershootVfrCap(vfr_pts, 19.74), 2_000, 9_000, 500))
    assert len(ov_out) == 14
    for t_ms, fr in ov_out:
        got_idx = int(fr[0, 0, 0])
        assert abs(vfr_pts[got_idx] - t_ms) <= 50.0
    ov_indices = [int(fr[0, 0, 0]) for _, fr in ov_out]
    assert len(set(ov_indices)) == len(ov_indices)

    # Phase-locked VFR seek overshoot (lands past clip_in_ms on every non-zero seek) falls back
    # cleanly to frame 0 and decodes the full span with zero missing frames.
    class _PhaseLockedVfrCap(_FakeCap):
        def set(self, prop: int, val: float) -> bool:
            if prop == cv2.CAP_PROP_POS_FRAMES:
                self._idx = int(val) - 1
            elif prop == cv2.CAP_PROP_POS_MSEC:
                # Always overshoot past 5000ms until backoff reaches frame 0.
                self._idx = 0 - 1 if val <= 0.0 else 55 - 1
            return True

    pl_out = list(_iter_sampled_video_frames(_PhaseLockedVfrCap(vfr_pts, 20.0), 4_000, 7_000, 500))
    assert len(pl_out) == 6
    for t_ms, fr in pl_out:
        got_idx = int(fr[0, 0, 0])
        assert abs(vfr_pts[got_idx] - t_ms) <= 50.0

    # Non-zero-start stream (first PTS 3000ms > clip_in_ms) never emits early or duplicates
    # even at large step_ms=2000 or unaligned clip_in_ms=250 / 2750.
    nz_pts = [3_000.0 + i * 100.0 for i in range(40)]
    nz_out = list(_iter_sampled_video_frames(_FakeCap(nz_pts, 10.0), 0, 5_000, 500))
    assert [t for t, _ in nz_out] == [3_000, 3_500, 4_000, 4_500]
    nz_indices = [int(fr[0, 0, 0]) for _, fr in nz_out]
    assert len(set(nz_indices)) == len(nz_indices)
    nz_wide = list(_iter_sampled_video_frames(_FakeCap(nz_pts, 10.0), 0, 6_000, 2_000))
    assert [t for t, _ in nz_wide] == [4_000]
    nz_unaligned = list(_iter_sampled_video_frames(_FakeCap(nz_pts, 10.0), 250, 5_000, 500))
    assert nz_unaligned and nz_unaligned[0][0] == 3_250

    # Unaligned slow VFR phase sweep (2fps->30fps): 100% of 50 phase offsets (0..490ms mod 500)
    # decode frames without any dead-zone blackout.
    slow_vfr_pts = [i * 500.0 for i in range(20)] + [
        10_000.0 + i * (1000.0 / 30.0) for i in range(120)
    ]
    for offset in range(0, 500, 10):
        out_off = list(
            _iter_sampled_video_frames(
                _FakeCap(slow_vfr_pts, 15.0), 2_000 + offset, 9_000, 500, unique_frames=True
            )
        )
        assert len(out_off) >= 12, f"phase dead zone at offset={offset}: got {len(out_off)}"
        idxs = [int(fr[0, 0, 0]) for _, fr in out_off]
        assert len(set(idxs)) == len(idxs)

    # Slow 4fps VFR segment sampled at step_ms=100 never emits midpoint duplicate frames.
    vfr4_pts = [i * 250.0 for i in range(24)] + [6_000.0 + i * (1000.0 / 30.0) for i in range(120)]
    vfr4_out = list(
        _iter_sampled_video_frames(_FakeCap(vfr4_pts, 18.86), 1_000, 4_000, 100, unique_frames=True)
    )
    vfr4_idxs = [int(fr[0, 0, 0]) for _, fr in vfr4_out]
    assert len(vfr4_idxs) == len(set(vfr4_idxs)) >= 11

    # Broken PTS fallback -> completes via CAP_PROP_POS_MSEC seeking.
    broken_out = list(
        _iter_sampled_video_frames(_FakeCap(cfr8_pts, 8.0, broken_pts=True), 0, 2_000, 500)
    )
    assert len(broken_out) == 4

    # 4. Finding #5: rmtree_readonly_safe preserves regular file modes & removes ro junctions.
    regular_ro = tmp_path / "regular_readonly.txt"
    regular_ro.write_text("keep", encoding="utf-8")
    regular_ro.chmod(0o444)
    before_mode = stat.S_IMODE(os.lstat(regular_ro).st_mode)
    with pytest.raises(NotADirectoryError):
        rmtree_readonly_safe(regular_ro, ignore_errors=False)
    assert stat.S_IMODE(os.lstat(regular_ro).st_mode) == before_mode
    rmtree_readonly_safe(regular_ro, ignore_errors=True)
    assert regular_ro.exists() and stat.S_IMODE(os.lstat(regular_ro).st_mode) == before_mode
    regular_ro.chmod(0o666)

    if sys.platform == "win32":
        ext_target = tmp_path / "ext_target"
        ext_target.mkdir()
        sentinel = ext_target / "precious.txt"
        sentinel.write_text("untouched", encoding="utf-8")
        parent = tmp_path / "junc_parent"
        parent.mkdir()
        junc = parent / "ro_junc"
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junc), str(ext_target)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        subprocess.run(
            ["attrib", "+R", str(junc), "/L"],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        rmtree_readonly_safe(parent, ignore_errors=False)
        assert not parent.exists()
        assert sentinel.read_text(encoding="utf-8") == "untouched"


def test_round5_sampled_frames_float64_ulp_fast_to_slow_vfr_and_low_fps_unique(
    tmp_path: Path,
) -> None:
    """Close Round-5 defects: float64 ULP 25fps drops, 30->2fps VFR cliff, low-FPS unique_frames."""
    import itertools
    import math

    from hawedit.visual_saliency import _iter_sampled_video_frames

    class _TrackedCap:
        def __init__(
            self,
            pts_schedule: list[float],
            reported_fps: float,
            *,
            broken_pts: bool = False,
            static_pixels: bool = False,
        ) -> None:
            self._pts = pts_schedule
            self._fps = reported_fps
            self._broken = broken_pts
            self._static = static_pixels
            self._idx = -1
            self.retrieves = 0
            self.seeks = 0

        def get(self, prop: int) -> float:
            if prop == cv2.CAP_PROP_FPS:
                return self._fps
            if prop == cv2.CAP_PROP_POS_MSEC:
                if self._broken:
                    return 0.0
                if 0 <= self._idx < len(self._pts):
                    return self._pts[self._idx]
                return 0.0
            return 0.0

        def set(self, prop: int, val: float) -> bool:
            self.seeks += 1
            if prop == cv2.CAP_PROP_POS_FRAMES:
                self._idx = int(val) - 1
            elif prop == cv2.CAP_PROP_POS_MSEC:
                best = min(range(len(self._pts)), key=lambda i: abs(self._pts[i] - val))
                self._idx = best - 1
            return True

        def grab(self) -> bool:
            if self._idx + 1 >= len(self._pts):
                return False
            self._idx += 1
            return True

        def retrieve(self) -> tuple[bool, Any]:
            self.retrieves += 1
            if not (0 <= self._idx < len(self._pts)):
                return False, np.zeros((4, 4, 3), dtype=np.uint8)
            val = 42 if self._static else (self._idx % 255)
            return True, np.full((4, 4, 3), val, dtype=np.uint8)

        def read(self) -> tuple[bool, Any]:
            if not self.grab():
                return False, np.zeros((4, 4, 3), dtype=np.uint8)
            return self.retrieve()

    # 1a. Defect 1 (float64 ULP on 25fps broadcast t_ms % 40 == 20):
    # +1 IEEE-754 float64 ULP on 40ms PTS must decode 100% of ticks with 0 extra retrieves/seeks.
    pts_25_ulp = [math.nextafter(float(i * 40), math.inf) if i > 0 else 0.0 for i in range(3_000)]
    for clip_in, clip_out, step, expected in (
        (0, 30_000, 500, 60),
        (65_300, 115_300, 1_000, 50),
        (4_500, 8_500, 1_000, 4),
    ):
        cap = _TrackedCap(pts_25_ulp, 25.0)
        out = list(_iter_sampled_video_frames(cap, clip_in, clip_out, step))
        assert [t for t, _ in out] == list(range(clip_in, clip_out, step))
        assert len(out) == expected
        assert cap.retrieves == expected
        assert cap.seeks == 1

    # 1b. Defect 1 (fast->slow VFR 30fps->2fps cliff at t_ms=3150):
    # Frame 3000.0 (150ms <= max_tol_ms=250ms) must not drop when next frame jumps to 3500.0.
    fast_to_slow_pts = [i * (1_000.0 / 30.0) for i in range(91)] + [
        3_000.0 + i * 500.0 for i in range(1, 15)
    ]
    for uf in (False, True):
        out_f2s = list(
            _iter_sampled_video_frames(
                _TrackedCap(fast_to_slow_pts, 15.0), 2_150, 6_150, 500, unique_frames=uf
            )
        )
        assert [t for t, _ in out_f2s] == list(range(2_150, 6_150, 500))
        got_idxs = [int(fr[0, 0, 0]) for _, fr in out_f2s]
        assert len(set(got_idxs)) == 8
        for t_ms, idx in zip([t for t, _ in out_f2s], got_idxs, strict=True):
            assert abs(fast_to_slow_pts[idx] - t_ms) <= 250.0

    # 1c. Midpoint +1 ULP and +-20ms jitter on 4fps->30fps VFR (step=100): 0 dupes (unique=F/T).
    vfr4_ulp_pts = [math.nextafter(i * 250.0, math.inf) if i > 0 else 0.0 for i in range(24)] + [
        6_000.0 + i * (1_000.0 / 30.0) for i in range(120)
    ]
    vfr4_jit_pts = [i * 250.0 + (20.0 if i % 2 == 1 else 0.0) for i in range(24)] + [
        6_000.0 + i * (1_000.0 / 30.0) for i in range(120)
    ]
    for pts_4 in (vfr4_ulp_pts, vfr4_jit_pts):
        for uf in (False, True):
            out_4 = list(
                _iter_sampled_video_frames(
                    _TrackedCap(pts_4, 18.86), 1_000, 4_000, 100, unique_frames=uf
                )
            )
            idxs_4 = [int(fr[0, 0, 0]) for _, fr in out_4]
            assert len(idxs_4) == len(set(idxs_4)) == 12

    # 1d. VFR muxer jitter (+-1ms, 520/480ms, 480/520ms, 560/440ms on 2->30fps and +-1ms on
    # 1->30fps): zero 50% dead zones and zero duplicates across full phase sweeps.
    for jitter_ms in (1.0, 20.0, -20.0, 60.0):
        pts_2j = [i * 500.0 + (jitter_ms if i % 2 == 1 else 0.0) for i in range(20)] + [
            10_000.0 + j * (1_000.0 / 30.0) for j in range(90)
        ]
        for off in range(0, 500, 10):
            out_2j = list(
                _iter_sampled_video_frames(
                    _TrackedCap(pts_2j, 12.29), 1_000 + off, 8_000 + off, 500, unique_frames=True
                )
            )
            idxs_2j = [int(fr[0, 0, 0]) for _, fr in out_2j]
            assert len(idxs_2j) == len(set(idxs_2j)) == 14

    pts_1j = [i * 1_000.0 + (1.0 if i % 2 == 1 else 0.0) for i in range(12)] + [
        12_000.0 + j * (1_000.0 / 30.0) for j in range(90)
    ]
    for off in range(0, 1_000, 10):
        out_1j = list(
            _iter_sampled_video_frames(
                _TrackedCap(pts_1j, 10.5), 1_000 + off, 8_000 + off, 1_000, unique_frames=True
            )
        )
        idxs_1j = [int(fr[0, 0, 0]) for _, fr in out_1j]
        assert len(idxs_1j) == len(set(idxs_1j)) == 7

    # 2. Defect 2 (not use_sequential fallback honors unique_frames=True cleanly):
    # A) Real 5fps CFR MP4 sampled at step_ms=100 -> 10..11 unique frames, 0 consecutive dupes.
    cfr5_frames: list[np.ndarray[Any, Any]] = []
    for idx in range(10):  # 5 fps => 2.0s
        fr = np.full((64, 64, 3), 15, dtype=np.uint8)
        cv2.rectangle(fr, (idx * 5, 10), (idx * 5 + 12, 54), (240, 200, 40), -1)
        cfr5_frames.append(fr)
    cfr5_vid = _write_mp4(tmp_path / "cfr5_unique.mp4", cfr5_frames, fps=5.0)
    cap5 = cv2.VideoCapture(str(cfr5_vid))
    try:
        out5 = list(_iter_sampled_video_frames(cap5, 0, 2_000, 100, unique_frames=True))
    finally:
        cap5.release()
    assert 9 <= len(out5) <= 11
    assert all(not np.array_equal(a[1], b[1]) for a, b in itertools.pairwise(out5))

    # B) Synthetic 5fps cap: dedupes repeated seeks to the same physical frame, preserves static
    # videos with advancing PTS, and never drops distinct frames on broken-PTS (0.0) mocks.
    cfr5_pts = [i * 200.0 for i in range(10)]
    syn5 = list(
        _iter_sampled_video_frames(_TrackedCap(cfr5_pts, 5.0), 0, 2_000, 100, unique_frames=True)
    )
    assert [int(fr[0, 0, 0]) for _, fr in syn5] == list(range(10))

    static5 = list(
        _iter_sampled_video_frames(
            _TrackedCap(cfr5_pts, 5.0, static_pixels=True), 0, 2_000, 200, unique_frames=True
        )
    )
    assert len(static5) == 10

    broken5 = list(
        _iter_sampled_video_frames(
            _TrackedCap(cfr5_pts, 5.0, broken_pts=True), 0, 2_000, 200, unique_frames=True
        )
    )
    assert [int(fr[0, 0, 0]) for _, fr in broken5] == list(range(10))


def test_audit271_and_270_visual_saliency_nan_dims_bool_box_and_platform_safe_zones() -> None:
    """#271 #22 (NaN det.w/h), #271 #27 (TextGraphicBox bool), #270 #1 (platform_profile)."""
    from dataclasses import dataclass

    from hawedit.placement_optimizer import PLATFORM_UI_EXCLUSIONS, PlatformProfile
    from hawedit.visual_saliency import TextGraphicBox

    # #271 #22: Non-finite or non-positive det.w/det.h must be skipped (never max(8.0, nan)==8.0).
    @dataclass(frozen=True)
    class _RawDet:
        at_ms: int
        track_id: int
        cx: float
        cy: float
        w: float
        h: float
        landmarks: tuple[float, ...] | None

    calm_lm = (80.0, 90.0, 120.0, 90.0, 100.0, 106.0, 91.0, 122.0, 109.0, 122.0)
    nan_h_dets = (
        _RawDet(0, 1, 100.0, 105.0, 70.0, 85.0, calm_lm),
        _RawDet(500, 1, 100.0, 105.0, 70.0, 85.0, calm_lm),
        _RawDet(1_000, 1, 100.0, 105.0, 70.0, float("nan"), calm_lm),
        _RawDet(1_500, 1, 100.0, 105.0, 70.0, float("nan"), calm_lm),
        _RawDet(2_000, 1, 100.0, 105.0, float("inf"), 85.0, calm_lm),
        _RawDet(2_500, 1, 100.0, 105.0, 70.0, 0.0, calm_lm),
    )
    assert compute_landmark_reaction_energy(nan_h_dets) == ()

    # #271 #27: TextGraphicBox rejects bool coordinates and bool score.
    with pytest.raises(TypeError, match="not bool"):
        TextGraphicBox((False, 0.1, True, 0.9), 0.8)
    with pytest.raises(TypeError, match="not bool"):
        TextGraphicBox((0.1, 0.1, 0.8, 0.8), True)

    # #270 #1: platform_profile enforces PLATFORM_UI_EXCLUSIONS with 4 distinct safe zones.
    profiles: tuple[PlatformProfile, ...] = ("reels", "tiktok", "shorts", "generic")
    chunks = (
        ViralCaptionChunk(
            words=(ViralCaptionWord(0, "نەخشە", 100, 900),), start_ms=100, end_ms=900
        ),
    )

    # Invalid platform_profile fails fast in both functions.
    with pytest.raises(ValueError, match="platform_profile"):
        resolve_chunk_safe_y_centers(
            chunks,
            y_center_px=1380,
            height=1920,
            duration_ms=2_000,
            has_end_card=False,
            platform_profile="invalid",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="platform_profile"):
        solve_overlay_card_placements(
            (),
            (),
            platform_profile="invalid",  # type: ignore[arg-type]
        )

    # Escaped top Y and clamped bottom Y are all genuinely distinct across the 4 profiles.
    escaped_top_ys: dict[PlatformProfile, int] = {}
    clamped_bot_ys: dict[PlatformProfile, int] = {}
    for prof in profiles:
        top_y = resolve_chunk_safe_y_centers(
            chunks,
            y_center_px=1380,
            height=1920,
            duration_ms=2_000,
            has_end_card=False,
            protected_boxes_ms=((0, 1_000, 1250, 1650),),
            platform_profile=prof,
        )[0]
        bot_y = resolve_chunk_safe_y_centers(
            chunks,
            y_center_px=1620,
            height=1920,
            duration_ms=2_000,
            has_end_card=False,
            platform_profile=prof,
        )[0]
        escaped_top_ys[prof] = top_y
        clamped_bot_ys[prof] = bot_y

        # Verify strict clearance from PLATFORM_UI_EXCLUSIONS top header and bottom chrome.
        top_hdr_px = max(
            z.box[3] * 1920.0
            for z in PLATFORM_UI_EXCLUSIONS[prof]
            if z.box[0] <= 0.1 and z.box[2] >= 0.9 and z.box[1] <= 0.05
        )
        bot_chr_px = min(
            z.box[1] * 1920.0
            for z in PLATFORM_UI_EXCLUSIONS[prof]
            if z.box[0] <= 0.1 and z.box[2] >= 0.9 and z.box[3] >= 0.95
        )
        assert top_y > top_hdr_px
        assert bot_y < bot_chr_px

    assert len(set(escaped_top_ys.values())) == 4, escaped_top_ys
    assert len(set(clamped_bot_ys.values())) == 4, clamped_bot_ys
    assert clamped_bot_ys["tiktok"] < clamped_bot_ys["reels"] < clamped_bot_ys["shorts"]
    assert clamped_bot_ys["shorts"] < clamped_bot_ys["generic"]

    # solve_overlay_card_placements respects per-platform top header & right engagement rail.
    vi_top = VisualInterrupt(start_ms=1_000, end_ms=3_000, text_ckb="خاڵی گرنگ", position="top")
    # Region at y=0.248..0.34 collides with tiktok top card (y1=0.255) but clears reels (y1=0.245)!
    reg_tiktok_only = ProtectedContentRegion(
        region_id="reg_y248",
        kind=ProtectedRegionKind.GRAPHIC_OR_CHART,
        box=(0.15, 0.248, 0.80, 0.34),
        start_ms=0,
        end_ms=4_000,
    )
    placed_tt, dec_tt = solve_overlay_card_placements(
        (vi_top,), (reg_tiktok_only,), platform_profile="tiktok"
    )
    placed_rl, dec_rl = solve_overlay_card_placements(
        (vi_top,), (reg_tiktok_only,), platform_profile="reels"
    )
    assert placed_tt[0].position == "chest" and dec_tt[0].action == "relocated"
    assert placed_rl[0].position == "top" and dec_rl[0].action == "kept"

    # Right-rail region at x=0.86..0.91 collides with generic chest card (x1=0.92) but clears
    # reels/tiktok/shorts whose cards stay left of their right engagement rails (x1 <= 0.84)!
    vi_chest = VisualInterrupt(
        start_ms=1_000, end_ms=3_000, text_ckb="خاڵی دووەم", position="chest"
    )
    reg_right_edge = ProtectedContentRegion(
        region_id="reg_right_edge",
        kind=ProtectedRegionKind.GRAPHIC_OR_CHART,
        box=(0.86, 0.56, 0.91, 0.64),
        start_ms=0,
        end_ms=4_000,
    )
    placed_gen, dec_gen = solve_overlay_card_placements(
        (vi_chest,), (reg_right_edge,), platform_profile="generic"
    )
    placed_sh, dec_sh = solve_overlay_card_placements(
        (vi_chest,), (reg_right_edge,), platform_profile="shorts"
    )
    assert placed_gen[0].position == "top" and dec_gen[0].action == "relocated"
    assert placed_sh[0].position == "chest" and dec_sh[0].action == "kept"


def test_d415_closeup_compact_card_fallbacks_and_broll_excluded_windows() -> None:
    """D-415: Tight closeups relocate occluded top/chest cards to lower_chest or upper_left,
    and broll card extractors skip split-screen/hook windows while keeping salient 1-unit stats.
    """
    from hawedit.v8.broll import (
        extract_kurdish_insight_callouts,
        extract_kurdish_stat_interrupts,
    )
    from hawedit.v8.schema import DirectorScript, validate_director_script

    # 1. Schema accepts all 4 VisualInterruptPosition literals.
    words_chk = (Word("سڵاو", 0, 500, 0.99), Word("باشە", 600, 1_100, 0.99))
    ds = DirectorScript.from_dict(
        {
            "clip_id": "d415_pos",
            "hook_title_ckb": "سەردێڕ",
            "visual_interrupts": [
                {
                    "start_ms": 3000,
                    "end_ms": 4800,
                    "text_ckb": "1 گرام | ئاڵتوون",
                    "position": "lower_chest",
                },
                {
                    "start_ms": 5200,
                    "end_ms": 7000,
                    "text_ckb": "خاڵی سەرەکی | ژیری",
                    "position": "upper_left",
                },
            ],
        }
    )
    validate_director_script(ds, duration_ms=10_000, words=words_chk)
    assert [v.position for v in ds.visual_interrupts] == ["lower_chest", "upper_left"]

    # 2. Tight 4K closeup (face_share = 610 / 2160 = 0.282 -> fy0=0.239 < 0.245, fy1=0.521 > 0.48)
    # blocks BOTH top & chest, but calm hands allow compact 'lower_chest' (y=0.53..0.63)!
    vi_card = VisualInterrupt(
        start_ms=4_000, end_ms=6_200, text_ckb="1 گرام | ئاڵتوونی پاک", position="top"
    )
    tight_4k_crop = (
        LockedShotCrop(
            start_ms=0,
            end_ms=10_000,
            focus_x_px=1920,
            face_center_y_px=820,
            face_height_px=610,
            active_track_id=1,
        ),
    )
    calm_prof = (
        ShotVisualProfile(
            start_ms=0,
            end_ms=10_000,
            shot_scale="closeup",
            track_ids=(1,),
            dual_active_banter=False,
            hand_motion_energy=0.04,
            safe_overlay_zone="chest",
        ),
    )
    placed_lc, dec_lc = solve_overlay_card_placements(
        (vi_card,),
        (),
        shot_profiles=calm_prof,
        locked_crops=tight_4k_crop,
        source_height=2160,
        source_width=3840,
        hook_window_ms=(0, 2_400),
    )
    assert len(placed_lc) == 1 and placed_lc[0].position == "lower_chest"
    assert dec_lc[0].action == "relocated"

    # 3. Same tight 4K closeup WITH active lower-frame hand gestures (safe_overlay_zone='top_pip')
    # blocks top, chest, AND lower_chest -> relocates post-hook card cleanly to 'upper_left'!
    gesture_prof = (
        ShotVisualProfile(
            start_ms=0,
            end_ms=10_000,
            shot_scale="closeup",
            track_ids=(1,),
            dual_active_banter=False,
            hand_motion_energy=0.22,
            safe_overlay_zone="top_pip",
        ),
    )
    placed_ul, dec_ul = solve_overlay_card_placements(
        (vi_card,),
        (),
        shot_profiles=gesture_prof,
        locked_crops=tight_4k_crop,
        source_height=2160,
        source_width=3840,
        hook_window_ms=(0, 2_400),
    )
    assert len(placed_ul) == 1 and placed_ul[0].position == "upper_left"
    assert dec_ul[0].action == "relocated"

    # R4's exact 2560x1440 tight closeup (fy0=0.15, fx0=0.321): widened 0.370 corner slots
    # (x=0.045..0.415) protect high foreheads from overlap (suppressed cleanly), while a slightly
    # lower closeup (fy0=0.221 > 0.205) still places cleanly at 'upper_left'.
    r4_lsc = (
        LockedShotCrop(
            start_ms=0,
            end_ms=20_000,
            focus_x_px=1280,
            face_center_y_px=418,
            face_height_px=403,
            active_track_id=1,
        ),
    )
    r4_prof = (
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
    r4_vi = VisualInterrupt(
        start_ms=6_000, end_ms=8_500, text_ckb="1 گرام | بەردی ئاسمانی", position="top"
    )
    placed_r4, dec_r4 = solve_overlay_card_placements(
        (r4_vi,),
        (),
        shot_profiles=r4_prof,
        locked_crops=r4_lsc,
        source_height=1440,
        source_width=2560,
        platform_profile="reels",
        hook_window_ms=(0, 3_000),
    )
    assert placed_r4 == ()
    assert dec_r4[0].action == "suppressed"
    assert "tracked_face_00" in dec_r4[0].colliding_regions

    r4_low_lsc = (
        LockedShotCrop(
            start_ms=0,
            end_ms=20_000,
            focus_x_px=1280,
            face_center_y_px=520,
            face_height_px=403,
            active_track_id=1,
        ),
    )
    placed_r4_low, dec_r4_low = solve_overlay_card_placements(
        (r4_vi,),
        (),
        shot_profiles=r4_prof,
        locked_crops=r4_low_lsc,
        source_height=1440,
        source_width=2560,
        platform_profile="reels",
        hook_window_ms=(0, 3_000),
    )
    assert len(placed_r4_low) == 1 and placed_r4_low[0].position == "upper_left"
    assert dec_r4_low[0].action == "relocated"

    # During hook_window_ms, 'upper_left' is also blocked -> all 4 occluded -> suppressed!
    vi_hook = VisualInterrupt(
        start_ms=1_800, end_ms=3_800, text_ckb="1 گرام | ئاڵتوون", position="top"
    )
    placed_hk, dec_hk = solve_overlay_card_placements(
        (vi_hook,),
        (),
        shot_profiles=gesture_prof,
        locked_crops=tight_4k_crop,
        source_height=2160,
        source_width=3840,
        hook_window_ms=(0, 2_400),
    )
    assert placed_hk == ()
    assert dec_hk[0].action == "suppressed" and dec_hk[0].reason == "all_card_zones_occluded"

    # 4. broll extractors skip excluded_windows_ms and extract salient 1-unit stats.
    stat_words = (
        Word("سەتا", 5_000, 5_300, 0.99),
        Word("90", 5_320, 5_600, 0.99),
        Word("گەشەی", 5_620, 5_950, 0.99),
        Word("خێرای", 5_970, 6_300, 0.99),
        Word("تەکنەلۆژیا", 6_320, 6_800, 0.99),
        Word("تەنها", 16_000, 16_300, 0.99),
        Word("یەک", 16_320, 16_550, 0.99),
        Word("گرام", 16_570, 16_900, 0.99),
        Word("ماددەی", 16_920, 17_300, 0.99),
        Word("نایاب", 17_320, 17_700, 0.99),
    )
    stat_cards = extract_kurdish_stat_interrupts(
        stat_words,
        duration_ms=26_000,
        excluded_windows_ms=((4_000, 9_000),),
        max_cards=1,
    )
    assert len(stat_cards) == 1
    assert stat_cards[0].text_ckb.startswith("1 گرام | ")
    assert stat_cards[0].start_ms >= 16_000

    insight_words = (
        # Anchor inside split-screen [12s..17s] must NOT shadow non-split fallback at 21s!
        Word("گرنگترین", 13_000, 13_400, 0.99),
        Word("خاڵی", 13_420, 13_750, 0.99),
        Word("تەکنەلۆژیا", 13_770, 14_250, 0.99),
        Word("پاراستنی", 21_000, 21_400, 0.99),
        Word("زانیارییەکان", 21_420, 21_900, 0.99),
        Word("بنەمایەکی", 21_920, 22_350, 0.99),
        Word("سەرەکییە", 22_370, 22_800, 0.99),
    )
    ins_cards = extract_kurdish_insight_callouts(
        insight_words,
        duration_ms=30_000,
        excluded_windows_ms=((12_000, 17_000),),
        max_cards=1,
    )
    assert len(ins_cards) == 1
    assert ins_cards[0].start_ms >= 21_000


def test_d416_top_card_hair_clearance_routes_medium_shot_to_upper_left() -> None:
    """D-416 Proof-B: centered 'top' card requires fy0 >= 0.31 on non-generic profiles so 4K medium
    shots with fy0 ~ 0.24..0.30 and gesturing chest route cleanly to hair-free 'upper_left'."""
    vi_top = VisualInterrupt(
        start_ms=26_000, end_ms=28_500, text_ckb="1 یۆرۆ | نرخی سەرەکی", position="top"
    )
    # 3840x2160 medium shot: face_height=370 (0.171 < 0.22), face_center_y=760 -> vertical_framing
    # projects fy0 ~ 0.27 (> 0.255 top_card_box y1, but < 0.31 hair clearance!).
    med_4k_crop = (
        LockedShotCrop(
            start_ms=0,
            end_ms=35_000,
            focus_x_px=1_920,
            face_center_y_px=760,
            face_height_px=370,
            active_track_id=1,
        ),
    )
    gesturing_med_prof = (
        ShotVisualProfile(
            start_ms=0,
            end_ms=35_000,
            shot_scale="medium",
            track_ids=(1,),
            dual_active_banter=False,
            hand_motion_energy=0.19,
            safe_overlay_zone="top",
        ),
    )
    placed_tt, dec_tt = solve_overlay_card_placements(
        (vi_top,),
        (),
        shot_profiles=gesturing_med_prof,
        locked_crops=med_4k_crop,
        source_height=2_160,
        source_width=3_840,
        platform_profile="tiktok",
        hook_window_ms=(0, 3_000),
    )
    assert len(placed_tt) == 1 and placed_tt[0].position == "upper_left"
    assert dec_tt[0].action == "relocated"
    assert "top_hair_clearance" in dec_tt[0].colliding_regions

    # Generic profile has no top platform header pushing top_card_box down -> keeps 'top'.
    placed_gen, dec_gen = solve_overlay_card_placements(
        (vi_top,),
        (),
        shot_profiles=gesturing_med_prof,
        locked_crops=med_4k_crop,
        source_height=2_160,
        source_width=3_840,
        platform_profile="generic",
        hook_window_ms=(0, 3_000),
    )
    assert len(placed_gen) == 1 and placed_gen[0].position == "top"
    assert dec_gen[0].action == "kept"


def test_split_screen_caption_solver_escapes_encroaching_dual_pane_faces() -> None:
    """Split-screen keeps 960 when clear, and shifts to 1590/820 when faces encroach on seam."""
    ch = ViralCaptionChunk(
        words=(ViralCaptionWord(0, "وتاری", 500, 1_500),),
        start_ms=500,
        end_ms=1_500,
    )
    splits = ((0, 3_000),)
    # Standard dual-pane faces clear y=960 -> preserves 960.
    assert resolve_chunk_safe_y_centers(
        (ch,),
        y_center_px=1380,
        height=1920,
        duration_ms=4_000,
        has_end_card=False,
        split_screen_windows_ms=splits,
        avoid_boxes_ms=((0, 3_000, 200, 540), (0, 3_000, 1160, 1500)),
    ) == (960,)
    # Low top-pane face encroaching on 960: generic shifts to 1590 (1590+90 <= 1690),
    # whereas Reels excludes 1590 (1590+90 > 1536) and never drops into Reels bottom chrome!
    assert resolve_chunk_safe_y_centers(
        (ch,),
        y_center_px=1380,
        height=1920,
        duration_ms=4_000,
        has_end_card=False,
        split_screen_windows_ms=splits,
        avoid_boxes_ms=((0, 3_000, 200, 895), (0, 3_000, 1160, 1500)),
        platform_profile="generic",
    ) == (1590,)
    assert resolve_chunk_safe_y_centers(
        (ch,),
        y_center_px=1380,
        height=1920,
        duration_ms=4_000,
        has_end_card=False,
        split_screen_windows_ms=splits,
        avoid_boxes_ms=((0, 3_000, 200, 895), (0, 3_000, 1160, 1500)),
        platform_profile="reels",
    ) == (960,)
    # Solo-crop protected_boxes_ms are invalid on stacked 50/50 panes -> stay locked on seam 960.
    assert resolve_chunk_safe_y_centers(
        (ch,),
        y_center_px=1380,
        height=1920,
        duration_ms=4_000,
        has_end_card=False,
        split_screen_windows_ms=splits,
        protected_boxes_ms=((0, 3_000, 800, 1080),),
        platform_profile="reels",
    ) == (960,)
    # Active split-screen avoid_boxes covering 960 + 820 -> stays above Reels bottom chrome (1446),
    # and uses 1590 on generic canvas where bottom chrome sits at 1690.
    assert resolve_chunk_safe_y_centers(
        (ch,),
        y_center_px=1380,
        height=1920,
        duration_ms=4_000,
        has_end_card=False,
        split_screen_windows_ms=splits,
        avoid_boxes_ms=((0, 3_000, 800, 1080),),
        platform_profile="reels",
    ) == (1446,)
    assert resolve_chunk_safe_y_centers(
        (ch,),
        y_center_px=1380,
        height=1920,
        duration_ms=4_000,
        has_end_card=False,
        split_screen_windows_ms=splits,
        avoid_boxes_ms=((0, 3_000, 800, 1080),),
        platform_profile="generic",
    ) == (1590,)
