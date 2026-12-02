"""Regression tests for all 20 Ponytail Round-3 whole-repo audit fixes (D-406)."""

from __future__ import annotations

import errno
import hashlib
import io
import itertools
import json
import math
import os
import sqlite3
import struct
import threading
import time
import types
import wave
import zipfile
from contextlib import closing
from pathlib import Path
from typing import IO, Any

import pytest

from hawedit import (
    atomic_fs,
    events,
    learning,
    models,
    reframe,
    silence,
    studio_artifacts,
    studio_history,
    studio_ui,
    studio_uploads,
    windows_security,
    workflow_control,
)
from hawedit.asr import _cut_pcm_oom_halves, _PreparedSpeechSegment
from hawedit.asr_checkpoint import CheckpointHost, CheckpointJournal, decode_frame, encode_frame
from hawedit.asr_resume import OperationJournal
from hawedit.assembly import AssemblySpan
from hawedit.content_type import ContentType
from hawedit.delivery import build_srt
from hawedit.edit_plan import (
    CURRENT_PLAN_VERSION,
    EditorialBrief,
    EffectiveConfiguration,
    SourceTimeMapping,
    VisualEditPlan,
)
from hawedit.render_critic import RenderedSequenceContext, inspect_rendered_sequence
from hawedit.sentences import Sentence
from hawedit.transcripts import Word
from hawedit.v8 import (
    broll,
    compiler,
    editorial_polish,
    episode,
    instagram,
    retention_loop,
    story_editor,
    visual_aware,
)
from hawedit.v8.story_editor import VisualCue
from hawedit.v8.team_review import ReviewStore

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_MP4 = ROOT / "tests" / "fixtures" / "kurdish-speech-3cuts.mp4"


def _write_pcm16_wav(path: Path, duration_ms: int, *, amplitude: int = 8000) -> Path:
    n_frames = round(duration_ms * 16_000 / 1_000)
    # Continuous 440 Hz tone so silence_dip_split_ms returns None (forcing -oom- split).
    samples = [
        int(amplitude * math.sin(2.0 * math.pi * 440.0 * i / 16_000.0)) for i in range(n_frames)
    ]
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16_000)
        wf.writeframes(struct.pack(f"<{n_frames}h", *samples))
    return path


# --- #1: DBOS cancel via DBOSClient without triggering DBOS.launch() recovery -----------------


def test_fix01_commit_cancel_run_uses_dbos_client_without_launching_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dbos = pytest.importorskip("dbos")
    db_path = tmp_path / "sys.sqlite"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "CREATE TABLE workflow_status ("
            "workflow_uuid TEXT PRIMARY KEY, status TEXT, executor_id TEXT)"
        )
        conn.execute(
            "INSERT INTO workflow_status VALUES (?, 'PENDING', 'local')",
            ("wf-target",),
        )
        conn.execute(
            "INSERT INTO workflow_status VALUES (?, 'PENDING', 'local')",
            ("wf-other-live",),
        )
        conn.commit()

    monkeypatch.setattr(
        workflow_control,
        "_resolve_system_db_path",
        lambda: (db_path, None),
    )

    cancelled: list[tuple[str, bool]] = []
    destroyed: list[bool] = []

    class _FakeClient:
        def __init__(self, *, system_database_url: str, serializer: object) -> None:
            assert str(db_path) in system_database_url
            assert serializer is not None

        def cancel_workflow(self, workflow_id: str, *, cancel_children: bool = False) -> None:
            cancelled.append((workflow_id, cancel_children))
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    "UPDATE workflow_status SET status='CANCELLED' WHERE workflow_uuid=?",
                    (workflow_id,),
                )
                conn.commit()

        def destroy(self) -> None:
            destroyed.append(True)

    monkeypatch.setattr(dbos, "DBOSClient", _FakeClient)
    monkeypatch.setattr(
        dbos.DBOS,
        "launch",
        classmethod(lambda _cls: (_ for _ in ()).throw(AssertionError("DBOS.launch called"))),
    )

    work_dir = tmp_path / "ep1"
    work_dir.mkdir()
    proposal = workflow_control.CancelRunProposal(
        work_dir=str(work_dir),
        run_id="wf-target",
        valid=True,
        current_status="PENDING",
        violation=None,
    )
    out = workflow_control.commit_cancel_run(
        work_dir,
        proposal,
        approved_by="hawa",
        reason_code=learning.ReasonCode.ACCIDENT,
        confirm=lambda _p: True,
    )
    assert cancelled == [("wf-target", False)]
    assert destroyed == [True]
    assert out["status"] == "CANCELLED"
    # Sibling live PENDING workflow remains untouched (never re-enqueued).
    assert workflow_control._read_workflow_status("wf-other-live") == "PENDING"


# --- #2: read_history skips live in-flight jobs; read_studio_record retries PermissionError ---


def test_fix02_read_history_skips_in_flight_jobs_and_retries_windows_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs_root = tmp_path / "jobs"
    jobs_root.mkdir()
    # Active job folder exists between mkdir() and write_text_atomic(job.json).
    (jobs_root / "job_live_1").mkdir()

    without_skip = studio_history.read_history(jobs_root)
    assert len(without_skip["diagnostics"]) == 1

    with_skip = studio_history.read_history(jobs_root, skip_job_ids={"job_live_1"})
    assert with_skip["available"] is True
    assert with_skip["diagnostics"] == []
    assert with_skip["jobs"] == []

    # read_studio_record retries transient PermissionError on Windows.
    job_dir = jobs_root / "job_done_1"
    job_dir.mkdir()
    (job_dir / "job.json").write_text('{"job_id":"job_done_1"}', encoding="utf-8")
    real_snapshot = studio_artifacts._record_snapshot
    attempts = 0

    def _flaky_snapshot(root: Path, parts: tuple[str, ...]) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PermissionError("file busy during replace")
        return real_snapshot(root, parts)

    monkeypatch.setattr("hawedit.studio_artifacts.os.name", "nt")
    monkeypatch.setattr("hawedit.studio_artifacts.time.sleep", lambda _s: None)
    monkeypatch.setattr(studio_artifacts, "_record_snapshot", _flaky_snapshot)
    snap = studio_artifacts.read_studio_record(jobs_root, "job_done_1", "job")
    assert attempts == 3
    assert snap.document["job_id"] == "job_done_1"


# --- #3 & #14: Shared Wikimedia B-roll cache isolation + skip >25 MB stock candidates ---------


def test_fix03_and_fix14_broll_cache_isolation_and_oversized_candidate_skip(
    tmp_path: Path,
) -> None:
    cache_dir = tmp_path / "broll_cache"
    jpeg_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 5000
    search_payload = json.dumps(
        {
            "query": {
                "pages": {
                    "1": {
                        "title": "File:Oversized_Photo.jpg",
                        "imageinfo": [
                            {
                                "mime": "image/jpeg",
                                "width": 1600,
                                "height": 1000,
                                "thumburl": "https://upload.wikimedia.org/oversized.jpg",
                                "extmetadata": {"LicenseShortName": {"value": "CC-BY-4.0"}},
                            }
                        ],
                    },
                    "2": {
                        "title": "File:Good_Photo.jpg",
                        "imageinfo": [
                            {
                                "mime": "image/jpeg",
                                "width": 1280,
                                "height": 900,
                                "thumburl": "https://upload.wikimedia.org/good.jpg",
                                "extmetadata": {"LicenseShortName": {"value": "CC0"}},
                            }
                        ],
                    },
                }
            }
        }
    ).encode("utf-8")

    def _wm_transport(url: str, body: bytes | None, headers: Any) -> tuple[int, bytes]:
        del body, headers
        if "commons.wikimedia.org/w/api.php" in url:
            return 200, search_payload
        if "oversized.jpg" in url:
            raise broll._BRollSizeLimitError("Response exceeded 25 MB")
        if "good.jpg" in url:
            return 200, jpeg_bytes
        return 404, b""

    cue = VisualCue(
        anchor_word_idx=0,
        duration_ms=2_500,
        layout="broll_pip",
        query_en="podcast studio microphone",
    )

    def _local_vision_tx(url: str, body: bytes | None, headers: Any) -> tuple[int, bytes]:
        if "wikimedia" in url:
            return _wm_transport(url, body, headers)
        return 200, json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "relevant": True,
                                    "score": 0.91,
                                    "has_text_clutter": False,
                                    "reason": "matches studio mic",
                                }
                            )
                        }
                    }
                ]
            }
        ).encode("utf-8")

    errors: list[Exception] = []
    results: list[int] = []

    def _worker() -> None:
        try:
            items, _stats = broll.resolve_visual_cues_to_broll(
                (cue,),
                {0: 3_500},
                duration_ms=10_000,
                cache_dir=cache_dir,
                enable_web_stock=True,
                enable_ai_images=False,
                verify_with_gemini=False,
                verify_with_local_vision=True,
                local_vision_url="http://127.0.0.1:1234",
                local_vision_model="vision-test",
                transport=_local_vision_tx,
            )
            results.append(len(items))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert errors == []
    assert results == [1, 1]
    assert not list(cache_dir.glob("wm_*_cand_*"))

    # #14: Pexels sorts smallest width first and skips >25 MB candidates instead of raising.
    requested_links: list[str] = []
    mp4_bytes = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 20_000
    px_payload = json.dumps(
        {
            "videos": [
                {
                    "video_files": [
                        {
                            "file_type": "video/mp4",
                            "width": 1920,
                            "link": "https://videos.pexels.com/huge_1080p.mp4",
                        },
                        {
                            "file_type": "video/mp4",
                            "width": 720,
                            "link": "https://videos.pexels.com/too_big_720p.mp4",
                        },
                        {
                            "file_type": "video/mp4",
                            "width": 1080,
                            "link": "https://videos.pexels.com/good_1080p.mp4",
                        },
                    ]
                }
            ]
        }
    ).encode("utf-8")

    def _px_transport(url: str, body: bytes | None, headers: Any) -> tuple[int, bytes]:
        del body, headers
        if "api.pexels.com" in url:
            return 200, px_payload
        requested_links.append(url)
        if "too_big_720p.mp4" in url:
            raise broll._BRollSizeLimitError("exceeded 25 MB")
        return 200, mp4_bytes

    px_asset = broll.search_pexels_broll(
        "city skyline",
        tmp_path / "px_cache",
        api_key="test-key",
        transport=_px_transport,
    )
    assert px_asset is not None
    assert requested_links == [
        "https://videos.pexels.com/too_big_720p.mp4",
        "https://videos.pexels.com/good_1080p.mp4",
    ]


# --- #4 & #5: UploadStore.status() releases lock + lowered max_bytes does not block begin() ---


def test_fix04_and_fix05_upload_status_unlocks_and_lowered_max_bytes_preserves_begin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uploads_root = tmp_path / "uploads"
    media_bytes = FIXTURE_MP4.read_bytes()
    store = studio_uploads.UploadStore(uploads_root, max_bytes=len(media_bytes) * 2)
    ticket = store.begin("clip.mp4", len(media_bytes))
    store.receive(ticket["upload_id"], io.BytesIO(media_bytes), len(media_bytes))

    # #4: _validated_source runs OUTSIDE store._lock with allow_fast_large_check=True.
    lock_free_during_validate: list[bool] = []
    fast_flags: list[bool] = []
    real_validate = store._validated_source

    def _spy_validate(
        record: dict[str, Any], *, allow_fast_large_check: bool = False
    ) -> tuple[Path, bool]:
        fast_flags.append(allow_fast_large_check)
        acquired = store._lock.acquire(blocking=False)
        if acquired:
            store._lock.release()
        lock_free_during_validate.append(acquired)
        return real_validate(record, allow_fast_large_check=allow_fast_large_check)

    monkeypatch.setattr(store, "_validated_source", _spy_validate)
    st = store.status(ticket["upload_id"])
    assert st["state"] == "ready"
    assert lock_free_during_validate == [True]
    assert fast_flags == [True]

    # #5: Lowering max_bytes after an older large finalized upload does not break new uploads.
    smaller_store = studio_uploads.UploadStore(uploads_root, max_bytes=1024)
    new_ticket = smaller_store.begin("small.mp4", 512)
    assert new_ticket["size"] == 512


# --- #6: Dead Instagram container (ERROR/EXPIRED) deletes row so retry succeeds ---------------


@pytest.mark.parametrize("dead_status", ["ERROR", "EXPIRED"])
def test_fix06_dead_instagram_container_clears_row_for_retry(
    tmp_path: Path, dead_status: str
) -> None:
    store = ReviewStore(tmp_path / "state")
    bundle = tmp_path / "reel.zip"
    with zipfile.ZipFile(bundle, "w") as zf:
        zf.writestr("reel.mp4", b"video")
        zf.writestr("post.txt", "Ready")
    key = hashlib.sha256(bundle.read_bytes()).hexdigest()
    scores = dict.fromkeys(("opening", "payoff", "meaning", "caption_accuracy", "framing"), 5)
    store.record(key, ("approver", True), {"decision": "approve", "notes": "", "scores": scores})

    class _RetryClient(instagram.InstagramClient):
        def __init__(self) -> None:
            super().__init__("tok")
            self.seq = 0

        def graph(self, route: str, fields: dict[str, str] | None = None) -> dict[str, Any]:
            if route.endswith("/media"):
                self.seq += 1
                return {"id": f"900{self.seq}"}
            if route.endswith("/media_publish"):
                assert fields == {"creation_id": "9002"}
                return {"id": "7777"}
            if route.startswith("9001"):
                return {"status_code": dead_status}
            return {"status_code": "FINISHED"}

        def upload(self, container: str, movie: IO[bytes], size: int) -> None:
            del container, size
            movie.read()

    api = _RetryClient()
    with pytest.raises(instagram.InstagramError, match=dead_status):
        instagram.publish_approved(store, bundle, "15", api)
    # Next retry creates a fresh container 9002 and succeeds cleanly.
    assert instagram.publish_approved(store, bundle, "15", api) == "7777"
    assert api.seq == 2


# --- #7 & #8: Studio UI validates options before saving & clears requestUncertain on 409 ------


def test_fix07_and_fix08_studio_ui_option_validation_and_409_unlock() -> None:
    html = studio_ui.DASHBOARD_HTML
    assert "function saveValidOptions()" in html
    assert html.count("saveValidOptions()") >= 5
    # generate() checks validOptions(opts) before persisting state.request.
    gen_block = html.split("async function generate()", 1)[1].split("function clearPreview()", 1)[0]
    assert "if (!validOptions(opts))" in gen_block
    assert "error.status === 409" in gen_block
    assert "'studio_busy'" in gen_block
    assert "'client_token_conflict'" in gen_block


# --- #9: Crash-cut JSONL tail healed before append on events.jsonl and decisions.jsonl --------


def test_fix09_jsonl_sinks_heal_crash_cut_tail_before_appending(tmp_path: Path) -> None:
    ev_path = tmp_path / "events.jsonl"
    first = events.RunEvent(
        run_id="r1", sequence=1, at_ms=100, stage="ingest", state=events.RunState.STARTED
    )
    second = events.RunEvent(
        run_id="r1", sequence=2, at_ms=200, stage="ingest", state=events.RunState.COMPLETED
    )
    ev_path.write_text(
        json.dumps(first.to_dict()) + '\n{"run_id":"r1","sequence":2,"stage":"ing',
        encoding="utf-8",
    )
    sink = events.JsonlEventSink(ev_path)
    try:
        sink(second)
    finally:
        sink.close()
    loaded = events.read_events(ev_path)
    assert [e.sequence for e in loaded] == [1, 2]

    # Same healing for decisions.jsonl via record_decision_delta.
    dec_path = tmp_path / "decisions.jsonl"
    learning.record_decision_delta(
        tmp_path, "ep1", "cancel_run", learning.DecisionOutcome.REFUSED_INVALID, {"valid": False}
    )
    with dec_path.open("a", encoding="utf-8") as fh:
        fh.write('{"media_id":"ep1","kind":"cancel_run"')
    delta2 = learning.record_decision_delta(
        tmp_path, "ep1", "cancel_run", learning.DecisionOutcome.REFUSED_INVALID, {"valid": False}
    )
    assert delta2.sequence == 2
    assert [d.sequence for d in learning.read_decision_deltas(dec_path)] == [1, 2]


# --- #10: WSL ASR -oom- split accepted by OperationJournal and CheckpointHost/Journal ---------


def test_fix10_asr_oom_split_bound_by_operation_journal_and_checkpoint_host(
    tmp_path: Path,
) -> None:
    parent_wav = _write_pcm16_wav(tmp_path / "seg0.wav", duration_ms=22_000)
    seg = _PreparedSpeechSegment(path=parent_wav, start_ms=0, end_ms=22_000)
    halves = _cut_pcm_oom_halves(seg)
    assert len(halves) == 2
    assert halves[0].path.name == "seg0-oom-00.wav"
    assert halves[1].path.name == "seg0-oom-01.wav"

    parent_sha = hashlib.sha256(parent_wav.read_bytes()).hexdigest()
    binding_doc: dict[str, object] = {
        "source_sha256": "a" * 64,
        "configuration_sha256": "b" * 64,
        "runtime_sha256": "c" * 64,
        "media_id": "oom-test",
        "audio": [
            {
                "path": str(parent_wav.resolve()),
                "sha256": parent_sha,
                "start_ms": 0,
                "end_ms": 22_000,
            }
        ],
    }
    root = tmp_path / "ckpt"
    with OperationJournal(root, binding_doc) as journal:
        op = journal.operation("draft", halves[0].path, halves[0].duration_s)
        assert op["path"] == str(halves[0].path.resolve())
        host = CheckpointHost(journal, {"speech-0": parent_wav})
        client = CheckpointJournal(
            io.BytesIO(), io.BytesIO(), journal.binding_sha256, {parent_wav: "speech-0"}
        )
        client_op = client.operation("draft", halves[0].path, halves[0].duration_s)
        assert client_op["audio_id"] == "speech-0-oom-00"
        req = encode_frame(
            {
                "schema": 1,
                "sequence": 1,
                "binding_sha256": journal.binding_sha256,
                "action": "save",
                "operation": client_op,
                "result": {"text": "کوردی"},
            }
        )
        reply = decode_frame(host.handle(req))
        assert reply["payload"] is None


# --- #11: --cold-open render passes render_critic source clock check --------------------------


def test_fix11_cold_open_passes_render_critic_duration_check() -> None:
    import cv2

    cap = cv2.VideoCapture(str(FIXTURE_MP4))
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS))
        dur_ms = int(round(float(cap.get(cv2.CAP_PROP_FRAME_COUNT)) * 1000.0 / fps))
    finally:
        cap.release()

    cold_ms = 800
    body_ms = dur_ms - cold_ms
    edit_plan = VisualEditPlan(
        version=CURRENT_PLAN_VERSION,
        clip_id="cold_test",
        media_id="cold_test",
        media_sha256=hashlib.sha256(FIXTURE_MP4.read_bytes()).hexdigest(),
        brief=EditorialBrief(
            viewer_takeaway="test",
            content_type=ContentType.PODCAST,
            target_duration_ms=(1000, dur_ms),
            protected_regions=(),
            relation_ids=("r1",),
        ),
        config=EffectiveConfiguration.resolve(
            content_type="podcast",
            caption_style="line",
            reframe_mode="static",
            silence_threshold_ms=500,
            silence_target_gap_ms=150,
            punch_in_cadence_ms=0,
            eased_push=False,
            two_person_split="never",
            keyword_emphasis=False,
            fps=fps,
        ),
        time_mapping=SourceTimeMapping(
            clip_in_ms=0,
            clip_out_ms=dur_ms,
            retained_intervals_ms=((0, body_ms),),
        ),
        shot_cuts_ms=(),
        punch_in_ms=(),
        speaker_turns=(),
        sentences=(),
        relation_ids=("r1",),
    )
    cold_sent = Sentence(words=(Word("سڵاو.", body_ms, body_ms + 300, 0.95),), complete=True)
    body_sent = Sentence(words=(Word("کوردی.", 0, 300, 0.95),), complete=True)
    spans = (
        AssemblySpan(
            span_index=0,
            source_in_ms=body_ms,
            source_out_ms=dur_ms,
            duration_ms=cold_ms,
            sentences=(cold_sent,),
            role="cold_open",
        ),
        AssemblySpan(
            span_index=1,
            source_in_ms=0,
            source_out_ms=body_ms,
            duration_ms=body_ms,
            sentences=(body_sent,),
            role="body",
        ),
    )
    ctx = RenderedSequenceContext(
        render_path=FIXTURE_MP4,
        duration_ms=dur_ms,
        fps=fps,
        source_video_path=FIXTURE_MP4,
        expected_sha256=hashlib.sha256(FIXTURE_MP4.read_bytes()).hexdigest(),
        assembly_spans=spans,
        edit_plan=edit_plan,
        edl_min_duration_ms=1_000,
    )
    res = inspect_rendered_sequence(ctx, claim_all_clear=True)
    assert not res.has_critical_defects
    assert not res.all_clear_refused


# --- #12: reframe.stabilize() does not teleport back to old shot cut on later outlier ---------


def test_fix12_reframe_stabilize_ignores_stale_shot_cut_on_later_outlier() -> None:
    points = (
        reframe.FocusPoint(0, 500),
        reframe.FocusPoint(1_000, 505),  # shot cut at 1000ms, speaker still near 500
        reframe.FocusPoint(2_000, 502),
        reframe.FocusPoint(4_000, 500),
        reframe.FocusPoint(4_040, 1_100),  # single-frame outlier 3s after cut
        reframe.FocusPoint(4_080, 500),
    )
    keyframes = reframe.stabilize(points, dead_zone_px=40, settle_ms=400, shot_cuts_ms=(1_000,))
    assert keyframes == (reframe.FocusPoint(0, 500), reframe.FocusPoint(4_080, 500))


# --- #13: Partially protected filler produces non-overlapping words valid for SRT -------------


def test_fix13_partially_protected_filler_produces_non_overlapping_srt_words() -> None:
    words = (
        Word("سڵاو", 0, 400, 0.95),
        Word("یانی", 500, 1_300, 0.95),
        Word("گرنگە", 1_350, 1_800, 0.95),
    )
    tightened, _removed = silence.tighten_silence(
        words,
        threshold_ms=400,
        target_gap_ms=100,
        filler_tokens={"یانی"},
        protected_intervals=((500, 800),),
    )
    for earlier, later in itertools.pairwise(tightened):
        assert earlier.end_ms <= later.start_ms
    srt = build_srt((Sentence(words=tightened, complete=True),), clip_in_ms=0)
    assert "گرنگە" in srt


# --- #15: Gemini clean-mode editorial polish omits maxOutputTokens ----------------------------


def test_fix15_gemini_clean_mode_polish_omits_max_output_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_bodies: list[dict[str, Any]] = []

    def _tx(url: str, body: bytes | None, headers: Any) -> tuple[int, bytes]:
        del url, headers
        assert body is not None
        captured_bodies.append(json.loads(body.decode("utf-8")))
        return 200, json.dumps(
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "hook_title_ckb": "نهێنی سەرکەوتن",
                                            "word_repairs": [],
                                            "emphasis_word_indices": [],
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            }
        ).encode("utf-8")

    monkeypatch.setattr(editorial_polish, "read_credential", lambda _k: "test-key")
    words = (
        Word("ئەمە", 0, 500, 0.95),
        Word("نهێنی", 500, 1000, 0.95),
        Word("سەرکەوتنە.", 1000, 1600, 0.95),
    )
    editorial_polish.polish_clip_editorial_ckb(
        words,
        duration_ms=1600,
        backend="gemini",
        include_cards=False,
        include_visual_cues=False,
        transport=_tx,
    )
    assert len(captured_bodies) == 1
    assert "maxOutputTokens" not in captured_bodies[0]["generationConfig"]


# --- #16: windows_security.create_private_directory sets explicit O:<sid> & cleans up ---------


def test_fix16_windows_private_directory_sets_explicit_owner_sid_and_cleans_up_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_sddl: list[str] = []

    class _FakeAdvapi:
        def ConvertStringSecurityDescriptorToSecurityDescriptorW(
            self, sddl: str, _rev: int, _desc: object, _size: object
        ) -> int:
            seen_sddl.append(sddl)
            return 1

    class _FakeKernel:
        def CreateDirectoryW(self, path_str: str, _attrs: object) -> int:
            Path(path_str).mkdir()
            return 1

        def LocalFree(self, _ptr: object) -> int:
            return 0

    monkeypatch.setattr(
        windows_security, "_windows_libraries", lambda: (_FakeAdvapi(), _FakeKernel())
    )
    monkeypatch.setattr(windows_security, "_current_user_sid", lambda: "S-1-5-21-1000")
    monkeypatch.setattr(
        windows_security,
        "assert_private_windows_path",
        lambda _p, *, require_protected: (_ for _ in ()).throw(
            windows_security.WindowsSecurityError("simulated mismatch")
        ),
    )

    target = tmp_path / "priv"
    with pytest.raises(windows_security.WindowsSecurityError, match="simulated mismatch"):
        windows_security.create_private_directory(target)
    assert seen_sddl and seen_sddl[0].startswith("O:S-1-5-21-1000D:P")
    assert not target.exists()


# --- #17: visual_aware repo-local resolution + startup preflight ------------------------------


def test_fix17_visual_aware_checks_cwd_models_and_preflights_before_asr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vc_dir = tmp_path / "models" / "MCG-NJU__VideoChat3-4B"
    vc_dir.mkdir(parents=True)
    (vc_dir / "config.json").write_text("{}", encoding="utf-8")
    rel = Path("Scripts/python.exe") if os.name == "nt" else Path("bin/python")
    py_exe = tmp_path / ".gpu-visual-venv" / rel
    py_exe.parent.mkdir(parents=True)
    py_exe.write_bytes(b"")

    monkeypatch.delenv("HAWEDIT_VIDEOCHAT3_DIR", raising=False)
    monkeypatch.delenv("HAWEDIT_TIMELENS2_DIR", raising=False)
    monkeypatch.delenv("HAWEDIT_GPU_PYTHON", raising=False)
    monkeypatch.chdir(tmp_path)
    vc_ok, _tl_ok, py_ok = visual_aware.resolve_local_visual_models()
    assert vc_ok == vc_dir
    assert py_ok == py_exe

    # Preflight aborts compile_v8_episode BEFORE asr_runner executes when local VLM is missing.
    monkeypatch.setattr(
        episode,
        "preflight_local_video_awareness",
        lambda **_kw: (_ for _ in ()).throw(visual_aware.VisualAwareError("no local VLM")),
    )
    asr_called = False

    def _boom_asr(_src: Path, _work: Path) -> Any:
        nonlocal asr_called
        asr_called = True
        raise AssertionError("ASR must not run after VLM preflight fails")

    with pytest.raises(visual_aware.VisualAwareError, match="no local VLM"):
        episode.compile_v8_episode(
            FIXTURE_MP4,
            tmp_path / "ep_out",
            use_omni_asr=True,
            config=episode.V8EpisodeConfig(enable_asd=False, enable_local_vlm=True),
            asr_runner=_boom_asr,
        )
    assert not asr_called

    # Preflight also runs at start of compile_v8_clip.
    monkeypatch.setattr(
        compiler,
        "preflight_local_video_awareness",
        lambda **_kw: (_ for _ in ()).throw(visual_aware.VisualAwareError("no local VLM")),
    )
    with pytest.raises(visual_aware.VisualAwareError, match="no local VLM"):
        compiler.compile_v8_clip(
            source_mp4=FIXTURE_MP4,
            clip_id="clip-1",
            clip_in_ms=0,
            clip_out_ms=2_000,
            words=(Word("سڵاو", 0, 500, 0.9),),
            out_dir=tmp_path / "clip_out",
            config=compiler.V8CompileConfig(enable_asd=False, enable_local_vlm=True),
        )


# --- #18: Retention calibration exports real laughter_payoff and visual_motion ----------------


def test_fix18_story_editor_emits_all_five_calibration_features(tmp_path: Path) -> None:
    block_tokens = [
        ["بۆچی", "لە", "ڕاستیدا", "ئەم", "نهێنییە", "ژیانت", "دەگۆڕێت", "زۆر", "گرنگە"],
        [f"بەهێز{i}" for i in range(8)] + ["دەبێت"],
        [f"بەهێزب{i}" for i in range(8)] + ["دەکات"],
        [f"بەهێزج{i}" for i in range(8)] + ["هەیە"],
        ["لە", "کۆتاییدا", "ئەم", "بیرۆکەیە", "ژیان", "تەواو", "دروست", "باش", "دەکات"],
    ]
    words_list: list[Word] = []
    cursor = 0
    for toks in block_tokens:
        for tok in toks:
            words_list.append(Word(tok, cursor, cursor + 550, 0.95))
            cursor += 600
        cursor += 900
    words = tuple(words_list)

    def _tx(_url: str, _body: bytes | None, _headers: Any) -> tuple[int, str]:
        payload = {
            "stories": [
                {
                    "story_id": "cal-1",
                    "hook_title_ckb": "بۆچی ئەم نهێنییە ژیانت دەگۆڕێت",
                    "keep_block_ids": [0, 1, 2, 3, 4],
                    "cold_open_block_id": -1,
                    "stat_cues": [],
                    "rationale_ckb": "تەواو",
                    "viral_score": 0.85,
                }
            ]
        }
        return 200, json.dumps({"choices": [{"message": {"content": json.dumps(payload)}}]})

    recipes = story_editor.plan_local_block_multicut_stories(
        words,
        max_stories=1,
        min_duration_ms=20_000,
        max_duration_ms=50_000,
        visual_motion_by_block=[0.82] * 5,
        model_id="local-test",
        transport=_tx,
    )
    assert len(recipes) == 1
    cal = dict(recipes[0].calibration_features)
    assert set(cal) == set(retention_loop.CALIBRATION_WEIGHT_KEYS)
    assert cal["visual_motion"] == pytest.approx(0.82, abs=0.01)

    manifest = tmp_path / "episode.v8.json"
    clip_sha = "f" * 64
    manifest.write_text(
        json.dumps(
            {
                "clips": [
                    {
                        "clip_id": "c1",
                        "clip_sha256": clip_sha,
                        "research_metrics": {
                            "retention_rubric": dict(recipes[0].retention_rubric),
                            "calibration_features": cal,
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    feats = retention_loop.extract_manifest_features([manifest])
    assert feats[clip_sha]["visual_motion"] == pytest.approx(0.82, abs=0.01)
    assert feats[clip_sha]["laughter_payoff"] == cal["laughter_payoff"]


# --- #19 & #20: Windows lock fails fast on EINVAL + shared stream_bound_file ------------------


def test_fix19_and_fix20_windows_lock_fails_fast_and_stream_bound_file_shared(
    tmp_path: Path,
) -> None:
    sleeps: list[float] = []
    fake_msvcrt = types.SimpleNamespace(
        LK_NBLCK=1,
        LK_UNLCK=2,
        locking=lambda _fd, _mode, _n: (_ for _ in ()).throw(
            OSError(errno.EINVAL, "locking unsupported")
        ),
    )
    lock_path = tmp_path / "fast.lock"
    with (
        pytest.raises(models.CheckpointIntegrityError, match="cannot acquire"),
        atomic_fs.exclusive_file_lock(
            lock_path,
            label="checkpoint lock",
            error_cls=models.CheckpointIntegrityError,
            windows_host=True,
            import_module=lambda _name: fake_msvcrt,
            sleep=sleeps.append,
        ),
    ):
        pytest.fail("permanent EINVAL must not enter lock body")
    assert sleeps == []

    # #20: stream_bound_file verifies content and supports require_single_link toggle.
    sample = tmp_path / "payload.bin"
    sample.write_bytes(b"hello-bound")
    seen: list[bytes] = []
    size = atomic_fs.stream_bound_file(
        sample, "payload", seen.append, max_bytes=64, error_cls=ValueError
    )
    assert size == len(b"hello-bound")
    assert b"".join(seen) == b"hello-bound"

    link_path = tmp_path / "payload.hardlink"
    os.link(sample, link_path)
    with pytest.raises(ValueError, match="non-hardlinked"):
        atomic_fs.read_bound_file(link_path, "payload", max_bytes=64, error_cls=ValueError)
    assert (
        atomic_fs.read_bound_file(
            link_path,
            "payload",
            max_bytes=64,
            error_cls=ValueError,
            require_single_link=False,
        )
        == b"hello-bound"
    )
    assert time.monotonic() > 0
