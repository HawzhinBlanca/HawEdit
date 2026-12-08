"""Regression tests for all 20 Round-4 Ponytail audit fixes (D-407)."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hawedit import (
    atomic_fs,
    boundary,
    bounded_audit_io,
    caption_polish,
    captions,
    checkpoint,
    durable_workflow,
    ingest,
    native_io,
    pipeline,
    proposals,
    studio_artifacts,
    studio_billing,
    studio_generation,
    studio_history,
    studio_queue,
    studio_ui,
    web,
    windows_security,
    workflow_control,
)
from hawedit.clip import DiscoveryPath, Provenance, Qc
from hawedit.gemini import API_ROOT
from hawedit.judge import KURDISH_EDITORIAL_JUDGE, JudgeVerdict
from hawedit.learning import ReasonCode
from hawedit.reframe import FocusPoint
from hawedit.sentences import Sentence
from hawedit.studio_submissions import StudioStorageError
from hawedit.transcripts import AsrProvenance, RawTranscript, Word
from hawedit.v8 import broll, compiler, episode, retention_loop, visual_aware, youtube
from hawedit.v8.story_editor import VisualCue
from hawedit.windows_security import create_private_directory

FIXTURE_MP4 = Path(__file__).resolve().parent / "fixtures" / "kurdish-speech-3cuts.mp4"


def _make_private_dir(path: Path) -> Path:
    if os.name == "nt":
        create_private_directory(path)
    else:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


# --- #1: Studio Web V8 defaults enable_local_vlm=False and accepts opt-in ---------------------


def test_fix01_studio_web_v8_defaults_local_vlm_off_and_accepts_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_id = "a" * 32
    base_payload: dict[str, Any] = {
        "schema": 1,
        "source_id": src_id,
        "client_token": "tok-round4-fix01-0001",
        "options": {"engine": "v8", "director": "offline"},
    }
    _, _, parsed_default = web._parse_v8_repurpose_payload(base_payload)
    cfg_default = web._build_v8_episode_config(episode.V8EpisodeConfig, parsed_default)
    assert cfg_default.enable_local_vlm is False

    opt_in_payload = {
        **base_payload,
        "options": {"engine": "v8", "director": "offline", "enable_local_vlm": True},
    }
    _, _, parsed_opt_in = web._parse_v8_repurpose_payload(opt_in_payload)
    cfg_opt_in = web._build_v8_episode_config(episode.V8EpisodeConfig, parsed_opt_in)
    assert cfg_opt_in.enable_local_vlm is True

    bad_payload = {
        **base_payload,
        "options": {"engine": "v8", "enable_local_vlm": "yes"},
    }
    with pytest.raises(ValueError, match="enable_local_vlm"):
        web._parse_v8_repurpose_payload(bad_payload)

    # Studio Web default config must NOT trip local VLM preflight on a host without 4B checkpoints.
    monkeypatch.setattr(
        episode,
        "preflight_local_video_awareness",
        lambda **_kw: (_ for _ in ()).throw(AssertionError("preflight should not run")),
    )
    transcript = tmp_path / "t.json"
    transcript.write_text('{"words": []}', encoding="utf-8")
    with pytest.raises(compiler.V8CompileError, match="zero words"):
        episode.compile_v8_episode(
            FIXTURE_MP4,
            tmp_path / "ep_out",
            transcript_path=transcript,
            use_omni_asr=False,
            config=replace(cfg_default, enable_asd=False),
        )


# --- #2: Multi-span --assemble aligns clocks and SourceTimeMapping ----------------------------


def test_fix02_multispan_assemble_aligns_clocks_and_time_mapping(tmp_path: Path) -> None:
    if captions.find_ffmpeg() is None:
        pytest.skip("no ffmpeg")
    source_sha = hashlib.sha256(FIXTURE_MP4.read_bytes()).hexdigest()
    words = (
        Word("بەخێربێن", 100, 350, 0.9),
        Word("بۆ", 360, 520, 0.9),
        Word("پۆدکاستەکە.", 530, 800, 0.9),
        Word("ناوەڕاست", 900, 1_100, 0.9),
        Word("لێرە", 1_110, 1_250, 0.9),
        Word("بوو.", 1_260, 1_450, 0.9),
        Word("ئەمەش", 1_600, 1_820, 0.9),
        Word("کۆتایی", 1_830, 2_050, 0.9),
        Word("چیرۆکەکەیە.", 2_060, 2_300, 0.9),
    )
    raw = RawTranscript(
        media_id="asm-r4",
        media_sha256=source_sha,
        text_ckb=" ".join(w.w for w in words),
        words=words,
        asr=AsrProvenance(
            canonical="omniASR_LLM_7B_v2",
            aligner="ctc_viterbi",
        ),
    )
    tracked_windows: list[tuple[int, int]] = []

    class _Tracker:
        def track(
            self,
            source: Path,
            in_ms: int,
            out_ms: int,
            shot_cuts_ms: Sequence[int] = (),
        ) -> tuple[FocusPoint, ...]:
            _ = (source, shot_cuts_ms)
            tracked_windows.append((in_ms, out_ms))
            return (FocusPoint(at_ms=in_ms, center_x=320, center_y=200, face_height=120),)

    # Sentences 0 (100..800 ms) and 2 (1600..2300 ms) are non-contiguous -> total 1400 ms.
    verdict = JudgeVerdict(
        candidate_id="asm-r4-0-2",
        hook_score=0.9,
        self_contained=True,
        payoff_at_ms=1_200,
        meaning_fidelity=0.95,
        misleading_edit_risk=0.05,
        cultural_landing=0.9,
        narrative_role="payoff",
        title_ckb="چیرۆکی سەرنجڕاکێش",
        description_ckb="بڕگەیەکی کۆکراوە",
        hashtags_ckb=("#کوردی",),
        judge=KURDISH_EDITORIAL_JUDGE,
        clip_in_ms=0,
        clip_out_ms=1_400,
    )
    run = pipeline.run_pipeline(
        FIXTURE_MP4,
        tmp_path / "work",
        media_id="asm-r4",
        transcript=raw,
        select_sentences=(0, 2),
        assemble=True,
        silence_threshold_ms=250,
        subject_tracker=_Tracker(),
        min_face_share=0.0,
        verdict=verdict,
        qc=Qc(
            auto_pass=True,
            flags=(),
            human_reviewed=True,
            reviewed_by="tester",
            reviewed_at="2026-12-02T00:00:00Z",
            reviewed_sha256="a" * 64,
        ),
    )
    assert isinstance(run.boundary, boundary.Boundary), f"unexpected boundary: {run.boundary}"
    assert run.boundary.final_in_ms == 0
    assert run.boundary.final_out_ms == 1_400
    assert tracked_windows == [(100, 800), (1_600, 2_300)]
    assert run.clip is not None
    assert run.render is not None and not isinstance(run.render, pipeline.StageSkipped), run.render
    assert Path(run.render.path).is_file()


# --- #3: Sorani Kurdish ZWNJ (U+200C) and --polish-captions pass glyph check ------------------


def test_fix03_kurdish_zwnj_and_polish_captions_pass_glyph_verification() -> None:
    s = Sentence(
        words=(
            Word("ئۆپنەی", 0, 300, 0.9),
            Word("ئای", 310, 600, 0.9),
            Word("چات", 610, 900, 0.9),
            Word("جیبی", 910, 1200, 0.9),
            Word("تی", 1210, 1500, 0.9),
        ),
        complete=True,
    )
    polished = caption_polish.polish_clip_sentences((s,)).sentences
    assert "\u200c" in polished[0].text
    ass = captions.build_ass(
        polished,
        style=captions.CaptionStyle.WORD_HIGHLIGHT,
        clip_in_ms=0,
        clip_duration_ms=1_600,
    )
    captions.verify_caption_glyphs(ass)

    bad_ass = "Dialogue: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,سڵاو 🚀\n"
    with pytest.raises(captions.CaptionVerificationError, match="U\\+1F680"):
        captions.verify_caption_glyphs(bad_ass)


# --- #4: Elevated Windows Administrator TokenOwner accepted for new files ---------------------


def test_fix04_windows_admin_token_owner_accepted_only_when_elevated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_sid = "S-1-5-21-1000"
    admin_sid = windows_security._ADMINISTRATORS_SID
    other_sid = "S-1-5-21-9999"
    allowed_ace_sids = [user_sid, windows_security._SYSTEM_SID, admin_sid]

    class _FakeAce:
        def __init__(self) -> None:
            self.Header = SimpleNamespace(AceType=0)
            self.Mask = windows_security._FILE_ALL_ACCESS

    class _FakeAdvapi:
        def __init__(self, owner_ptr_val: int) -> None:
            self._owner = owner_ptr_val

        def GetNamedSecurityInfoW(
            self,
            _p: str,
            _obj: int,
            _info: int,
            owner_ptr: Any,
            _grp: Any,
            dacl_ptr: Any,
            _sacl: Any,
            desc_ptr: Any,
        ) -> int:
            owner_ptr._obj.value = self._owner
            dacl_ptr._obj.value = 111
            desc_ptr._obj.value = 222
            return 0

        def GetSecurityDescriptorControl(self, _d: Any, ctrl: Any, _rev: Any) -> int:
            ctrl._obj.value = windows_security._SE_DACL_PROTECTED
            return 1

        def GetAclInformation(self, _dacl: Any, info: Any, _sz: int, _cls: int) -> int:
            info._obj.AceCount = len(allowed_ace_sids)
            return 1

        def GetAce(self, _dacl: Any, idx: int, ace_ptr: Any) -> int:
            ace_ptr._obj.value = 1000 + idx
            return 1

    class _FakeKernel:
        def LocalFree(self, _ptr: Any) -> int:
            return 0

    ptr_to_sid = {
        1: admin_sid,
        2: other_sid,
        1000 + windows_security._AccessAllowedAce.SidStart.offset: allowed_ace_sids[0],
        1001 + windows_security._AccessAllowedAce.SidStart.offset: allowed_ace_sids[1],
        1002 + windows_security._AccessAllowedAce.SidStart.offset: allowed_ace_sids[2],
    }
    monkeypatch.setattr(windows_security, "_current_user_sid", lambda: user_sid)
    monkeypatch.setattr(
        windows_security,
        "_sid_string",
        lambda ptr: ptr_to_sid[int(ptr.value)],
    )
    monkeypatch.setattr(
        ctypes,
        "cast",
        lambda _p, _t: SimpleNamespace(contents=_FakeAce()),
    )

    # 1. Elevated token (TokenOwner == Administrators) accepts file owned by Administrators.
    monkeypatch.setattr(
        windows_security, "_windows_libraries", lambda: (_FakeAdvapi(1), _FakeKernel())
    )
    monkeypatch.setattr(windows_security, "_current_token_owner_sid", lambda: admin_sid)
    windows_security.assert_private_windows_path(tmp_path, require_protected=False)

    # 2. Standard non-elevated token (TokenOwner == user) rejects Administrators-owned file.
    monkeypatch.setattr(windows_security, "_current_token_owner_sid", lambda: user_sid)
    with pytest.raises(windows_security.WindowsSecurityError, match="another principal"):
        windows_security.assert_private_windows_path(tmp_path, require_protected=False)

    # 3. Even elevated token ALWAYS rejects third-party user SID.
    monkeypatch.setattr(
        windows_security, "_windows_libraries", lambda: (_FakeAdvapi(2), _FakeKernel())
    )
    monkeypatch.setattr(windows_security, "_current_token_owner_sid", lambda: admin_sid)
    with pytest.raises(windows_security.WindowsSecurityError, match="another principal"):
        windows_security.assert_private_windows_path(tmp_path, require_protected=False)


# --- #5: native_io NULL overlapped count + bounded_audit_io concurrency serialization ---------


def test_fix05_native_io_null_overlapped_count_and_bounded_audit_serializes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_lp_bytes: list[object] = []

    class _FakeKernel:
        def ResetEvent(self, _ev: int) -> int:
            return 1

        def ReadFile(self, _h: int, _buf: Any, _n: int, lp_read: Any, _ov: Any) -> int:
            seen_lp_bytes.append(lp_read)
            return 1

        def WriteFile(self, _h: int, _buf: Any, _n: int, lp_written: Any, _ov: Any) -> int:
            seen_lp_bytes.append(lp_written)
            return 1

        def GetOverlappedResult(self, _h: int, _ov: Any, lp_count: Any, _wait: bool) -> int:
            lp_count._obj.value = 5
            return 1

    pipe = object.__new__(native_io._NativePipe)
    pipe.owner = os.getpid()
    pipe.handle = 123
    pipe.event = 456
    pipe.pending = False
    pipe.buffer = ctypes.create_string_buffer(native_io._CHUNK)
    pipe.overlap = native_io._Overlap()
    pipe.k = _FakeKernel()
    pipe.submitted = 0

    assert pipe._transfer(None) == (5, 0)
    assert pipe._transfer(b"hello") == (5, 0)
    assert seen_lp_bytes == [None, None]

    # Verify concurrent _windows_capture calls serialize cleanly without colliding on run_native.
    active = 0
    max_active = 0
    guard_lock = threading.Lock()
    uncertain_before = len(bounded_audit_io._UNCERTAIN)

    def _fake_run_native(*_a: Any, **_kw: Any) -> native_io.NativeIOResult:
        nonlocal active, max_active
        with guard_lock:
            active += 1
            max_active = max(max_active, active)
            if active > 1:
                raise native_io.NativeIOError("Native IO executor already owns an active scope")
        try:
            time.sleep(0.05)
            return native_io.NativeIOResult(0, b"ok", b"")
        finally:
            with guard_lock:
                active -= 1

    monkeypatch.setattr(bounded_audit_io, "run_native", _fake_run_native)
    exe = sys.executable
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(
            bounded_audit_io._windows_capture, [exe], time.monotonic() + 5.0, 4096, 4096
        )
        f2 = pool.submit(
            bounded_audit_io._windows_capture, [exe], time.monotonic() + 5.0, 4096, 4096
        )
        assert f1.result().stdout == b"ok"
        assert f2.result().stdout == b"ok"
    assert max_active == 1
    assert len(bounded_audit_io._UNCERTAIN) == uncertain_before

    # Post-launch cleanup uncertainty containing "retained" MUST still poison _UNCERTAIN, and a
    # peer waiting on _WINDOWS_CAPTURE_LOCK must observe _UNCERTAIN once woken.
    fake_wsl = tmp_path / "wsl.exe"
    fake_wsl.write_bytes(b"MZ" + b"\0" * 64)
    fake_wsl.chmod(0o755)
    uncertain_list: list[object] = []
    monkeypatch.setattr(bounded_audit_io, "_UNCERTAIN", uncertain_list)

    def _poisoning_run_native(*_a: Any, **_kw: Any) -> native_io.NativeIOResult:
        raise native_io.NativeIOError(
            "Native IO cleanup uncertain; retained resources prohibit launches"
        )

    monkeypatch.setattr(bounded_audit_io, "run_native", _poisoning_run_native)
    with pytest.raises(bounded_audit_io.AuditCaptureError, match="retained resources"):
        bounded_audit_io._windows_capture([str(fake_wsl)], time.monotonic() + 5.0, 4096, 4096)
    assert len(uncertain_list) == 1

    monkeypatch.setattr(
        bounded_audit_io,
        "run_native",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("run_native must not be called")),
    )
    with pytest.raises(bounded_audit_io.AuditCaptureError, match="audit execution uncertain"):
        bounded_audit_io._windows_capture(
            [str(fake_wsl)], time.monotonic() + 5.0, 4096, 4096, allow_when_uncertain=False
        )


# --- #6: studio_queue accepts queue_name=None on CANCELLED / MAX_RECOVERY ---------------------


@pytest.mark.parametrize("terminal_status", ["CANCELLED", "MAX_RECOVERY_ATTEMPTS_EXCEEDED"])
def test_fix06_studio_queue_accepts_unqueued_terminal_statuses(terminal_status: str) -> None:
    job = SimpleNamespace(job_id="studio-" + "a" * 64, workflow_name="hawedit.studio.run")
    ok_status = SimpleNamespace(
        workflow_id=job.job_id,
        name=job.workflow_name,
        queue_name=None,
        status=terminal_status,
        input={"args": [job.job_id], "kwargs": {}},
    )
    studio_queue._validate_status(ok_status, job)  # type: ignore[arg-type]

    bad_status = SimpleNamespace(
        workflow_id=job.job_id,
        name=job.workflow_name,
        queue_name=None,
        status="PENDING",
        input={"args": [job.job_id], "kwargs": {}},
    )
    with pytest.raises(studio_queue.StudioQueueError, match="does not match"):
        studio_queue._validate_status(bad_status, job)  # type: ignore[arg-type]


# --- #7: DBOS process lock blocks competing launch & resume delegates to DBOSClient -----------


def test_fix07_dbos_process_lock_blocks_competing_launch_and_resume_uses_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "hawedit.sqlite"
    db_path.write_bytes(b"")
    ready_file = tmp_path / "locked.ready"
    release_file = tmp_path / "locked.release"
    holder_script = (
        "import pathlib, time; "
        "from hawedit.durable_workflow import _acquire_dbos_process_lock; "
        f"_acquire_dbos_process_lock(pathlib.Path({str(db_path)!r})); "
        f"pathlib.Path({str(ready_file)!r}).write_text('ok'); "
        f"deadline = time.monotonic() + 15\n"
        f"while not pathlib.Path({str(release_file)!r}).exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", holder_script])
    try:
        deadline = time.monotonic() + 10.0
        while not ready_file.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready_file.exists(), "holder process failed to acquire DBOS lock"
        assert durable_workflow.is_dbos_locked_by_other_process(db_path) is True

        # Competing configure_dbos must refuse before launching DBOS.
        monkeypatch.setattr(sys.modules["dbos._dbos"], "_dbos_global_instance", None, raising=False)
        with pytest.raises(RuntimeError, match="Another live HawEdit DBOS process"):
            durable_workflow.configure_dbos(f"sqlite:///{db_path}")

        # commit_resume_run must delegate to DBOSClient instead of calling configure_dbos.
        work_dir = tmp_path / "run_work"
        work_dir.mkdir()
        proposal = workflow_control.ResumeRunProposal(
            work_dir=str(work_dir),
            run_id="run-123",
            valid=True,
            current_status="CANCELLED",
            violation=None,
        )
        called: list[str] = []

        class _FakeClient:
            def __init__(self, *, system_database_url: str, serializer: object) -> None:
                called.append(f"init:{system_database_url}")

            def resume_workflow(self, run_id: str) -> Any:
                called.append(f"resume:{run_id}")
                return SimpleNamespace(get_result=lambda: {"media_id": "ok", "complete": True})

            def destroy(self) -> None:
                called.append("destroy")

        monkeypatch.setattr(workflow_control, "_resolve_system_db_path", lambda: (db_path, None))
        real_configure_dbos = durable_workflow.configure_dbos
        monkeypatch.setattr(
            durable_workflow,
            "configure_dbos",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("configure_dbos called")),
        )
        import dbos as dbos_mod

        monkeypatch.setattr(dbos_mod, "DBOSClient", _FakeClient)
        res = workflow_control.commit_resume_run(
            work_dir,
            proposal,
            approved_by="operator",
            reason_code=ReasonCode.PREFERENCE,
            confirm=lambda _: True,
        )
        assert res["complete"] is True
        assert any(item.startswith("resume:run-123") for item in called)
        assert "destroy" in called
    finally:
        release_file.write_text("go", encoding="utf-8")
        proc.wait(timeout=10)

    # If DBOS.launch() fails after acquiring the lock, configure_dbos must release it immediately.
    monkeypatch.setattr(durable_workflow, "configure_dbos", real_configure_dbos)
    fail_db = tmp_path / "launch_fail.sqlite"
    fail_db.write_bytes(b"")
    monkeypatch.setattr(sys.modules["dbos._dbos"], "_dbos_global_instance", None, raising=False)

    class _BoomDBOS:
        def __init__(self, **_kw: Any) -> None:
            pass

        @staticmethod
        def launch() -> None:
            raise RuntimeError("simulated DBOS launch failure")

    monkeypatch.setattr(durable_workflow, "DBOS", _BoomDBOS)
    with pytest.raises(RuntimeError, match="simulated DBOS launch failure"):
        durable_workflow.configure_dbos(f"sqlite:///{fail_db}")
    assert durable_workflow._dbos_lock_path(fail_db) not in durable_workflow._DBOS_PROCESS_LOCKS


# --- #8: Studio UI Legacy caption dropdown sends valid rtl_word_highlight ---------------------


def test_fix08_studio_ui_legacy_caption_dropdown_uses_valid_rtl_word_highlight() -> None:
    assert 'value="rtl_word_highlight"' in studio_ui.DASHBOARD_HTML
    assert "'rtl_word_highlight'" in studio_ui.DASHBOARD_HTML
    assert "rtl_highlight" not in studio_ui.DASHBOARD_HTML
    req = studio_generation.GenerationRequest.from_payload(
        {
            "schema": 1,
            "source_id": "a" * 32,
            "client_token": "tok-round4-fix08-0001",
            "options": {"caption_style": "rtl_word_highlight"},
        }
    )
    assert ("caption_style", "rtl_word_highlight") in req.options


# --- #9: Studio polling skips persisting/live jobs & read_studio_record retries replace -------


def test_fix09_read_studio_record_retries_transient_replace_and_tracks_persisting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs_dir = tmp_path / "jobs"
    job_dir = jobs_dir / "job-r4-09"
    job_dir.mkdir(parents=True)
    (job_dir / "job.json").write_text(json.dumps({"job_id": "job-r4-09"}), encoding="utf-8")

    real_snapshot = studio_artifacts._record_snapshot
    attempts = 0

    def _flaky_snapshot(root: Path, parts: tuple[str, ...]) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise studio_artifacts.ArtifactError("Artifact evidence changed while reading")
        return real_snapshot(root, parts)

    monkeypatch.setattr(studio_artifacts, "_record_snapshot", _flaky_snapshot)
    snap = studio_artifacts.read_studio_record(jobs_dir, "job-r4-09", "job")
    assert snap.document["job_id"] == "job-r4-09"
    assert attempts == 3

    # Verify JobManager tracks persisting job IDs during disk writes.
    mgr = web.JobManager(jobs_dir=jobs_dir, create_dir=True)
    observed_during_write: set[str] = set()
    real_write = atomic_fs.write_text_atomic

    def _spy_write(path: Path, text: str) -> None:
        observed_during_write.update(mgr.persisting_job_ids())
        real_write(path, text)

    monkeypatch.setattr(web, "write_text_atomic", _spy_write)
    mgr._persist_job_snapshot("job-r4-09", json.dumps({"job_id": "job-r4-09"}), 1)
    assert "job-r4-09" in observed_during_write
    assert "job-r4-09" not in mgr.persisting_job_ids()


# --- #10: Studio billing reduces redundant full scans & caches verified usage -----------------


def test_fix10_studio_billing_cuts_redundant_scans_and_keeps_tamper_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    priv = _make_private_dir(tmp_path / "billing")
    db_path = priv / "billing.sqlite3"
    base = API_ROOT + "/models/" + KURDISH_EDITORIAL_JUDGE
    pol = studio_billing.BillingPolicy(
        authorization_sha256="b" * 64,
        model_base_url=base,
        expires_at=int(time.time()) + 3600,
        max_input_tokens=200_000,
        max_output_tokens=128,
        thinking_budget=128,
        max_billed_thinking_tokens=32768,
        input_microusd_per_million=1_250_000,
        output_microusd_per_million=10_000_000,
        pool_microusd=10_000_000,
    )
    gen_n = 0

    def _fake_upstream(url: str, _body: bytes | None, _h: Mapping[str, str]) -> tuple[int, str]:
        nonlocal gen_n
        if url.endswith(":countTokens"):
            return 200, json.dumps({"totalTokens": 10})
        gen_n += 1
        return 200, json.dumps(
            {
                "candidates": [{"content": {"parts": [{"text": "{}"}]}}],
                "usageMetadata": {
                    "promptTokenCount": 10,
                    "candidatesTokenCount": 5,
                    "thoughtsTokenCount": 4,
                    "totalTokenCount": 19,
                },
                "responseId": str(gen_n),
            }
        )

    transport = studio_billing.GuardedGeminiTransport(
        db_path, "studio-" + "a" * 64, pol, _fake_upstream
    )
    req_body = json.dumps(
        {
            "contents": [{"parts": [{"text": "hello"}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.0},
        }
    ).encode("utf-8")

    scans = 0
    real_inspect = studio_billing._inspect_journal

    def _counting_inspect(*args: Any, **kwargs: Any) -> Any:
        nonlocal scans
        scans += 1
        return real_inspect(*args, **kwargs)

    monkeypatch.setattr(studio_billing, "_inspect_journal", _counting_inspect)
    status, _ = transport(base + ":generateContent", req_body, {})
    assert status == 200
    assert scans <= 4

    # Historical verified responses still catch tampered response + recomputed digest.
    tampered = json.dumps(
        {
            "candidates": [{"content": {"parts": [{"text": "{}"}]}}],
            "usageMetadata": {
                "promptTokenCount": 10,
                "candidatesTokenCount": 9999,
                "thoughtsTokenCount": 4,
                "totalTokenCount": 10013,
            },
        }
    )
    with sqlite3.connect(db_path) as db:
        db.execute(
            "UPDATE calls SET response_json=?, response_sha256=?",
            (tampered, hashlib.sha256(tampered.encode("utf-8")).hexdigest()),
        )
        db.commit()
    with pytest.raises(StudioStorageError):
        transport(base + ":generateContent", req_body, {})


# --- #11: Pexels stages unverified MP4 in temp dir & handles malformed width/size -------------


def test_fix11_pexels_staging_prevents_cache_poisoning_and_handles_bad_width(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / "broll_cache"
    monkeypatch.setenv("PEXELS_API_KEY", "test-pexels-key")

    def _fake_tx(url: str, _body: bytes | None, _headers: Mapping[str, str]) -> tuple[int, bytes]:
        if "api.pexels.com/videos/search" in url:
            doc = {
                "videos": [
                    {
                        "video_files": [
                            {
                                "file_type": "video/mp4",
                                "width": "not-a-number",
                                "size": "bad",
                                "link": "https://videos.pexels.com/bad.mp4",
                            },
                            {
                                "file_type": "video/mp4",
                                "width": 1080,
                                "size": 50_000,
                                "link": "https://videos.pexels.com/good.mp4",
                            },
                        ]
                    }
                ]
            }
            return 200, json.dumps(doc).encode("utf-8")
        return 200, b"\x00\x00\x00\x18ftypmp42" + b"X" * 20_000

    cue = VisualCue(
        anchor_word_idx=0,
        duration_ms=2_500,
        layout="broll_fullscreen",
        query_en="city traffic night",
        stat_hero="",
        label_ckb="شار",
    )
    # Reject every candidate -> permanent cache_dir must remain clean (no px_*.mp4 poisoned).
    monkeypatch.setattr(broll, "verify_broll_relevance_local", lambda *_a, **_kw: (False, 0.1))
    items, _ = broll.resolve_visual_cues_to_broll(
        [cue],
        {0: 5_000},
        duration_ms=12_000,
        cache_dir=cache_dir,
        enable_web_stock=True,
        enable_ai_images=False,
        verify_with_gemini=False,
        verify_with_local_vision=True,
        transport=_fake_tx,
    )
    assert items == ()
    assert list(cache_dir.glob("px_*.mp4")) == []

    # Approve candidate -> promotes cleanly to cache_dir/px_*.mp4 with provenance.
    monkeypatch.setattr(broll, "verify_broll_relevance_local", lambda *_a, **_kw: (True, 0.9))
    items2, _ = broll.resolve_visual_cues_to_broll(
        [cue],
        {0: 5_000},
        duration_ms=12_000,
        cache_dir=cache_dir,
        enable_web_stock=True,
        enable_ai_images=False,
        verify_with_gemini=False,
        verify_with_local_vision=True,
        transport=_fake_tx,
    )
    assert len(items2) == 1
    assert items2[0].path.parent == cache_dir
    assert items2[0].path.with_name(f"{items2[0].path.name}.provenance.json").is_file()

    # Non-finite floats must never raise OverflowError/ValueError, and Wikimedia direct promotion
    # must tolerate malformed dimensions and write under its per-key lock.
    assert broll._safe_nonneg_int(float("inf")) == 0
    assert broll._safe_nonneg_int(float("nan")) == 0
    wm_payload = {
        "query": {
            "pages": {
                "1": {
                    "title": "File:Bad.jpg",
                    "imageinfo": [
                        {
                            "mime": "image/jpeg",
                            "width": "not-an-int",
                            "height": float("inf"),
                            "url": "https://upload.wikimedia.org/bad.jpg",
                            "extmetadata": {"LicenseShortName": {"value": "CC0"}},
                        }
                    ],
                },
                "2": {
                    "title": "File:CitySkyline.jpg",
                    "imageinfo": [
                        {
                            "mime": "image/jpeg",
                            "width": 1280,
                            "height": 720,
                            "url": "https://upload.wikimedia.org/good.jpg",
                            "extmetadata": {"LicenseShortName": {"value": "CC0"}},
                        }
                    ],
                },
            }
        }
    }

    def _wm_tx(url: str, _body: bytes | None, _headers: Mapping[str, str]) -> tuple[int, bytes]:
        if "commons.wikimedia.org" in url:
            return 200, json.dumps(wm_payload, allow_nan=True).encode("utf-8")
        return 200, b"\xff\xd8\xff\xe0" + b"J" * 6000

    wm_asset = broll.search_wikimedia_broll("city skyline", cache_dir, transport=_wm_tx)
    assert wm_asset is not None
    assert wm_asset.path.parent == cache_dir
    assert list(cache_dir.glob(".wm_*.lock")) != []


# --- #12: Local VLM fails strict on <4 frames / empty models_used and serializes GPU lock -----


def test_fix12_local_vlm_strict_fails_on_unreadable_video_and_gpu_lock_serializes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "raise RuntimeError(" in visual_aware._LOCAL_GPU_GROUNDING_WORKER
    assert "need >= 4 frames" in visual_aware._LOCAL_GPU_GROUNDING_WORKER

    fake_mp4 = tmp_path / "clip.mp4"
    fake_mp4.write_bytes(b"fake")
    fake_py = tmp_path / "python.exe"
    fake_py.write_bytes(b"")
    fake_vc = tmp_path / "vc"
    fake_vc.mkdir()
    monkeypatch.setattr(
        visual_aware, "resolve_local_visual_models", lambda **_kw: (fake_vc, None, fake_py)
    )
    monkeypatch.setattr(visual_aware, "select_local_vlm_device", lambda *_a, **_kw: "cuda:0")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=json.dumps(
                {
                    "sv6d_lines": [],
                    "gesture_intervals_ms": [["bad", 200, "x"]],
                    "reaction_intervals_ms": [],
                    "models_used": [],
                }
            ),
            stderr="",
        ),
    )
    with pytest.raises(visual_aware.VisualAwareError, match="no executed models"):
        visual_aware.run_local_video_awareness(fake_mp4, 4_000, strict=True)

    # local_gpu_lock must serialize concurrent threads on the same key.
    active = 0
    max_active = 0
    m = threading.Lock()

    def _hold() -> None:
        nonlocal active, max_active
        with visual_aware.local_gpu_lock("test-r4-fix12", timeout_s=10.0):
            with m:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.05)
            with m:
                active -= 1

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_hold)
        f2 = pool.submit(_hold)
        f1.result()
        f2.result()
    assert max_active == 1

    # Non-dict JSON from worker fails cleanly in strict mode / returns None in non-strict mode,
    # and run_local_video_awareness uses the unified "worker" lock regardless of device string.
    seen_lock_keys: list[str] = []
    real_lock = visual_aware.local_gpu_lock

    def _spy_gpu_lock(device_label: str = "worker", **kw: Any) -> Any:
        seen_lock_keys.append(device_label)
        return real_lock(device_label, **kw)

    monkeypatch.setattr(visual_aware, "local_gpu_lock", _spy_gpu_lock)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: subprocess.CompletedProcess(
            args=[], returncode=0, stdout="[]", stderr=""
        ),
    )
    with pytest.raises(visual_aware.VisualAwareError, match="expected JSON object"):
        visual_aware.run_local_video_awareness(fake_mp4, 4_000, device="cuda:0", strict=True)
    assert (
        visual_aware.run_local_video_awareness(fake_mp4, 4_000, device="auto", strict=False) is None
    )
    assert seen_lock_keys == ["worker", "worker"]


# --- #13: Retention ledger heals torn tail, locks reads, prefers manifest.parent --------------


def test_fix13_retention_ledger_heals_tail_locks_reads_and_prefers_manifest_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = tmp_path / "outcomes.jsonl"
    valid_rec = retention_loop.RetentionOutcomeRecord(
        clip_sha256="a" * 64,
        clip_id="c1",
        source="blind_ballot",
        recorded_at="2026-12-02T00:00:00Z",
        reviewer_or_platform="tester",
        verdict="post",
        scores={"overall": 0.82},
    )
    # Seed a valid row followed by a crash-cut half-written JSON line without newline.
    ledger.write_text(
        json.dumps(valid_rec.to_dict()) + '\n{"clip_sha256": "truncated',
        encoding="utf-8",
    )
    second_rec = replace(valid_rec, clip_sha256="b" * 64, clip_id="c2")
    assert retention_loop.append_outcome_records(ledger, [second_rec]) == 1

    lock_calls: list[bool] = []
    real_lock = atomic_fs.exclusive_file_lock

    def _spy_lock(*args: Any, **kwargs: Any) -> Any:
        lock_calls.append(bool(kwargs.get("exclusive", True)))
        return real_lock(*args, **kwargs)

    monkeypatch.setattr(retention_loop, "exclusive_file_lock", _spy_lock)
    loaded = retention_loop.load_outcome_ledger(ledger)
    assert [r.clip_id for r in loaded] == ["c1", "c2"]
    assert lock_calls == [False]

    # Manifest relative mp4_path must resolve against manifest.parent BEFORE CWD.
    cwd_dir = tmp_path / "cwd"
    man_dir = tmp_path / "manifest_dir"
    cwd_dir.mkdir()
    man_dir.mkdir()
    decoy = cwd_dir / "reel.mp4"
    real_mp4 = man_dir / "reel.mp4"
    decoy.write_bytes(b"DECOY_IN_CWD")
    real_mp4.write_bytes(b"REAL_IN_MANIFEST_DIR")
    manifest = man_dir / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "clips": [
                    {
                        "mp4_path": "reel.mp4",
                        "research_metrics": {
                            "calibration_features": {
                                "hook_clarity": 0.9,
                                "acoustic_arc": 0.7,
                                "closure_clean": 0.8,
                                "laughter_payoff": 0.5,
                                "visual_motion": 0.6,
                            }
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(cwd_dir)
    feats = retention_loop.extract_manifest_features([manifest])
    expected_sha = hashlib.sha256(b"REAL_IN_MANIFEST_DIR").hexdigest()
    assert expected_sha in feats
    assert hashlib.sha256(b"DECOY_IN_CWD").hexdigest() not in feats


# --- #14: render_boundary_revision preserves revised_clip.output.caption_style ----------------


def test_fix14_render_boundary_revision_preserves_clip_caption_style(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if captions.find_ffmpeg() is None:
        pytest.skip("no ffmpeg")
    work_dir = tmp_path / "work"
    rev_dir = work_dir / "revisions"
    rev_dir.mkdir(parents=True)
    source_sha = hashlib.sha256(FIXTURE_MP4.read_bytes()).hexdigest()
    words = (Word("سڵاو", 100, 400, 0.9), Word("هاوڕێ.", 410, 800, 0.9))
    report = {
        "media_id": "rev-style",
        "source": str(FIXTURE_MP4),
        "ingest": {"source": str(FIXTURE_MP4), "source_sha256": source_sha, "duration_ms": 3_000},
        "selected_sentences": [
            {
                "complete": True,
                "words": [
                    {"w": w.w, "start_ms": w.start_ms, "end_ms": w.end_ms, "conf": w.conf}
                    for w in words
                ],
            }
        ],
        "clip": {
            "clip_id": "rev-style-s0-0",
            "media_id": "rev-style",
            "media_sha256": source_sha,
            "in_ms": 100,
            "out_ms": 900,
            "discovery_path": DiscoveryPath.VERBAL.value,
            "boundary": {
                "anchor_in_ms": 100,
                "anchor_out_ms": 800,
                "final_in_ms": 100,
                "final_out_ms": 900,
                "in_extended_by": None,
                "out_extended_by": "tail",
                "sentence_complete": True,
                "confidence": None,
            },
            "transcript": {
                "raw_ckb": "سڵاو هاوڕێ.",
                "norm_ckb": "سڵاو هاوڕێ.",
                "en_aux": None,
                "words": [
                    {"w": w.w, "start_ms": w.start_ms, "end_ms": w.end_ms, "conf": w.conf}
                    for w in words
                ],
                "asr": {
                    "canonical": "omniASR_LLM_7B_v2",
                    "aligner": "ctc_viterbi",
                    "validated_by": None,
                    "mean_logprob": -0.1,
                },
            },
            "editorial": {
                "hook_score": 0.9,
                "self_contained": True,
                "payoff_at_ms": 700,
                "meaning_fidelity": 0.95,
                "misleading_edit_risk": 0.05,
                "cultural_landing": 0.9,
                "narrative_role": "payoff",
                "judge": KURDISH_EDITORIAL_JUDGE,
            },
            "output": {
                "title_ckb": "ناونیشان",
                "description_ckb": "وەسف",
                "hashtags_ckb": ["#کوردی"],
                "crop_target": "static_centre",
                "durations": [1],
                "caption_style": captions.CaptionStyle.KINETIC_POP.value,
            },
            "qc": {
                "auto_pass": True,
                "flags": [],
                "human_reviewed": True,
                "reviewed_by": "tester",
                "reviewed_at": "2026-12-02T00:00:00Z",
                "reviewed_sha256": "a" * 64,
            },
            "provenance": Provenance.current().to_dict(),
        },
    }
    (work_dir / "report.json").write_text(json.dumps(report), encoding="utf-8")
    rev_id = "rev-0001"
    (rev_dir / f"{rev_id}.json").write_text(
        json.dumps(
            {
                "revision_id": rev_id,
                "kind": "boundary",
                "status": "approved_pending_render",
                "proposed_final_in_ms": 50,
                "proposed_final_out_ms": 1_000,
            }
        ),
        encoding="utf-8",
    )

    seen_styles: list[captions.CaptionStyle] = []
    real_build_ass = captions.build_ass

    def _spy_build_ass(*args: Any, **kwargs: Any) -> str:
        seen_styles.append(kwargs["style"])
        return real_build_ass(*args, **kwargs)

    monkeypatch.setattr(proposals, "build_ass", _spy_build_ass)
    proposals.render_boundary_revision(work_dir, rev_id)
    assert seen_styles == [captions.CaptionStyle.KINETIC_POP]

    # Invalid caption_style in report.json must fail BEFORE claiming "rendering" status.
    bad_report = json.loads((work_dir / "report.json").read_text(encoding="utf-8"))
    bad_report["clip"]["output"]["caption_style"] = "not_a_real_style"
    (work_dir / "report.json").write_text(json.dumps(bad_report), encoding="utf-8")
    rev_bad = "rev-0002"
    rev_bad_path = rev_dir / f"{rev_bad}.json"
    rev_bad_path.write_text(
        json.dumps(
            {
                "revision_id": rev_bad,
                "kind": "boundary",
                "status": "approved_pending_render",
                "proposed_final_in_ms": 50,
                "proposed_final_out_ms": 1_000,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="not_a_real_style"):
        proposals.render_boundary_revision(work_dir, rev_bad)
    assert (
        json.loads(rev_bad_path.read_text(encoding="utf-8"))["status"] == "approved_pending_render"
    )


# --- #15: ingest uses shared 300s lock and retry-backed atomic replace ------------------------


def test_fix15_ingest_uses_shared_300s_lock_and_replace_atomic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert ingest._EXTRACT_LOCK_TIMEOUT_S == 300.0
    assert not hasattr(ingest, "_exclusive_extract_lock")
    assert not hasattr(ingest, "_EXTRACT_LOCKS")

    src = tmp_path / "a.tmp"
    dst = tmp_path / "b.bin"
    src.write_bytes(b"payload")
    attempts = 0
    real_replace = os.replace

    def _flaky_replace(s: os.PathLike[str], d: os.PathLike[str]) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PermissionError("simulated AV scanner lock")
        real_replace(s, d)

    monkeypatch.setattr(os, "replace", _flaky_replace)
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    atomic_fs.replace_atomic(src, dst)
    assert attempts == 3
    assert dst.read_bytes() == b"payload"

    # Concurrent first-open of a brand-new 0-byte lock file on Windows must survive real
    # ERROR_LOCK_VIOLATION / EACCES on byte 0 without leaving BufferedRandom dirty.
    lock_file = tmp_path / "new.lock"
    if sys.platform == "win32":
        import msvcrt

        holder = lock_file.open("w+b", buffering=0)
        try:
            holder.seek(0)
            msvcrt.locking(holder.fileno(), msvcrt.LK_NBLCK, 1)
            stream = atomic_fs._open_exclusive_lock_file(
                lock_file, label="test lock", error_cls=OSError
            )
            stream.close()
            dbos_stream = durable_workflow._open_dbos_lock_stream(lock_file)
            dbos_stream.close()
        finally:
            holder.seek(0)
            msvcrt.locking(holder.fileno(), msvcrt.LK_UNLCK, 1)
            holder.close()
    else:
        monkeypatch.setattr(
            os,
            "write",
            lambda _fd, _data: (_ for _ in ()).throw(
                PermissionError(errno.EACCES, "simulated Windows byte-0 lock violation")
            ),
        )
        stream = atomic_fs._open_exclusive_lock_file(
            lock_file, label="test lock", error_cls=OSError
        )
        stream.close()
        dbos_stream = durable_workflow._open_dbos_lock_stream(lock_file)
        dbos_stream.close()


# --- #16: cached_file_sha256 avoids redundant multi-GB full reads & detects mutations ---------


def test_fix16_large_file_digest_cache_avoids_redundant_reads_and_detects_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(atomic_fs, "_FAST_DIGEST_THRESHOLD_BYTES", 1024)
    monkeypatch.setattr(atomic_fs, "_EDGE_SAMPLE_BYTES", 64)
    big = tmp_path / "podcast.mp4"
    big.write_bytes(b"A" * 4096)

    full_calls = 0
    real_sha = atomic_fs.sha256_file

    def _counting_sha(path: Path, *, chunk_size: int = 1024 * 1024) -> str:
        nonlocal full_calls
        full_calls += 1
        return real_sha(path, chunk_size=chunk_size)

    monkeypatch.setattr(atomic_fs, "sha256_file", _counting_sha)
    d1 = atomic_fs.cached_file_sha256(big)
    d2 = atomic_fs.cached_file_sha256(big)
    assert d1 == d2
    assert full_calls == 1

    # force_full always re-hashes all bytes (used at final delivery publication) AND warms the
    # cache so a fresh Stage 0 force_full hash prevents redundant reads on subsequent checks.
    d3 = atomic_fs.cached_file_sha256(big, force_full=True)
    assert d3 == d1
    assert full_calls == 2

    fresh = tmp_path / "fresh_podcast.mp4"
    fresh.write_bytes(b"C" * 4096)
    f1 = atomic_fs.cached_file_sha256(fresh, force_full=True)
    f2 = atomic_fs.cached_file_sha256(fresh)
    assert f1 == f2
    assert full_calls == 3

    # Mutating even edge bytes with same length immediately invalidates cache.
    big.write_bytes(b"B" + b"A" * 4095)
    d4 = atomic_fs.cached_file_sha256(big)
    assert d4 != d1
    assert full_calls == 4


# --- #17: Failed submit_job cleans empty dir so GET /api/jobs never bricks with 409 -----------


def test_fix17_failed_submit_job_removes_empty_dir_and_keeps_history_healthy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    mgr = web.JobManager(jobs_dir=jobs_dir, create_dir=True)
    src = tmp_path / "src.mp4"
    src.write_bytes(b"fake-video")

    def _boom_write(_path: Path, _text: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(web, "write_text_atomic", _boom_write)
    with pytest.raises(OSError, match="disk full"):
        mgr.submit_job(str(src), start_worker=False)

    assert list(jobs_dir.iterdir()) == []
    hist = studio_history.read_history(jobs_dir)
    assert hist["available"] is True
    assert hist["diagnostics"] == []


# --- #18: checkpoint atomic save, empty-hash refusal, non-dict JSON guard ---------------------


def test_fix18_checkpoint_atomic_save_rejects_empty_hash_and_non_dict_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    used_atomic = False
    real_atomic = atomic_fs.write_text_atomic

    def _spy_atomic(path: Path, text: str) -> None:
        nonlocal used_atomic
        used_atomic = True
        real_atomic(path, text)

    monkeypatch.setattr(checkpoint, "write_text_atomic", _spy_atomic)
    checkpoint.save_stage_checkpoint(tmp_path, "stage0", {"src": "abc123"})
    assert used_atomic is True
    assert checkpoint.is_stage_complete(tmp_path, "stage0", {"src": "abc123"}) is True

    # Missing file yields hash_file(...) == "" which must NEVER pass cache validation.
    missing_hash = checkpoint.hash_file(tmp_path / "does-not-exist.mp4")
    assert missing_hash == ""
    assert checkpoint.is_stage_complete(tmp_path, "stage0", {"src": missing_hash}) is False

    # Valid non-dict JSON (null / []) must not raise unhandled AttributeError/TypeError.
    for raw_json in ("null", "[]", '{"input_hashes": []}'):
        (tmp_path / "stage0.done").write_text(raw_json, encoding="utf-8")
        assert checkpoint.is_stage_complete(tmp_path, "stage0", {"src": "abc123"}) is False
        assert checkpoint.load_stage_checkpoint(tmp_path, "stage0") is None


# --- #19: first_frame_validator refuses inward soft candidates cleanly ------------------------


def test_fix19_boundary_first_frame_validator_refuses_inward_soft_candidates() -> None:
    inputs = boundary.BoundaryInputs(
        anchor_in_ms=5_000,
        anchor_out_ms=10_000,
        sentence_complete=True,
        speaker_turn_start_ms=5_150,  # inward of anchor_in_ms!
        vad_onset_ms=5_400,  # 5400 - 150 = 5250, also inward!
        media_duration_ms=20_000,
        first_frame_validator=lambda cand_ms, _reason: cand_ms > 5_000,
    )
    with pytest.raises(boundary.FirstFrameLacksSubject):
        boundary.fuse_boundary(inputs)


# --- #20: YouTube lock deduplicates concurrent downloads & replaces stale dir -----------------


def test_fix20_youtube_locks_concurrent_fetches_and_replaces_stale_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = tmp_path / "yt_lib"
    vid = "RO1PmSoqmCM"
    url = f"https://youtu.be/{vid}"
    # Seed a stale empty cache directory that used to crash rename_directory_noreplace.
    (lib / vid).mkdir(parents=True)

    import shutil

    fake_ff = tmp_path / "ffmpeg.exe"
    fake_ff.write_bytes(b"")
    monkeypatch.setattr(shutil, "which", lambda _name: str(tmp_path / "yt-dlp.exe"))
    monkeypatch.setattr(captions, "find_ffmpeg", lambda: fake_ff)
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _p: SimpleNamespace(total=10**11, used=0, free=10**11),
    )

    run_count = 0
    count_lock = threading.Lock()

    def _fake_run(cmd: list[str], *, cwd: Path, **_kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal run_count
        with count_lock:
            run_count += 1
        time.sleep(0.08)
        (cwd / f"{vid}.info.json").write_text(
            json.dumps({"id": vid, "extractor_key": "Youtube"}), encoding="utf-8"
        )
        (cwd / f"{vid}.mp4").write_bytes(b"MP4DATA")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(youtube.resolve_youtube_source, url, lib)
        f2 = pool.submit(youtube.resolve_youtube_source, url, lib)
        p1 = f1.result()
        p2 = f2.result()
    assert p1 == p2 == lib / vid / f"{vid}.mp4"
    assert p1.read_bytes() == b"MP4DATA"
    assert run_count == 1

    # Warm cache hit must NOT touch/create a lock file (supports read-only libraries).
    lock_path = lib / f".{vid}.lock"
    lock_path.unlink(missing_ok=True)
    hit = youtube.resolve_youtube_source(url, lib)
    assert hit == p1
    assert not lock_path.exists()


def test_fix02_multispan_camera_reconciliation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mixed multi-span camera modes reconcile cleanly to satisfy render_clip invariants."""
    from hawedit.assembly import AssemblySpan
    from hawedit.ingest import IngestResult
    from hawedit.render import Reframe

    span1 = AssemblySpan(
        span_index=0,
        source_in_ms=0,
        source_out_ms=2_000,
        duration_ms=2_000,
        sentences=(Sentence(words=(Word("سڵاو.", 0, 2_000, 0.9),), complete=True),),
        role="body",
    )
    span2 = AssemblySpan(
        span_index=1,
        source_in_ms=4_000,
        source_out_ms=6_000,
        duration_ms=2_000,
        sentences=(Sentence(words=(Word("باشە.", 4_000, 6_000, 0.9),), complete=True),),
        role="body",
    )
    ingested = IngestResult(
        media_id="cam-mix",
        source=str(tmp_path / "src.mp4"),
        source_sha256="a" * 64,
        audio_path=str(tmp_path / "audio.wav"),
        proxy_path=str(tmp_path / "proxy.mp4"),
        duration_ms=10_000,
        shot_cuts_ms=(),
        speech=(),
        diarization=None,
    )
    b = boundary.Boundary(
        anchor_in_ms=0,
        anchor_out_ms=4_000,
        final_in_ms=0,
        final_out_ms=4_000,
        in_extended_by=None,
        out_extended_by=None,
        sentence_complete=True,
    )

    real_resolve = pipeline._resolve_camera
    calls = 0

    def _mixed_resolve(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        if kwargs.get("assembly_spans"):
            return real_resolve(*args, **kwargs)
        calls += 1
        if calls == 1:
            return pipeline._CameraResolution(
                mode=Reframe.TWO_PERSON_SPLIT,
                focus_points=(),
                source_dimensions=(1920, 1080),
                split_crops=((0, 0, 960, 1080), (960, 0, 960, 1080)),
            )
        return pipeline._CameraResolution(
            mode=Reframe.FACE_TRACKED,
            focus_points=(FocusPoint(at_ms=4_500, center_x=960, center_y=360, face_height=200),),
            source_dimensions=(1920, 1080),
        )

    monkeypatch.setattr(pipeline, "_resolve_camera", _mixed_resolve)
    cam = pipeline._resolve_camera(
        tmp_path / "src.mp4",
        ingested,
        b,
        speaker_tracker=None,
        subject_tracker=None,
        two_person_split="auto",
        profile="review",
        ffmpeg=None,
        assembly_spans=(span1, span2),
    )
    assert isinstance(cam, pipeline._CameraResolution)
    assert cam.mode is Reframe.FACE_TRACKED
    assert cam.split_crops is None
    assert len(cam.focus_points) == 1
    assert cam.focus_points[0].at_ms == 2_500
