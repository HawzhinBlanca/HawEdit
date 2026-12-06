"""Wave 3 hardening regression suite: Studio web, recovery, uploads, doctor, and V8 CLI."""

from __future__ import annotations

import errno
import http.client
import http.server
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest

import hawedit.studio_private as studio_private
import hawedit.studio_uploads as studio_uploads
import hawedit.web as web
from hawedit.studio_history import read_historical_job, read_history
from hawedit.studio_ui import DASHBOARD_HTML
from hawedit.studio_uploads import UploadStore
from hawedit.studio_youtube import YouTubeImports
from hawedit.transcripts import Word
from hawedit.v8 import __main__ as v8_cli
from hawedit.v8.doctor import DoctorCheck, DoctorReport, format_doctor_report
from hawedit.v8.editorial_polish import EditorialPolishError
from hawedit.v8.omni_http_asr import OmniHttpAsrError
from hawedit.v8.story_editor import StoryEditorError
from hawedit.web import (
    HawEditWebHandler,
    JobInfo,
    JobManager,
    ThreadingTCPServer,
    _finite_number,
    _options_fingerprint,
)
from hawedit.workflow_recovery import (
    PersistentRetryBudget,
    PublicationConflictError,
    VisualWorkflowRecoveryManager,
    WorkflowRecoveryError,
    WorkflowStepStatus,
    publish_visual_package_idempotent,
)
from studio_test_storage import create_private_test_root
from test_web import MockSocket, _handle_request

FIXTURE_VIDEO = Path(__file__).parent / "fixtures" / "kurdish-speech-3cuts.mp4"


def _http_get(
    path: str, *, host: str = "localhost:8080", extra_headers: str = ""
) -> tuple[int, dict[str, str], bytes]:
    raw = f"GET {path} HTTP/1.1\r\nHost: {host}\r\n{extra_headers}\r\n".encode("ascii")
    return _handle_request(raw)


def _http_post(
    path: str, payload: dict[str, Any], *, host: str = "localhost:8080"
) -> tuple[int, dict[str, str], bytes]:
    body = json.dumps(payload).encode("utf-8")
    raw = (
        f"POST {path} HTTP/1.1\r\nHost: {host}\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
    ).encode("ascii") + body
    return _handle_request(raw)


def _write_stored_job(root: Path, job_id: str, **overrides: Any) -> Path:
    doc = JobInfo(
        job_id=job_id,
        source="C:/private/episode.mp4",
        status="completed",
        stage="v8_episode_compile",
        stage_index=6,
        progress_percent=100,
        created_at=100.0,
        updated_at=200.0,
        headline="headline",
        clips=[],
        options={"engine": "v8"},
    ).to_dict()
    doc.update(overrides)
    job_dir = root / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    path = job_dir / "job.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 1. workflow_recovery.py (C1, C2, M1)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("filename", "payload"),
    [
        ("checkpoints_run1.json", "{not valid json"),
        ("checkpoints_run1.json", "[]"),
        ("checkpoints_run1.json", '{"checkpoints": {"a": 1, "a": 2}}'),
        (
            "checkpoints_run1.json",
            json.dumps(
                {
                    "checkpoints": {
                        "ingest_and_transcribe": {
                            "step_name": "story_mapping",
                            "status": "completed",
                            "state_payload": {},
                            "evidence_hashes": {},
                            "timestamp_iso": "2026-12-01T00:00:00+00:00",
                        }
                    }
                }
            ),
        ),
        ("retry_budgets_run1.json", "{corrupt"),
        ("retry_budgets_run1.json", "[]"),
        ("retry_budgets_run1.json", '{"b": {}, "b": {}}'),
        (
            "retry_budgets_run1.json",
            json.dumps(
                {
                    "budget_a": {
                        "budget_id": "budget_b",
                        "max_retries": 3,
                        "used_retries": 0,
                        "exhausted": False,
                    }
                }
            ),
        ),
    ],
)
def test_workflow_recovery_corrupt_state_raises_instead_of_resetting(
    tmp_path: Path, filename: str, payload: str
) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    (work_dir / filename).write_text(payload, encoding="utf-8")

    with pytest.raises(WorkflowRecoveryError):
        VisualWorkflowRecoveryManager(work_dir, run_id="run1")


@pytest.mark.parametrize(
    "bad_record",
    [
        {"budget_id": "b1", "max_retries": True, "used_retries": 0, "exhausted": False},
        {"budget_id": "b1", "max_retries": 3, "used_retries": False, "exhausted": False},
        {"budget_id": "b1", "max_retries": -1, "used_retries": 0, "exhausted": False},
        {"budget_id": "b1", "max_retries": 3, "used_retries": -2, "exhausted": False},
        {"budget_id": "b1", "max_retries": 3, "used_retries": 0, "exhausted": 1},
        {"budget_id": "   ", "max_retries": 3, "used_retries": 0, "exhausted": False},
    ],
)
def test_persistent_retry_budget_rejects_bool_and_negative_values(
    bad_record: dict[str, Any],
) -> None:
    with pytest.raises(ValueError):
        PersistentRetryBudget.from_dict(bad_record)

    valid = PersistentRetryBudget.from_dict(
        {"budget_id": "ok", "max_retries": 2, "used_retries": 1, "exhausted": False}
    )
    assert valid.can_retry() is True


def test_publish_visual_package_idempotent_security_and_conflicts(tmp_path: Path) -> None:
    delivery_dir = tmp_path / "delivery"

    with pytest.raises(ValueError):
        publish_visual_package_idempotent(delivery_dir, "../escape", {"clip.mp4": b"abc"})

    with pytest.raises(ValueError):
        publish_visual_package_idempotent(delivery_dir, "pkg_valid", {"../../evil.txt": b"evil"})

    with pytest.raises(ValueError):
        publish_visual_package_idempotent(delivery_dir, "pkg_valid", {"manifest.json": b"{}"})

    with pytest.raises(ValueError):
        publish_visual_package_idempotent(delivery_dir, "pkg_valid", {"MANIFEST.JSON": b"{}"})

    artifacts = {
        "reel.mp4": b"video-bytes",
        "sub/captions.srt": b"1\n00:00:00,000 --> 00:00:01,000",
    }
    first = publish_visual_package_idempotent(delivery_dir, "pkg_ok", artifacts)
    assert first.already_existed is False

    second = publish_visual_package_idempotent(delivery_dir, "pkg_ok", artifacts)
    assert second.already_existed is True
    assert second.published_files == first.published_files

    # Extra unmanifested file triggers PublicationConflictError.
    dest = Path(first.destination_dir)
    (dest / "stray.bin").write_bytes(b"extra")
    with pytest.raises(PublicationConflictError):
        publish_visual_package_idempotent(delivery_dir, "pkg_ok", artifacts)
    (dest / "stray.bin").unlink()

    # Existing dest_dir without manifest.json triggers PublicationConflictError.
    no_manifest = delivery_dir / "pkg_nomanifest"
    no_manifest.mkdir(parents=True)
    (no_manifest / "reel.mp4").write_bytes(b"video-bytes")
    with pytest.raises(PublicationConflictError):
        publish_visual_package_idempotent(
            delivery_dir, "pkg_nomanifest", {"reel.mp4": b"video-bytes"}
        )


def test_checkpoint_evidence_validation_and_downstream_invalidation(tmp_path: Path) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text('{"x": 1}', encoding="utf-8")

    mgr = VisualWorkflowRecoveryManager(work_dir, run_id="run_m1")

    with pytest.raises(WorkflowRecoveryError, match="does not exist"):
        mgr.save_checkpoint(
            step_name="ingest_and_transcribe",
            status=WorkflowStepStatus.COMPLETED,
            state_payload={},
            evidence_files=[work_dir / "missing.json"],
        )

    with pytest.raises(WorkflowRecoveryError, match="escapes work_dir"):
        mgr.save_checkpoint(
            step_name="ingest_and_transcribe",
            status=WorkflowStepStatus.COMPLETED,
            state_payload={},
            evidence_files=[outside],
        )

    ev1 = work_dir / "transcript.json"
    ev1.write_text('{"ok": true}', encoding="utf-8")
    ev2 = work_dir / "nested" / "sub" / "obs.json"
    ev2.parent.mkdir(parents=True)
    ev2.write_text('{"obs": 1}', encoding="utf-8")
    ev3 = work_dir / "story.json"
    ev3.write_text('{"story": 1}', encoding="utf-8")
    ev4 = work_dir / "shots.json"
    ev4.write_text('{"shots": 1}', encoding="utf-8")

    mgr.save_checkpoint("ingest_and_transcribe", WorkflowStepStatus.COMPLETED, {}, [ev1])
    mgr.save_checkpoint("observation_inventory", WorkflowStepStatus.COMPLETED, {}, [ev2])
    mgr.save_checkpoint("story_mapping", WorkflowStepStatus.COMPLETED, {}, [ev3])
    mgr.save_checkpoint("shot_planning", WorkflowStepStatus.COMPLETED, {}, [ev4])

    saved = json.loads(mgr.checkpoint_path.read_text(encoding="utf-8"))
    records = saved.get("checkpoints", saved)
    obs_hashes = records["observation_inventory"]["evidence_hashes"]
    assert "nested/sub/obs.json" in obs_hashes

    clean_plan = VisualWorkflowRecoveryManager(work_dir, run_id="run_m1").plan_resumption()
    assert clean_plan.completed_steps == (
        "ingest_and_transcribe",
        "observation_inventory",
        "story_mapping",
        "shot_planning",
    )

    # Tamper upstream nested evidence: observation_inventory AND downstream steps must invalidate.
    ev2.write_text('{"obs": "TAMPERED"}', encoding="utf-8")
    tampered_plan = VisualWorkflowRecoveryManager(work_dir, run_id="run_m1").plan_resumption()
    assert tampered_plan.completed_steps == ("ingest_and_transcribe",)
    assert "observation_inventory" in tampered_plan.pending_steps
    assert "story_mapping" in tampered_plan.pending_steps
    assert "shot_planning" in tampered_plan.pending_steps

    # Also verify pending upstream step invalidates completed downstream step.
    work_dir2 = tmp_path / "work2"
    work_dir2.mkdir()
    mgr2 = VisualWorkflowRecoveryManager(work_dir2, run_id="run_m1b")
    ev_down = work_dir2 / "story.json"
    ev_down.write_text('{"s": 1}', encoding="utf-8")
    mgr2.save_checkpoint("story_mapping", WorkflowStepStatus.COMPLETED, {}, [ev_down])
    pending_plan = VisualWorkflowRecoveryManager(work_dir2, run_id="run_m1b").plan_resumption()
    assert pending_plan.completed_steps == ()
    assert "story_mapping" in pending_plan.pending_steps


# ---------------------------------------------------------------------------
# 2. v8/__main__.py (H1, M4b, #38 M4a)
# ---------------------------------------------------------------------------


def test_v8_main_utf8_streams_and_json_isolation_under_cp1252(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_out = io.BytesIO()
    raw_err = io.BytesIO()
    cp_out = io.TextIOWrapper(raw_out, encoding="cp1252")
    cp_err = io.TextIOWrapper(raw_err, encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", cp_out)
    monkeypatch.setattr(sys, "stderr", cp_err)

    class _StubReport:
        ready_for_production = True

        def to_dict(self) -> dict[str, Any]:
            return {
                "ready_for_production": True,
                "note_ckb": "سڵاو کوردستان — تاقیکردنەوە",
            }

    def _noisy_doctor(**_kwargs: Any) -> _StubReport:
        print("NOISY_LIBRARY_BANNER سڵاو")
        return _StubReport()

    monkeypatch.setattr(v8_cli, "run_v8_doctor", _noisy_doctor)

    rc = v8_cli.main(["doctor", "--json"])
    cp_out.flush()
    cp_err.flush()

    assert rc == 0
    assert cp_out.encoding.lower().replace("-", "") == "utf8"
    assert cp_err.encoding.lower().replace("-", "") == "utf8"
    stdout_text = raw_out.getvalue().decode("utf-8")
    stderr_text = raw_err.getvalue().decode("utf-8")
    parsed = json.loads(stdout_text)
    assert parsed["note_ckb"] == "سڵاو کوردستان — تاقیکردنەوە"
    assert "NOISY_LIBRARY_BANNER" not in stdout_text
    assert "NOISY_LIBRARY_BANNER" in stderr_text


def test_v8_pro_preserves_explicit_sub_engine_and_music_mood(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "ep.mp4"
    src.write_bytes(b"fake")
    out_dir = tmp_path / "out"
    captured: list[Any] = []

    class _DummyEpisodeResult:
        def to_dict(self) -> dict[str, Any]:
            return {"ok": True}

    def _fake_compile_episode(**kwargs: Any) -> _DummyEpisodeResult:
        captured.append(kwargs["config"])
        return _DummyEpisodeResult()

    monkeypatch.setattr(v8_cli, "compile_v8_episode", _fake_compile_episode)

    rc_explicit = v8_cli.main(
        [
            "episode",
            str(src),
            "--out-dir",
            str(out_dir),
            "--pro",
            "--sub-engine",
            "libass",
            "--music-mood",
            "none",
        ]
    )
    assert rc_explicit == 0
    assert captured[-1].sub_engine == "libass"
    assert captured[-1].music_mood == "none"

    rc_defaults = v8_cli.main(["episode", str(src), "--out-dir", str(out_dir), "--pro"])
    assert rc_defaults == 0
    assert captured[-1].sub_engine == "hyperframes"
    assert captured[-1].music_mood == "curious"

    # Single-clip path with `--flag=value` syntax.
    transcript = tmp_path / "t.json"
    transcript.write_text("{}", encoding="utf-8")
    clip_configs: list[Any] = []

    class _DummyClipResult:
        clip_id = "c1"
        output_mp4 = out_dir / "c1.mp4"
        script_path = out_dir / "c1.json"
        director_backend = "offline"
        sub_engine = "libass"
        script = types.SimpleNamespace(camera_moves=(), word_repairs=(), hook_title_ckb="")
        subtitles = types.SimpleNamespace(chunk_count=1)
        locked_crops = ()
        critique_revisions = 0
        critique = None
        grill_report = None
        retained_intervals_ms = ((0, 1000),)

    sample_words = (Word(w="سڵاو", start_ms=0, end_ms=500, conf=0.95),)
    monkeypatch.setattr(v8_cli, "load_transcript_words", lambda _p: sample_words)
    monkeypatch.setattr(v8_cli, "parse_sentence_indices", lambda _s: (0,))
    monkeypatch.setattr(
        v8_cli, "select_clip_span_from_sentences", lambda _w, _idx: (0, 500, sample_words)
    )
    monkeypatch.setattr(v8_cli, "segment_sentences", lambda _w: (types.SimpleNamespace(words=_w),))

    def _fake_compile_clip(**kwargs: Any) -> _DummyClipResult:
        clip_configs.append(kwargs["config"])
        return _DummyClipResult()

    monkeypatch.setattr(v8_cli, "compile_v8_clip", _fake_compile_clip)

    rc_clip = v8_cli.main(
        [
            str(src),
            "--transcript",
            str(transcript),
            "--sentences",
            "0",
            "--out-dir",
            str(out_dir),
            "--pro",
            "--sub-engine=libass",
            "--music-mood=none",
        ]
    )
    assert rc_clip == 0
    assert clip_configs[-1].sub_engine == "libass"
    assert clip_configs[-1].music_mood == "none"


@pytest.mark.parametrize(
    "exc_cls",
    [StoryEditorError, OmniHttpAsrError, EditorialPolishError, OSError, ValueError],
)
def test_v8_cli_domain_errors_exit_cleanly_with_code_2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exc_cls: type[Exception],
) -> None:
    src = tmp_path / "ep.mp4"
    src.write_bytes(b"fake")

    def _raise_err(**_kwargs: Any) -> Any:
        raise exc_cls(f"boom-{exc_cls.__name__}")

    monkeypatch.setattr(v8_cli, "compile_v8_episode", _raise_err)

    rc = v8_cli.main(["episode", str(src), "--out-dir", str(tmp_path / "out")])
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.out == ""
    assert f"boom-{exc_cls.__name__}" in captured.err
    assert "hawedit.v8 episode error:" in captured.err


# ---------------------------------------------------------------------------
# 3. v8/doctor.py (#36)
# ---------------------------------------------------------------------------


def test_doctor_summary_counts_include_vram_and_wsl_receipt_without_mutating_core_counts() -> None:
    core_names = (
        "gpu_nvenc",
        "ffmpeg_rtl",
        "skia_harfbuzz",
        "wsl_asr",
        "gemini_director",
        "local_omni_director",
        "disk_space",
    )
    checks = tuple(
        DoctorCheck(name=name, status="ok", summary="healthy", elapsed_ms=1.0)
        for name in core_names
    )
    vram_warn = DoctorCheck(
        name="vram_headroom",
        status="warn",
        summary="low free VRAM headroom",
        elapsed_ms=2.0,
    )
    receipt_warn = DoctorCheck(
        name="wsl_asr_receipt",
        status="warn",
        summary="WSL ASR receipt missing",
        elapsed_ms=3.0,
    )
    report = DoctorReport(
        checks=checks,
        ready_for_production=True,
        elapsed_ms=10.0,
        gpu_note="RTX 3090 Ti",
        vram_headroom=vram_warn,
        wsl_asr_receipt=receipt_warn,
    )

    assert report.summary_counts() == {"ok": 7, "warn": 2, "fail": 0}
    payload = report.to_dict()
    assert payload["counts"] == {"ok": 7, "warn": 0, "fail": 0}
    assert payload["summary_counts"] == {"ok": 7, "warn": 2, "fail": 0}

    formatted = format_doctor_report(report)
    assert "[WARN] vram_headroom" in formatted
    assert "[WARN] wsl_asr_receipt" in formatted
    assert "Summary: 7 ok, 2 warn, 0 fail | ready_for_production=True" in formatted


# ---------------------------------------------------------------------------
# 4. studio_youtube.py (M4a)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_json", ["null", "[]", "123", '"scalar"'])
def test_youtube_corrupt_non_dict_receipt_is_unlinked_cleanly(
    tmp_path: Path, bad_json: str
) -> None:
    private_root = create_private_test_root(tmp_path)
    store = UploadStore(private_root / "uploads")
    receipts = store.root / "youtube-imports"
    receipts.mkdir(parents=True)
    receipt = receipts / "RO1PmSoqmCM.json"
    receipt.write_text(bad_json, encoding="utf-8")

    result = YouTubeImports().request(store, "https://youtu.be/RO1PmSoqmCM", start=False)
    assert result == {"state": "interrupted"}
    assert not receipt.exists()


# ---------------------------------------------------------------------------
# 5. studio_uploads.py (H2, H5)
# ---------------------------------------------------------------------------


def test_upload_receive_enospc_reclaims_staging_before_failed_write_and_preserves_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    private_root = create_private_test_root(tmp_path)
    store = UploadStore(private_root / "uploads")
    ticket = store.begin("clip.mp4", 4096)
    upload_id = str(ticket["upload_id"])
    staging_dir = store.root / "incoming" / upload_id

    class _EnospcStream:
        def __init__(self) -> None:
            self.calls = 0

        def read(self, size: int = -1) -> bytes:
            self.calls += 1
            if self.calls == 1:
                return b"x" * min(1024, size if size > 0 else 1024)
            raise OSError(errno.ENOSPC, "Primary ENOSPC during stream write")

    orig_write = store._write
    staging_exists_on_failed_write: list[bool] = []

    def _spy_write(record: dict[str, Any]) -> None:
        if record.get("state") == "failed":
            staging_exists_on_failed_write.append(staging_dir.exists())
            raise OSError(errno.ENOSPC, "Secondary ENOSPC writing failed ticket")
        orig_write(record)

    monkeypatch.setattr(store, "_write", _spy_write)

    with pytest.raises(OSError, match="Primary ENOSPC during stream write") as exc_info:
        store.receive(upload_id, _EnospcStream(), 4096)

    assert exc_info.value.errno == errno.ENOSPC
    assert staging_exists_on_failed_write == [False]
    assert not staging_dir.exists()


def test_upload_prune_expired_receiving_tickets_removes_orphans_and_keeps_active(
    tmp_path: Path,
) -> None:
    private_root = create_private_test_root(tmp_path)
    store = UploadStore(private_root / "uploads")
    expired_id = str(store.begin("expired.mp4", 128)["upload_id"])
    active_id = str(store.begin("active.mp4", 128)["upload_id"])
    old_ts = time.time() - 7200.0

    for uid in (expired_id, active_id):
        rec = store._record(uid)
        rec["state"] = "receiving"
        rec["expires_at"] = old_ts
        store._write(rec)
        stage = store._containers["incoming"].child(uid, create=True, exclusive=True)
        with stage.open_new_file("source.mp4") as fh:
            fh.write(b"partial-bytes")

    store._active.add(active_id)
    try:
        removed = store.prune_expired_tickets(max_age_s=60.0)
    finally:
        store._active.discard(active_id)

    assert removed == 1
    assert not (store.root / "tickets" / f"{expired_id}.json").exists()
    assert not (store.root / "incoming" / expired_id).exists()
    assert (store.root / "tickets" / f"{active_id}.json").exists()
    assert (store.root / "incoming" / active_id / "source.mp4").exists()


def test_upload_probe_uses_utf8_encoding_and_replace_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"")
    fake_media = tmp_path / "کوردی.mp4"
    fake_media.write_bytes(b"mp4")
    seen_kwargs: list[dict[str, Any]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_kwargs.append(dict(kwargs))
        if len(seen_kwargs) == 1:
            stdout = json.dumps(
                {
                    "streams": [
                        {"codec_type": "video", "width": 1080, "height": 1920, "duration": "12.5"}
                    ],
                    "format": {
                        "format_name": "mov,mp4,m4a,3gp,3g2,mj2",
                        "duration": "12.5",
                    },
                }
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
        framehash_out = f"0, 0, 0, 1, 1024, {'a' * 64}\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=framehash_out, stderr="")

    monkeypatch.setattr(studio_uploads, "find_ffmpeg", lambda: fake_ffmpeg)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    probed = studio_uploads._probe(fake_media)
    assert probed == {"duration_ms": 12500, "width": 1080, "height": 1920}
    assert len(seen_kwargs) == 2
    for kwargs in seen_kwargs:
        assert kwargs.get("text") is True
        assert kwargs.get("encoding") == "utf-8"
        assert kwargs.get("errors") == "replace"


# ---------------------------------------------------------------------------
# 6. studio_history.py & studio_private.py (H8, OverflowError, PermissionError)
# ---------------------------------------------------------------------------


def test_read_history_preserves_v8_verified_parity_with_detail_view(tmp_path: Path) -> None:
    jobs_root = tmp_path / "jobs"

    verified_rec = _write_stored_job(jobs_root, "v8-verified-job")
    (verified_rec.parent / "report.json").write_text(
        json.dumps(
            {
                "engine": "v8",
                "episode_manifest": {
                    "clips": [
                        {"clip_id": "clip-01", "delivery_dir": "clip-01", "title_ckb": "سڵاو"}
                    ]
                },
                "v8_episode": {
                    "clip_meta": {
                        "clip-01": {
                            "duration_s": 42.5,
                            "sha256": "a" * 64,
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    unverified_rec = _write_stored_job(jobs_root, "v8-unverified-job")
    (unverified_rec.parent / "report.json").write_text(
        json.dumps(
            {
                "engine": "v8",
                "episode_manifest": {
                    "clips": [
                        {"clip_id": "clip-02", "delivery_dir": "clip-02", "title_ckb": "سڵاو"}
                    ]
                },
                "v8_episode": {
                    "clip_meta": {
                        "clip-02": {
                            "duration_s": 0.0,
                            "sha256": "",
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    detail_ok = read_historical_job(jobs_root, "v8-verified-job", include_candidates=True)
    detail_bad = read_historical_job(jobs_root, "v8-unverified-job", include_candidates=True)
    listed = {item["job_id"]: item for item in read_history(jobs_root)["jobs"]}

    assert detail_ok["v8_verified"] is True
    assert listed["v8-verified-job"]["v8_verified"] is True
    assert listed["v8-verified-job"]["clips"] == []

    assert detail_bad["v8_verified"] is False
    assert listed["v8-unverified-job"]["v8_verified"] is False


def test_studio_history_huge_integer_json_does_not_crash_with_overflow_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs_root = tmp_path / "jobs"
    rec = _write_stored_job(jobs_root, "v8-huge-int-job")
    huge = 10**400
    (rec.parent / "report.json").write_text(
        json.dumps(
            {
                "engine": "v8",
                "episode_manifest": {
                    "clips": [{"clip_id": "clip-huge", "delivery_dir": "clip-huge"}]
                },
                "v8_episode": {
                    "clip_meta": {
                        "clip-huge": {
                            "duration_s": huge,
                            "face_share": huge,
                            "loudness_lufs": huge,
                            "true_peak_dbtp": huge,
                            "sha256": "b" * 64,
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    detail = read_historical_job(jobs_root, "v8-huge-int-job", include_candidates=True)
    assert detail["v8_verified"] is False
    assert detail["clips"][0]["duration_s"] is None
    assert "face_share" not in detail["clips"][0]
    assert "loudness_lufs" not in detail["clips"][0]
    assert "true_peak_dbtp" not in detail["clips"][0]

    monkeypatch.setattr(web, "JOB_MANAGER", JobManager(jobs_root))
    status, _headers, body = _http_get("/api/history")
    assert status == 200
    payload = json.loads(body.decode("utf-8"))
    assert payload["available"] is True
    assert payload["jobs"][0]["job_id"] == "v8-huge-int-job"
    assert payload["jobs"][0]["v8_verified"] is False


def test_write_text_atomic_retries_transient_permission_error_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    private_root = create_private_test_root(tmp_path)
    target = private_root / "meta.json"
    orig_replace = Path.replace
    attempts = 0
    sleeps: list[float] = []

    def _flaky_replace(self: Path, dest: Path) -> Path:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise PermissionError("transient Windows lock")
        return orig_replace(self, dest)

    if os.name != "nt":
        os_proxy = types.SimpleNamespace(**vars(os))
        os_proxy.name = "nt"
        monkeypatch.setattr(studio_private, "os", os_proxy)
        monkeypatch.setattr(
            studio_private,
            "assert_private_windows_path",
            lambda *_args, **_kwargs: None,
        )
        # Linux stat_result has no st_birthtime_ns and falls back to st_ctime_ns when os.name=="nt".
        monkeypatch.setattr(
            studio_private,
            "_identity",
            lambda info: (info.st_dev, info.st_ino, 0),
        )
    monkeypatch.setattr(time, "sleep", sleeps.append)
    monkeypatch.setattr(Path, "replace", _flaky_replace)

    studio_private.write_text_atomic(target, '{"ok": true}')
    assert target.read_text(encoding="utf-8") == '{"ok": true}'
    assert attempts == 3
    assert len(sleeps) == 2


# ---------------------------------------------------------------------------
# 7. web.py (C3, H3, H4, H6, H7, H8, M2)
# ---------------------------------------------------------------------------


def test_threading_tcp_server_windows_exclusive_bind_and_rebind() -> None:
    assert ThreadingTCPServer.allow_reuse_address is (os.name != "nt")

    srv1 = ThreadingTCPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
    try:
        port = int(srv1.server_address[1])
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            assert srv1.socket.getsockopt(socket.SOL_SOCKET, int(exclusive)) != 0
        with pytest.raises(OSError):
            srv_dup = ThreadingTCPServer(("127.0.0.1", port), http.server.BaseHTTPRequestHandler)
            srv_dup.server_close()
    finally:
        srv1.server_close()

    # Rebind immediately after close succeeds.
    srv2 = ThreadingTCPServer(("127.0.0.1", port), http.server.BaseHTTPRequestHandler)
    try:
        assert int(srv2.server_address[1]) == port
    finally:
        srv2.server_close()


def test_submit_job_rollback_and_worker_system_exit_never_deadlock_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "video.mp4"
    src.write_bytes(b"fake-media")
    mgr = JobManager(tmp_path / "jobs")

    # (a) Snapshot persist failure rolls back in-memory state cleanly.
    orig_persist = mgr._persist_job_snapshot
    monkeypatch.setattr(
        mgr,
        "_persist_job_snapshot",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("full")),
    )
    with pytest.raises(OSError, match="full"):
        mgr.submit_job(str(src), max_active=1, start_worker=False)
    assert mgr.active_queue_depth() == 0
    assert mgr.get_all_jobs() == []
    monkeypatch.setattr(mgr, "_persist_job_snapshot", orig_persist)

    # (b) Thread-start failure marks job failed so active slot is not leaked.
    monkeypatch.setattr(
        mgr,
        "_start_worker",
        lambda _job_id: (_ for _ in ()).throw(RuntimeError("thread start denied")),
    )
    with pytest.raises(RuntimeError, match="thread start denied"):
        mgr.submit_job(str(src), max_active=1, start_worker=True)
    assert mgr.active_queue_depth() == 0

    # (c) Worker SystemExit / pre-stage fault transitions to failed without deadlocking queue.
    job = mgr.submit_job(str(src), max_active=1, start_worker=False)
    assert mgr.active_queue_depth() == 1

    import hawedit.ingest as ingest_mod

    monkeypatch.setattr(
        ingest_mod,
        "probe_duration_ms",
        lambda _p: (_ for _ in ()).throw(SystemExit(2)),
    )
    mgr.run_job_sync(str(job["job_id"]))

    after = mgr.get_job(str(job["job_id"]))
    assert after is not None
    assert after["status"] == "failed"
    assert mgr.active_queue_depth() == 0

    # Slot is free for the next submission.
    next_job = mgr.submit_job(str(src), max_active=1, start_worker=False)
    assert next_job["status"] == "queued"


def test_web_probe_duration_ms_rejects_non_positive_and_allow_nan_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hawedit.ingest as ingest_mod

    src = tmp_path / "broken.mp4"
    src.write_bytes(b"not-a-valid-stream")

    # Poison cv2 so any regression back to cv2.VideoCapture fails loudly.
    poison_cv2 = types.ModuleType("cv2")
    poison_cv2.VideoCapture = lambda *_a, **_k: (_ for _ in ()).throw(  # type: ignore[attr-defined]
        AssertionError("cv2.VideoCapture must not be called")
    )
    monkeypatch.setitem(sys.modules, "cv2", poison_cv2)
    monkeypatch.setattr(ingest_mod, "probe_duration_ms", lambda _p: 0)

    mgr = JobManager(tmp_path / "jobs")
    job = mgr.submit_job(str(src), start_worker=False)
    mgr.run_job_sync(str(job["job_id"]))
    done = mgr.get_job(str(job["job_id"]))
    assert done is not None
    assert done["status"] == "failed"
    assert "non-positive probed duration" in str(done["error"])

    # Non-finite guards & allow_nan=False.
    assert _finite_number(float("nan")) == 0.0
    assert _finite_number(float("inf")) == 0.0
    assert _finite_number(True) == 0.0
    with pytest.raises(ValueError):
        _options_fingerprint({"bad": float("nan")})

    dummy_handler = object.__new__(HawEditWebHandler)
    with pytest.raises(ValueError):
        dummy_handler._json_reply(200, {"bad": float("nan")})


def test_post_header_connection_aborted_does_not_emit_503_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs_root = tmp_path / "jobs"
    job_id = "job-abort-test"
    clip_dir = jobs_root / job_id / "clips"
    clip_dir.mkdir(parents=True)
    video = clip_dir / "reel.v8.mp4"
    video.write_bytes(b"0123456789" * 64)

    monkeypatch.setattr(web, "JOB_MANAGER", JobManager(jobs_root))

    class _AbortAfterHeadersWriter(io.BytesIO):
        def __init__(self) -> None:
            super().__init__()
            self._saw_header_end = False

        def write(self, b: Any) -> int:
            raw = bytes(b)
            if self._saw_header_end:
                raise ConnectionAbortedError("WinError 10053 software caused connection abort")
            written = super().write(raw)
            if b"\r\n\r\n" in self.getvalue():
                self._saw_header_end = True
            return written

    handler = object.__new__(HawEditWebHandler)
    handler.command = "GET"
    handler.request_version = "HTTP/1.1"
    handler.requestline = "GET /api/jobs/job-abort-test/clips/c1/preview HTTP/1.1"
    handler.client_address = ("127.0.0.1", 55555)
    handler.headers = http.client.HTTPMessage()
    handler.connection = MockSocket(b"")
    writer = _AbortAfterHeadersWriter()
    handler.wfile = writer
    handler.close_connection = False
    handler._headers_sent = False

    reply_calls: list[tuple[int, Any]] = []
    monkeypatch.setattr(
        handler, "_json_reply", lambda status, payload: reply_calls.append((status, payload))
    )
    monkeypatch.setattr(handler, "log_message", lambda *_args: None)

    handler._stream_safe_v8_artifact(job_id, ("clips", "reel.v8.mp4"), as_preview=True)

    assert handler._headers_sent is True
    assert handler.close_connection is True
    assert reply_calls == []
    raw_out = writer.getvalue()
    assert raw_out.startswith(b"HTTP/1.0 200 OK")
    assert b"503" not in raw_out
    assert b"application/json" not in raw_out


def test_get_live_job_emits_truthful_v8_verified(tmp_path: Path) -> None:
    mgr = JobManager(tmp_path / "jobs")
    src = tmp_path / "ep.mp4"
    src.write_bytes(b"fake")

    v8_job = mgr.submit_job(str(src), options={"engine": "v8"}, start_worker=False)
    v8_id = str(v8_job["job_id"])
    live = mgr.get_live_job(v8_id)
    assert live is not None and live["v8_verified"] is False

    # Completed V8 with an unverified clip -> False.
    with mgr._lock:
        mgr._jobs[v8_id].status = "completed"
        mgr._jobs[v8_id].clips = [
            {"clip_id": "c1", "preview_verified": True},
            {"clip_id": "c2", "preview_verified": False},
        ]
    live = mgr.get_live_job(v8_id)
    assert live is not None and live["v8_verified"] is False

    # Completed V8 with all clips verified -> True.
    with mgr._lock:
        mgr._jobs[v8_id].clips = [
            {"clip_id": "c1", "preview_verified": True},
            {"clip_id": "c2", "preview_verified": True},
        ]
    live = mgr.get_live_job(v8_id)
    assert live is not None and live["v8_verified"] is True

    # Completed legacy job -> False even if clips claim preview_verified.
    legacy_job = mgr.submit_job(str(src), options={"engine": "legacy"}, start_worker=False)
    legacy_id = str(legacy_job["job_id"])
    with mgr._lock:
        mgr._jobs[legacy_id].status = "completed"
        mgr._jobs[legacy_id].clips = [{"clip_id": "c1", "preview_verified": True}]
    live_legacy = mgr.get_live_job(legacy_id)
    assert live_legacy is not None and live_legacy["v8_verified"] is False


def test_client_token_conflict_returns_409_and_identical_retry_returns_202(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    private_root = create_private_test_root(tmp_path)
    store = UploadStore(private_root / "uploads")
    media_bytes = FIXTURE_VIDEO.read_bytes()
    ticket = store.begin("episode.mp4", len(media_bytes))
    source = store.receive(str(ticket["upload_id"]), io.BytesIO(media_bytes), len(media_bytes))
    source_id = str(source["source_id"])

    mgr = JobManager(private_root / "jobs")
    monkeypatch.setattr(mgr, "_start_worker", lambda _job_id: None)
    monkeypatch.setattr(web, "JOB_MANAGER", mgr)
    monkeypatch.setattr(web, "_upload_store", lambda: store)
    monkeypatch.setenv("HAWEDIT_PROTECTED_STUDIO", "0")

    base_payload: dict[str, Any] = {
        "schema": 1,
        "source_id": source_id,
        "client_token": "wave3-idempotency-token-01",
        "options": {
            "engine": "v8",
            "director": "offline",
            "sub_engine": "skia",
            "max_clips": 2,
            "use_omni_asr": False,
        },
    }

    st1, _h1, b1 = _http_post("/api/repurpose", base_payload)
    assert st1 == 202
    first_job_id = json.loads(b1.decode("utf-8"))["job_id"]

    # Identical retry returns 202 with same job_id.
    st2, _h2, b2 = _http_post("/api/repurpose", base_payload)
    assert st2 == 202
    assert json.loads(b2.decode("utf-8"))["job_id"] == first_job_id

    # Same client_token with mismatched options returns 409 client_token_conflict.
    mismatched = json.loads(json.dumps(base_payload))
    mismatched["options"]["max_clips"] = 3
    st3, _h3, b3 = _http_post("/api/repurpose", mismatched)
    assert st3 == 409
    err_body = json.loads(b3.decode("utf-8"))
    assert err_body["code"] == "client_token_conflict"


def test_persist_seq_skips_stale_out_of_order_snapshot_writes(tmp_path: Path) -> None:
    mgr = JobManager(tmp_path / "jobs")
    src = tmp_path / "ep.mp4"
    src.write_bytes(b"fake")

    job_dict = mgr.submit_job(str(src), start_worker=False)
    job_id = str(job_dict["job_id"])

    with mgr._lock:
        job = mgr._jobs[job_id]
        job.status = "running"
        stale_snap = mgr._snapshot_job_locked(job)
        job.status = "completed"
        fresh_snap = mgr._snapshot_job_locked(job)

    assert stale_snap[2] < fresh_snap[2]
    mgr._persist_job_snapshot(*fresh_snap)
    mgr._persist_job_snapshot(*stale_snap)

    on_disk = json.loads((tmp_path / "jobs" / job_id / "job.json").read_text(encoding="utf-8"))
    assert on_disk["status"] == "completed"


def test_serve_job_events_honors_last_event_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = JobManager(tmp_path / "jobs")
    src = tmp_path / "ep.mp4"
    src.write_bytes(b"fake")

    job_dict = mgr.submit_job(str(src), start_worker=False)
    job_id = str(job_dict["job_id"])
    with mgr._lock:
        mgr._append_event_locked(job_id, "stage", {"job_id": job_id, "stage": "ingest"})
        mgr._jobs[job_id].status = "completed"
        mgr._append_event_locked(job_id, "completed", {"job_id": job_id, "status": "completed"})

    monkeypatch.setattr(web, "JOB_MANAGER", mgr)
    status, headers, body = _http_get(
        f"/api/jobs/{job_id}/events", extra_headers="Last-Event-ID: 2\r\n"
    )
    text = body.decode("utf-8")
    assert status == 200
    assert "text/event-stream" in headers.get("content-type", "")
    assert "id: 1\n" not in text
    assert "id: 2\n" not in text
    assert "id: 3\n" in text
    assert "event: completed\n" in text


# ---------------------------------------------------------------------------
# 8. studio_ui.py (H7, H8, M3)
# ---------------------------------------------------------------------------


def test_studio_ui_wave3_js_syntax_and_contracts(tmp_path: Path) -> None:
    scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", DASHBOARD_HTML, flags=re.DOTALL)
    assert len(scripts) == 1
    js = scripts[0]

    # Validate JS syntax with node --check whenever node is installed.
    node_bin = shutil.which("node")
    if node_bin is not None:
        js_file = tmp_path / "studio_ui.js"
        js_file.write_text(js, encoding="utf-8")
        proc = subprocess.run(
            [node_bin, "--check", str(js_file)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        assert proc.returncode == 0, f"node --check failed: {proc.stderr}"

    # M3: showSource() clears state.ticket and saved 'upload' immediately after saving source.
    show_source_match = re.search(
        r"function showSource\(source\)\s*\{(?P<body>.*?)function transfer\(",
        js,
        flags=re.DOTALL,
    )
    assert show_source_match is not None
    show_source_body = show_source_match.group("body")
    assert "save('source', source)" in show_source_body
    assert "state.ticket = null;" in show_source_body
    assert "save('upload', null);" in show_source_body
    assert show_source_body.index("save('source', source)") < show_source_body.index(
        "state.ticket = null;"
    )

    # H7: connectJobEvents() handles interrupted/cancelled/unverified-historical + CLOSED onerror.
    connect_match = re.search(
        r"function connectJobEvents\([^)]*\)\s*\{(?P<body>.*?)function clearJob",
        js,
        flags=re.DOTALL,
    )
    assert connect_match is not None
    connect_body = connect_match.group("body")
    assert "source.addEventListener('interrupted', onTerminal)" in connect_body
    assert "source.addEventListener('cancelled', onTerminal)" in connect_body
    assert "source.addEventListener('unverified-historical', onTerminal)" in connect_body
    assert "source.readyState === EventSource.CLOSED" in connect_body
    assert "source.close()" in connect_body

    # H8: selectJob() never renders "Verified publication" when publication_verified !== true.
    select_match = re.search(
        r"async function selectJob\(jobId\)\s*\{(?P<body>.*?)const clips = Array\.isArray",
        js,
        flags=re.DOTALL,
    )
    assert select_match is not None
    select_body = select_match.group("body")
    assert "if (job.status === 'completed' && job.publication_verified !== true)" in select_body
    assert "if (job.historical && job.status === 'completed'" not in select_body

    # M3: #applyProBtn warns honestly when HyperFrames or Local Omni is unavailable.
    pro_match = re.search(
        r"\$\('applyProBtn'\)\.addEventListener\('click',\s*\(\)\s*=>\s*\{(?P<body>.*?)\}\);",
        js,
        flags=re.DOTALL,
    )
    assert pro_match is not None
    pro_body = pro_match.group("body")
    assert "if (state.hyperframesReady)" in pro_body
    assert "HyperFrames" in pro_body and "Skia" in pro_body
    assert "if (state.localOmniReady)" in pro_body
    assert "Local Omni" in pro_body
    assert "hintEl.className = warnings.length ? 'warning' : 'muted'" in pro_body
