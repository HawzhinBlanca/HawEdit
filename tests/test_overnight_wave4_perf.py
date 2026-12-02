"""Regression tests for Overnight Wave 4: 2h podcast & tamper-safe Studio performance wins."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from hawedit.measure import measure_clip
from hawedit.studio_artifacts import ArtifactError, open_preview
from hawedit.transcripts import Word
from hawedit.v8 import director as director_mod
from hawedit.v8.asd import FaceDetectionFrame, _extract_lr_asd_crop
from hawedit.v8.director import LocalOmniDirector, OfflineRestrainedDirector, critique_rendered_clip
from hawedit.v8.schema import DirectorScript


def _reference_extract_lr_asd_crop(
    gray: np.ndarray[Any, Any], det: FaceDetectionFrame
) -> np.ndarray[Any, Any]:
    cs = 0.40
    bs = max(det.w, det.h) * 0.5
    if bs < 1.0:
        return np.zeros((112, 112), dtype=np.float32)
    bsi = max(2, int(bs * (1.0 + 2.0 * cs)) + 2)
    padded = np.pad(gray, ((bsi, bsi), (bsi, bsi)), mode="constant", constant_values=110)
    my = det.cy + bsi
    mx = det.cx + bsi
    y0 = max(0, int(my - bs))
    y1 = max(y0 + 1, min(padded.shape[0], int(my + bs * (1.0 + 2.0 * cs))))
    x0 = max(0, int(mx - bs * (1.0 + cs)))
    x1 = max(x0 + 1, min(padded.shape[1], int(mx + bs * (1.0 + cs))))
    r224 = cv2.resize(padded[y0:y1, x0:x1], (224, 224), interpolation=cv2.INTER_AREA)
    return np.asarray(r224[56:168, 56:168], dtype=np.float32)


def test_extract_lr_asd_crop_bit_exact_without_full_frame_pad() -> None:
    rng = np.random.default_rng(42)
    gray = rng.integers(0, 255, size=(360, 640), dtype=np.uint8)
    for det in (
        FaceDetectionFrame(at_ms=0, track_id=0, cx=320.0, cy=180.0, w=80.0, h=90.0),
        FaceDetectionFrame(at_ms=40, track_id=0, cx=12.0, cy=10.0, w=90.0, h=100.0),
        FaceDetectionFrame(at_ms=80, track_id=0, cx=630.0, cy=350.0, w=110.0, h=110.0),
    ):
        got = _extract_lr_asd_crop(gray, det)
        ref = _reference_extract_lr_asd_crop(gray, det)
        assert np.array_equal(got, ref)


def test_critique_rendered_clip_skips_ffmpeg_preview_for_offline_and_text_only_directors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dummy_mp4 = tmp_path / "rendered.mp4"
    dummy_mp4.write_bytes(b"mp4")
    words = (Word("سڵاو", 0, 400, 0.99), Word("کوردستان", 420, 900, 0.99))
    script = DirectorScript(clip_id="clip-1", hook_title_ckb="سڵاو کوردستان")

    def _forbid_preview(*_a: object, **_kw: object) -> Path:
        raise AssertionError("build_critique_preview must not run when director ignores preview")

    monkeypatch.setattr(director_mod, "build_critique_preview", _forbid_preview)

    offline = OfflineRestrainedDirector()
    v1 = critique_rendered_clip(offline, rendered_mp4=dummy_mp4, script=script, words=words)
    assert v1.approved is True

    text_dir = LocalOmniDirector(
        base_url="http://127.0.0.1:1234/v1",
        model_id="qwen-text",
        modality="text",
        transport=lambda *_a: (
            200,
            json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {"approved": True, "score": 9.0, "issues": [], "patch": None}
                                )
                            }
                        }
                    ]
                }
            ),
        ),
    )
    v2 = critique_rendered_clip(text_dir, rendered_mp4=dummy_mp4, script=script, words=words)
    assert v2.approved is True


def test_open_preview_spool_false_hashes_live_bytes_and_catches_same_size_tamper(
    tmp_path: Path,
) -> None:
    fixture = Path("tests/fixtures/kurdish-speech-3cuts.mp4")
    measurement = measure_clip(fixture).to_dict()
    payload = fixture.read_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    jobs_root = tmp_path / "jobs"
    job_dir = jobs_root / "job-head"
    clip_dir = job_dir / "review" / "clip-1"
    clip_dir.mkdir(parents=True)
    mp4 = clip_dir / "clip-1.mp4"
    mp4.write_bytes(payload)
    (clip_dir / "clip-1.measured.json").write_text(json.dumps(measurement), encoding="utf-8")
    (job_dir / "report.json").write_text(
        json.dumps(
            {
                "episode_manifest": {
                    "clips": [{"clip_id": "clip-1", "delivery_dir": "review/clip-1"}]
                }
            }
        ),
        encoding="utf-8",
    )

    with open_preview(jobs_root, "job-head", "clip-1", spool=False) as preview:
        assert preview.size == len(payload)
        assert preview.sha256 == digest
        assert preview.stream.read() == b""

    # Same-size in-place tamper MUST still be refused loudly even with spool=False (Red-Line 1)
    mp4.write_bytes(b"X" * len(payload))
    with (
        pytest.raises(ArtifactError, match="do not match"),
        open_preview(jobs_root, "job-head", "clip-1", spool=False),
    ):
        pass
