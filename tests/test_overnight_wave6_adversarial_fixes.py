"""Regression tests for Wave 6: closing every edge case found by Adversarial Verifier."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from hawedit.assembly import AssemblySpan
from hawedit.atomic_fs import rmtree_readonly_safe
from hawedit.audio_signals import SentenceAudioMetrics
from hawedit.caption_layout import detect_protected_visual_regions
from hawedit.content_type import resolve_effective_configuration
from hawedit.http_transport import validate_local_endpoint_url
from hawedit.pipeline import _build_clip_punch_ins, _remap_source_ms_to_spans
from hawedit.sentences import Sentence
from hawedit.shot_plan import ProtectedRegionKind
from hawedit.transcripts import Word
from hawedit.v8.asd import FaceDetectionFrame, _extract_lr_asd_crop
from hawedit.v8.compiler import V8CompileConfig, V8CompileError, compile_v8_clip


def test_v8_confidential_blocks_remote_hawedit_omni_url_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HAWEDIT_OMNI_URL", "https://remote-exfil.example.com/v1")
    with pytest.raises(V8CompileError, match="loopback"):
        V8CompileConfig(director_backend="local-omni", confidential=True)

    # Also refuses if env var mutates AFTER config construction before compile_v8_clip runs
    monkeypatch.setenv("HAWEDIT_OMNI_URL", "http://127.0.0.1:1234/v1")
    cfg = V8CompileConfig(
        director_backend="local-omni",
        confidential=True,
        enable_local_vlm=False,
        enable_asd=False,
    )
    monkeypatch.setenv("HAWEDIT_OMNI_URL", "https://remote-exfil.example.com/v1")
    dummy_mp4 = tmp_path / "src.mp4"
    dummy_mp4.write_bytes(b"mp4")
    with pytest.raises(V8CompileError, match="loopback"):
        compile_v8_clip(
            source_mp4=dummy_mp4,
            clip_id="conf_env_check",
            clip_in_ms=0,
            clip_out_ms=1000,
            words=(Word("سڵاو", 0, 500, 0.99),),
            out_dir=tmp_path / "out",
            config=cfg,
        )


def test_validate_local_endpoint_url_rejects_bad_ports_query_params_hash_del() -> None:
    for bad in (
        "http://127.0.0.1:notaport/v1",
        "http://127.0.0.1:99999/v1",
        "http://127.0.0.1/v1?leak=1",
        "http://127.0.0.1/v1;param=1",
        "http://127.0.0.1/v1#",
        "http://127.0.0.1:1234/v1\x7f",
    ):
        with pytest.raises(ValueError):
            validate_local_endpoint_url(bad, label="test")


def test_build_clip_punch_ins_preserves_relative_payoff_when_clip_in_ms_is_nonzero() -> None:
    # Under story_assembly, clip.in_ms is source clock (120_000) while remapped_payoff_ms is 18_000
    sent = Sentence(
        words=(Word("سڵاو", 120_000, 130_000, 0.99), Word("کوردستان", 130_100, 145_000, 0.99)),
        complete=True,
    )
    metric = SentenceAudioMetrics(
        sentence_index=0,
        rms_db=-14.0,
        rms_z=1.5,
        peak_burst_count=3,
        speech_rate_wps=2.8,
        pause_before_ms=200,
        excitement_score=0.85,
        tags=("high_energy",),
    )
    cfg = resolve_effective_configuration()
    rel_sched = _build_clip_punch_ins(
        (0, 25_000),
        25_000,
        (),
        config=cfg,
        eased_push=True,
        profile="deliverable",
        sentences=(sent,),
        audio_metrics=(metric,),
        clip_in_ms=120_000,
        clip_out_ms=145_000,
        payoff_at_ms=18_000,
        payoff_is_relative=True,
    )
    src_sched = _build_clip_punch_ins(
        (0, 25_000),
        25_000,
        (),
        config=cfg,
        eased_push=True,
        profile="deliverable",
        sentences=(sent,),
        audio_metrics=(metric,),
        clip_in_ms=120_000,
        clip_out_ms=145_000,
        payoff_at_ms=138_000,
        payoff_is_relative=False,
    )
    assert rel_sched == src_sched


def test_remap_source_ms_to_spans_prefers_body_span_over_overlapping_cold_open() -> None:
    s_hook = Sentence(words=(Word("سڵاو", 40_000, 45_000, 0.99),), complete=True)
    s_body = Sentence(words=(Word("کوردستان", 30_000, 50_000, 0.99),), complete=True)
    spans = (
        AssemblySpan(
            span_index=0,
            source_in_ms=40_000,
            source_out_ms=45_000,
            duration_ms=5_000,
            sentences=(s_hook,),
            role="cold_open",
        ),
        AssemblySpan(
            span_index=1,
            source_in_ms=30_000,
            source_out_ms=50_000,
            duration_ms=20_000,
            sentences=(s_body,),
            role="body",
        ),
    )
    assert _remap_source_ms_to_spans(42_000, spans) == 5_000 + 12_000


def test_color_agnostic_banner_detector_does_not_false_positive_on_studio_desk(
    tmp_path: Path,
) -> None:
    # Plain studio desk: warm wall + dark full-bottom desk + centered mic arm & 70px notebook
    frames: list[np.ndarray[Any, Any]] = []
    for _ in range(10):
        frame = np.full((360, 640, 3), (140, 150, 160), dtype=np.uint8)
        frame[260:, :] = (35, 45, 60)
        cv2.line(frame, (260, 275), (360, 310), (180, 180, 180), 3)
        cv2.rectangle(frame, (280, 290), (350, 330), (110, 110, 120), 2)
        frames.append(frame)
    vid = tmp_path / "plain_desk.mp4"
    writer = cv2.VideoWriter(str(vid), cv2.VideoWriter.fourcc(*"mp4v"), 10.0, (640, 360))
    assert writer.isOpened()
    try:
        for fr in frames:
            writer.write(fr)
    finally:
        writer.release()

    regions = detect_protected_visual_regions(
        vid,
        clip_in_ms=0,
        clip_out_ms=1000,
        source_dimensions=(640, 360),
        sample_step_ms=250,
    )
    assert not any(r.kind is ProtectedRegionKind.SOURCE_ON_SCREEN_TEXT for r in regions)


def test_extract_lr_asd_crop_500_fuzz_including_far_oob_boxes() -> None:
    rng = np.random.default_rng(7)
    gray = rng.integers(0, 255, size=(180, 320), dtype=np.uint8)
    cases = [
        FaceDetectionFrame(at_ms=0, track_id=0, cx=400.0, cy=90.0, w=20.0, h=20.0),
        FaceDetectionFrame(at_ms=0, track_id=0, cx=160.0, cy=250.0, w=20.0, h=20.0),
        FaceDetectionFrame(at_ms=0, track_id=0, cx=0.0, cy=0.0, w=15.0, h=15.0),
    ]
    for _ in range(500):
        cases.append(
            FaceDetectionFrame(
                at_ms=0,
                track_id=0,
                cx=float(rng.uniform(0.0, 420.0)),
                cy=float(rng.uniform(0.0, 280.0)),
                w=float(rng.uniform(0.5, 160.0)),
                h=float(rng.uniform(0.5, 160.0)),
            )
        )
    for det in cases:
        cs = 0.40
        bs = max(det.w, det.h) * 0.5
        ref: np.ndarray[Any, Any]
        if bs < 1.0:
            ref = np.zeros((112, 112), dtype=np.float32)
        else:
            bsi = max(2, int(bs * (1.0 + 2.0 * cs)) + 2)
            padded = np.pad(gray, ((bsi, bsi), (bsi, bsi)), mode="constant", constant_values=110)
            my, mx = det.cy + bsi, det.cx + bsi
            y0 = max(0, int(my - bs))
            y1 = max(y0 + 1, min(padded.shape[0], int(my + bs * (1.0 + 2.0 * cs))))
            x0 = max(0, int(mx - bs * (1.0 + cs)))
            x1 = max(x0 + 1, min(padded.shape[1], int(mx + bs * (1.0 + cs))))
            face = padded[y0:y1, x0:x1]
            if face.size == 0:
                ref = np.zeros((112, 112), dtype=np.float32)
            else:
                r224 = cv2.resize(face, (224, 224), interpolation=cv2.INTER_AREA)
                ref = np.asarray(r224[56:168, 56:168], dtype=np.float32)
        got = _extract_lr_asd_crop(gray, det)
        assert np.array_equal(got, ref), f"mismatch on {det}"


def test_rmtree_readonly_safe_never_traverses_or_chmods_nested_ntfs_junction(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside_precious"
    outside.mkdir()
    precious = outside / "do_not_touch.txt"
    precious.write_text("keep-readonly", encoding="utf-8")
    os.chmod(precious, stat.S_IREAD)

    staged = tmp_path / "staged"
    staged.mkdir()
    junction = staged / "sub_junc"
    if os.name == "nt":
        res = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
    else:
        junction.symlink_to(outside, target_is_directory=True)

    try:
        rmtree_readonly_safe(staged)
        assert not staged.exists()
        assert precious.is_file()
        assert not (os.stat(precious).st_mode & stat.S_IWRITE)
    finally:
        os.chmod(precious, stat.S_IWRITE | stat.S_IREAD)
