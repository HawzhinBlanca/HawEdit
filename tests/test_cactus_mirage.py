"""Tests for HawEdit's zero-VRAM Cactus Mirage vision sidekick (D-424)."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import types
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest
from numpy.typing import NDArray

from hawedit.shot_plan import ProtectedRegionKind
from hawedit.v8.cactus_mirage import (
    CactusMirageError,
    analyze_video_keyframes_with_mirage,
    audit_broll_frame_with_mirage,
    preflight_cactus_mirage,
    tag_local_broll_asset_with_mirage,
    verify_mirage_weights,
)


def _write_test_image(path: Path, width: int = 320, height: int = 180) -> Path:
    img = np.full((height, width, 3), 40, dtype=np.uint8)
    cv2.rectangle(img, (80, 40), (240, 140), (200, 180, 60), -1)
    assert cv2.imwrite(str(path), img)
    return path


def _write_test_video(path: Path, n_frames: int = 12, fps: float = 6.0) -> Path:
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")  # type: ignore[attr-defined]
    writer = cv2.VideoWriter(str(path), fourcc, fps, (320, 180))
    assert writer.isOpened()
    for i in range(n_frames):
        frame = np.full((180, 320, 3), 25 + i * 5, dtype=np.uint8)
        writer.write(frame)
    writer.release()
    return path


class _FakeMirageRunner:
    def __init__(
        self,
        *,
        describe_payload: Mapping[str, Any],
        extract_payload: Mapping[str, Any] | None = None,
    ) -> None:
        self.describe_payload = dict(describe_payload)
        self.extract_payload = dict(extract_payload or {})
        self.calls: list[tuple[str, tuple[int, ...]]] = []

    def describe(self, image: NDArray[np.uint8], **settings: Any) -> Mapping[str, Any]:
        self.calls.append(("describe", tuple(image.shape)))
        return self.describe_payload

    def extract(
        self, image: NDArray[np.uint8], form: Mapping[str, Any], **settings: Any
    ) -> Mapping[str, Any]:
        self.calls.append(("extract", tuple(image.shape)))
        return self.extract_payload


def test_mirage_enforces_telemetry_kill_switch_and_sha256_fail_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    weights = tmp_path / "mirage.cact"
    weights.write_bytes(b"fake-mirage-weights")
    good_sha = hashlib.sha256(b"fake-mirage-weights").hexdigest()

    # 1. Tampered weights fail stop loudly.
    with pytest.raises(CactusMirageError, match="SHA-256 mismatch"):
        verify_mirage_weights(weights, expected_sha256="0" * 64)
    assert verify_mirage_weights(weights, expected_sha256=good_sha) == good_sha

    # 2. Telemetry must be forced OFF before import; if _enabled() returns True, fail stop.
    monkeypatch.delenv("CACTUS_TELEMETRY", raising=False)
    monkeypatch.delenv("DO_NOT_TRACK", raising=False)

    leaky_tel = types.SimpleNamespace(_enabled=lambda: True)
    fake_cactus = types.SimpleNamespace(Mirage=object)

    def _fake_import_leaky(name: str) -> Any:
        assert os.environ.get("CACTUS_TELEMETRY") == "0"
        assert os.environ.get("DO_NOT_TRACK") == "1"
        if name == "cactus":
            return fake_cactus
        if name == "cactus._telemetry":
            return leaky_tel
        raise ImportError(name)

    monkeypatch.setattr(importlib, "import_module", _fake_import_leaky)
    with pytest.raises(CactusMirageError, match="_enabled\\(\\) remained True"):
        preflight_cactus_mirage(weights_path=weights, expected_sha256=good_sha)

    # 3. Clean kill-switch passes preflight and returns verified digest.
    safe_tel = types.SimpleNamespace(_enabled=lambda: False)

    def _fake_import_safe(name: str) -> Any:
        if name == "cactus":
            return fake_cactus
        if name == "cactus._telemetry":
            return safe_tel
        raise ImportError(name)

    monkeypatch.setattr(importlib, "import_module", _fake_import_safe)
    w_out, _l_out, digest = preflight_cactus_mirage(weights_path=weights, expected_sha256=good_sha)
    assert w_out == weights
    assert digest == good_sha


def test_mirage_broll_gate_rejects_watermarks_and_tags_clean_frames(tmp_path: Path) -> None:
    img = _write_test_image(tmp_path / "rocket.png")

    # Watermarked stock image (Mirage native "string" OCR key + [0..1000] bbox) -> rejected.
    wm_runner = _FakeMirageRunner(
        describe_payload={
            "objects": [{"name": "rocket", "bbox": [200, 100, 800, 900], "confidence": 0.92}],
            "text": [{"string": "Shutterstock Preview Only", "bbox": [40, 400, 960, 530]}],
            "events": ["rocket launch"],
        },
    )
    verdict_bad = audit_broll_frame_with_mirage(img, "space rocket launch", runner=wm_runner)
    assert verdict_bad.passed is False
    assert verdict_bad.has_text_clutter is True
    assert "watermark" in verdict_bad.reason.lower()

    # Clean dark-studio AI/stock image -> approved with structured tags.
    clean_runner = _FakeMirageRunner(
        describe_payload={
            "objects": [{"label": "rocket", "bbox": [0.25, 0.1, 0.75, 0.9], "confidence": 0.95}],
            "text": [],
            "events": ["space launch"],
            "summary": "rocket launching into dark starry sky",
        },
        extract_payload={
            "form": {
                "framing_quality": "clean_cinematic",
                "has_watermark_or_ui_clutter": "no",
                "dominant_subject_region": "center",
            }
        },
    )
    verdict_ok = audit_broll_frame_with_mirage(img, "space rocket launch", runner=clean_runner)
    assert verdict_ok.passed is True
    assert verdict_ok.has_text_clutter is False
    assert verdict_ok.subject_match == "yes"
    assert "rocket" in verdict_ok.detected_tags
    assert "space launch" in verdict_ok.detected_tags


def test_mirage_object_obstacles_and_local_broll_visual_matching(tmp_path: Path) -> None:
    vid = _write_test_video(tmp_path / "clip_0042.mp4")
    prov = vid.with_name("clip_0042.mp4.provenance.json")
    prov.write_text(
        json.dumps({"provider": "local_studio", "license_name": "local_studio_commercial"}),
        encoding="utf-8",
    )

    runner = _FakeMirageRunner(
        describe_payload={
            "objects": [
                {"name": "smartphone", "bbox": [200, 200, 500, 700], "confidence": 0.91},
                {"name": "chart", "bbox": [550, 100, 950, 450], "confidence": 0.88},
                {"name": "dish", "bbox": [100, 600, 450, 850], "confidence": 0.86},
                {"name": "table", "bbox": [100, 500, 900, 950], "confidence": 0.94},
                {"name": "chair", "bbox": [600, 480, 900, 980], "confidence": 0.92},
                {"name": "plant", "bbox": [10, 20, 120, 260], "confidence": 0.90},
                {"name": "wall", "bbox": [0, 0, 1000, 1000], "confidence": 0.99},
            ],
            "events": ["holding smartphone near chart"],
            "summary": "presenter holding smartphone next to analytics chart",
        }
    )

    # 1. Local tagging persists mirage_tags into .provenance.json and reuses cache on 2nd call.
    tags_1 = tag_local_broll_asset_with_mirage(vid, runner=runner)
    assert "smartphone" in tags_1
    saved = json.loads(prov.read_text(encoding="utf-8"))
    assert "smartphone" in saved["mirage_tags"]
    calls_after_first = len(runner.calls)
    tags_2 = tag_local_broll_asset_with_mirage(vid, runner=runner)
    assert tags_2 == tags_1
    assert len(runner.calls) == calls_after_first  # served from cached provenance

    # 2. Keyframe scan emits foreground obstacles only (never studio furniture).
    scan = analyze_video_keyframes_with_mirage(
        vid, duration_ms=2_000, sample_step_ms=1_000, runner=runner
    )
    assert scan.frames_scanned >= 1
    assert any(
        r.kind == ProtectedRegionKind.DEMONSTRATION and "smartphone" in r.region_id
        for r in scan.protected_regions
    )
    assert any(r.kind == ProtectedRegionKind.GRAPHIC_OR_CHART for r in scan.protected_regions)
    assert any(
        r.kind == ProtectedRegionKind.TABLE_OBJECT and "dish" in r.region_id
        for r in scan.protected_regions
    )
    for ignored in ("wall", "table", "chair", "plant"):
        assert not any(ignored in r.description.lower() for r in scan.protected_regions)
    assert scan.sv6d_lines and "subject |" in scan.sv6d_lines[0]
