"""Regression test suite for all 19 repro-proven bugs in Track 3 (#504: web/sec/NLE/concurrency).

Covers every P0 (1-5), P1 (1-8), and P2 (1-6) defect with real multi-threaded concurrency,
live loopback HTTP/subprocess transport checks, strict archive/SSRF/HTML/path guards, and
structural NLE validation across all 5 frame rates and 3 export formats.
"""

from __future__ import annotations

import base64
import concurrent.futures
import http.server
import json
import os
import random
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from contextlib import suppress
from fractions import Fraction
from pathlib import Path
from typing import Any, Literal, cast

import cv2
import numpy as np
import pytest

from hawedit import atomic_fs, web
from hawedit.http_transport import validate_local_endpoint_url
from hawedit.v8 import broll, collections, delivery_pack, doctor, post_compile, style_cloner
from hawedit.v8.delivery_pack import ClientDeliveryPack, _rel_href, write_client_review_html
from hawedit.v8.nle_export import (
    NLECameraPunch,
    NLEExportError,
    NLEJLCutOffset,
    _build_fcp7_xml,
    _ClipNLEModel,
    _compute_audio_ms_bounds,
    _SubtitleCue,
    export_nle_project,
)
from hawedit.v8.story_editor import VisualCue

# ---------------------------------------------------------------------------
# P0-1: Windows replace_atomic retry budget/jitter + broll/delivery/collections
# ---------------------------------------------------------------------------


def test_p0_1_windows_replace_atomic_concurrent_writers_and_readers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. 16 concurrent writers x 25 write_text_atomic + 4 concurrent readers (400 writes).
    target = tmp_path / "hot.json"
    target.write_text('{"v": 0}\n', encoding="utf-8")
    errors: list[tuple[str, str]] = []
    err_lock = threading.Lock()
    stop_readers = threading.Event()
    barrier = threading.Barrier(16)

    def _reader() -> None:
        while not stop_readers.is_set():
            with suppress(OSError):
                _ = target.read_text(encoding="utf-8")
            time.sleep(0.001)

    readers = [threading.Thread(target=_reader, daemon=True) for _ in range(4)]
    for rt in readers:
        rt.start()

    def _writer(tid: int) -> None:
        barrier.wait()
        for it in range(25):
            try:
                atomic_fs.write_text_atomic(target, json.dumps({"tid": tid, "it": it}) + "\n")
            except Exception as exc:  # pragma: no cover
                with err_lock:
                    errors.append((type(exc).__name__, str(exc)))

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            list(pool.map(_writer, range(16)))
    finally:
        stop_readers.set()
        for rt in readers:
            rt.join(timeout=2.0)

    assert errors == [], f"write_text_atomic failed under concurrency: {errors[:3]}"
    assert isinstance(json.loads(target.read_text(encoding="utf-8")), dict)

    # 2. Pure 16-thread replace_atomic burst (800 replaces).
    target2 = tmp_path / "hot_replace.bin"
    target2.write_bytes(b"init")
    rep_errors: list[tuple[str, str]] = []
    barrier2 = threading.Barrier(16)

    def _replacer(tid: int) -> None:
        barrier2.wait()
        for it in range(50):
            stg = tmp_path / f".stg_{tid}_{it}.tmp"
            stg.write_bytes(f"t{tid}-{it}".encode())
            try:
                atomic_fs.replace_atomic(stg, target2)
            except Exception as exc:  # pragma: no cover
                stg.unlink(missing_ok=True)
                with err_lock:
                    rep_errors.append((type(exc).__name__, str(exc)))

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(_replacer, range(16)))
    assert rep_errors == [], f"replace_atomic failed under concurrency: {rep_errors[:3]}"

    # 3. Retry budget survives >8 transient WinError 32/33 sharing violations.
    src3 = tmp_path / "retry_src.bin"
    dst3 = tmp_path / "retry_dst.bin"
    src3.write_bytes(b"survived")
    calls = 0
    real_replace = os.replace

    class _WinSharingError(OSError):
        winerror: int = 32

    def _transient_replace(s: os.PathLike[str], d: os.PathLike[str]) -> None:
        nonlocal calls
        calls += 1
        if calls <= 20:
            raise _WinSharingError("sharing violation")
        real_replace(s, d)

    with monkeypatch.context() as mp:
        mp.setattr(os, "name", "nt")
        mp.setattr(os, "replace", _transient_replace)
        mp.setattr("hawedit.atomic_fs.time.sleep", lambda _s: None)
        atomic_fs.replace_atomic(src3, dst3)
    assert calls == 21
    assert dst3.read_bytes() == b"survived"


def test_p0_1_broll_delivery_collections_use_replace_atomic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. broll._stage_file_atomic under 16 concurrent threads.
    src = tmp_path / "source_clip.mp4"
    src.write_bytes(b"\x00" * 32768)
    dst = tmp_path / "staged_clip.mp4"
    stage_errs: list[tuple[str, str]] = []
    err_lock = threading.Lock()
    bar = threading.Barrier(16)

    def _stager(_tid: int) -> None:
        bar.wait()
        for _ in range(25):
            try:
                broll._stage_file_atomic(src, dst)
            except Exception as exc:  # pragma: no cover
                with err_lock:
                    stage_errs.append((type(exc).__name__, str(exc)))

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(_stager, range(16)))
    assert stage_errs == [], f"broll._stage_file_atomic failed: {stage_errs[:3]}"

    # 2. delivery_pack.write_social_handoff under 16 concurrent threads.
    dp_dir = tmp_path / "dp"
    dp_dir.mkdir()
    mp4_dp = dp_dir / "reel.v8.mp4"
    srt_dp = dp_dir / "reel.v8.srt"
    cov_dp = dp_dir / "reel.v8.cover.png"
    mp4_dp.write_bytes(b"\x00" * 1024)
    srt_dp.write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n", encoding="utf-8")
    cov_dp.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    dp_errs: list[tuple[str, str]] = []
    bar_dp = threading.Barrier(16)

    def _dp_worker(tid: int) -> None:
        bar_dp.wait()
        for _ in range(15):
            try:
                delivery_pack.write_social_handoff(mp4_dp, srt_dp, cov_dp, f"post {tid}")
            except Exception as exc:  # pragma: no cover
                with err_lock:
                    dp_errs.append((type(exc).__name__, str(exc)))

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(_dp_worker, range(16)))
    assert dp_errs == [], f"write_social_handoff failed: {dp_errs[:3]}"

    # 3. collections.stitch_collection_compilation publishes via replace_atomic.
    cdir = tmp_path / "col"
    cdir.mkdir()
    c1 = cdir / "c1.v8.mp4"
    c2 = cdir / "c2.v8.mp4"
    c1.write_bytes(b"clip1")
    c2.write_bytes(b"clip2")
    col = collections.ThematicCollection(
        collection_id="series-01",
        title_ckb="زنجیرە",
        shared_terms=("تەکنەلۆجیا",),
        clips=(
            collections.CollectionClipRef("c1", cdir, c1, "h1", 3000, frozenset({"تەکنەلۆجیا"})),
            collections.CollectionClipRef("c2", cdir, c2, "h2", 3000, frozenset({"تەکنەلۆجیا"})),
        ),
        series_labels_ckb=("بەشی ١/٢", "بەشی ٢/٢"),
        hashtags=("#کوردی",),
        total_duration_ms=6000,
    )
    replace_calls: list[tuple[Path, Path]] = []
    orig_replace = atomic_fs.replace_atomic

    def _spy_replace(s: Path, d: Path) -> None:
        replace_calls.append((s, d))
        orig_replace(s, d)

    def _fake_run(cmd: list[str], **_kw: Any) -> Any:
        Path(cmd[-1]).write_bytes(b"stitched-mp4")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(collections, "replace_atomic", _spy_replace)
    monkeypatch.setattr("hawedit.v8.collections.subprocess.run", _fake_run)
    out_mp4 = cdir / "stitched.mp4"
    fake_ff = cdir / "ffmpeg.exe"
    fake_ff.write_bytes(b"ff")
    collections.stitch_collection_compilation(col, out_mp4, ffmpeg=fake_ff)
    assert len(replace_calls) == 1
    assert replace_calls[0][1] == out_mp4
    assert out_mp4.read_bytes() == b"stitched-mp4"


# ---------------------------------------------------------------------------
# P0-2: _clip_mutation_lock held through sha256_file & _update_v8_report_doc
# ---------------------------------------------------------------------------


def test_p0_2_clip_revise_and_mutations_hold_lock_through_report_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hawedit.v8.compiler as comp_mod
    import hawedit.v8.delivery_pack as dp_mod
    import hawedit.v8.nle_export as nle_mod

    jobs_dir = tmp_path / "jobs"
    job_id = "job-1700000000001-race1234"
    clip_id = "clip01"
    v8_dir = jobs_dir / job_id / "v8"
    v8_dir.mkdir(parents=True)
    mp4 = v8_dir / f"{clip_id}.v8.mp4"
    mp4.write_bytes(b"INIT_MP4_BYTES")
    report = {
        "engine": "v8",
        "episode_manifest": {"clips": [{"clip_id": clip_id, "delivery_dir": "v8"}]},
        "v8_episode": {
            "clips": {clip_id: {"mp4": f"v8/{clip_id}.v8.mp4"}},
            "clip_meta": {clip_id: {"revision": 1, "hook_title_ckb": "INIT"}},
        },
    }
    (jobs_dir / job_id / "report.json").write_text(json.dumps(report), encoding="utf-8")

    jm = web.JobManager(jobs_dir=jobs_dir, create_dir=True)
    monkeypatch.setattr(web, "JOB_MANAGER", jm)

    t1_in_sha = threading.Event()
    t2_tried_start = threading.Event()
    orig_sha = atomic_fs.sha256_file
    orig_read_safe = web._read_safe_job_file_bytes
    orig_update = web.HawEditWebHandler._update_v8_report_doc
    lock_states_in_update: list[bool] = []
    report_read_lock_states: list[bool] = []

    class _FakeRemuxRes:
        def __init__(self, mp4_path: Path) -> None:
            self.mp4_path = mp4_path
            self.grill_passed = True
            self.repairs_applied: list[Any] = []
            self.wall_seconds = 0.01

    class _FakeMasterRes:
        def __init__(self, mp4_path: Path) -> None:
            self.mp4_path = mp4_path
            self.grill_passed = True
            self.render_tier = "master"
            self.width = 1080
            self.height = 1920
            self.broll_count = 0
            self.wall_seconds = 0.01

    def _fake_remux(
        mp4_path: Path, _repairs: Any, *, hook_title_ckb: str | None = None, **_kw: Any
    ) -> Any:
        if hook_title_ckb == "HOOK_A":
            mp4_path.write_bytes(b"MP4_BYTES_FOR_HOOK_A")
        else:
            mp4_path.write_bytes(b"MP4_BYTES_FOR_HOOK_B")
        return _FakeRemuxRes(mp4_path)

    def _gated_sha(p: Path) -> str:
        if p.read_bytes() == b"MP4_BYTES_FOR_HOOK_A":
            t1_in_sha.set()
            # Give HOOK_B time to arrive; if lock is held, HOOK_B MUST block until we finish.
            t2_tried_start.wait(timeout=0.4)
        return orig_sha(p)

    def _spy_read_safe(
        jobs_root: Path,
        jid: str,
        rel_parts: tuple[str, ...],
        *,
        max_bytes: int,
    ) -> tuple[bytes, str]:
        if rel_parts == ("report.json",):
            with jm._save_locks_guard:
                slk = jm._save_locks.get(jid)
                report_read_lock_states.append(bool(slk is not None and slk.locked()))
        return orig_read_safe(jobs_root, jid, rel_parts, max_bytes=max_bytes)

    def _spy_update(self: Any, *args: Any, **kwargs: Any) -> Any:
        with jm._save_locks_guard:
            clk = jm._clip_locks.get((job_id, clip_id))
            lock_states_in_update.append(bool(clk is not None and clk.locked()))
        return orig_update(self, *args, **kwargs)

    monkeypatch.setattr(comp_mod, "remux_v8_clip_subtitles", _fake_remux)
    monkeypatch.setattr(
        comp_mod,
        "export_v8_clip_master",
        lambda mp4_p, **_kw: (mp4_p.write_bytes(b"MASTER_BYTES"), _FakeMasterRes(mp4_p))[1],
    )
    monkeypatch.setattr(
        dp_mod,
        "extract_v8_cover_png",
        lambda _mp4, out_png, **_kw: (
            out_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16),
            out_png,
        )[1],
    )
    monkeypatch.setattr(
        nle_mod,
        "export_nle_project",
        lambda _mp4, **_kw: (
            (v8_dir / f"{clip_id}.premiere.xml").write_text("<xmeml/>", encoding="utf-8"),
            nle_mod.NLEExportResult(clip_id, "premiere", v8_dir / f"{clip_id}.premiere.xml", 1, 1),
        )[1],
    )
    monkeypatch.setattr(web, "sha256_file", _gated_sha)
    monkeypatch.setattr(web, "_read_safe_job_file_bytes", _spy_read_safe)
    monkeypatch.setattr(web.HawEditWebHandler, "_update_v8_report_doc", _spy_update)

    srv = web.ThreadingTCPServer(("127.0.0.1", 0), web.HawEditWebHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:

        def _post(path: str, body_dict: dict[str, Any]) -> dict[str, Any]:
            raw = json.dumps(body_dict).encode()
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}",
                data=raw,
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Content-Type": "application/json",
                    "Content-Length": str(len(raw)),
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return cast(dict[str, Any], json.loads(resp.read().decode()))

        thread_errors: list[BaseException] = []

        def _run1() -> None:
            try:
                _post(
                    f"/api/jobs/{job_id}/clips/{clip_id}/revise",
                    {"hook_title_ckb": "HOOK_A", "enable_grill": False},
                )
            except BaseException as exc:
                thread_errors.append(exc)

        def _run2() -> None:
            try:
                assert t1_in_sha.wait(timeout=3.0)
                t2_tried_start.set()
                _post(
                    f"/api/jobs/{job_id}/clips/{clip_id}/revise",
                    {"hook_title_ckb": "HOOK_B", "enable_grill": False},
                )
            except BaseException as exc:
                thread_errors.append(exc)

        tr1 = threading.Thread(target=_run1)
        tr2 = threading.Thread(target=_run2)
        tr1.start()
        tr2.start()
        tr1.join(timeout=5.0)
        tr2.join(timeout=5.0)
        assert not thread_errors, f"Concurrent /revise raised: {thread_errors!r}"

        final_bytes = mp4.read_bytes()
        final_report = json.loads((jobs_dir / job_id / "report.json").read_text(encoding="utf-8"))
        cmeta = final_report["v8_episode"]["clip_meta"][clip_id]
        expected_hook = "HOOK_B" if final_bytes == b"MP4_BYTES_FOR_HOOK_B" else "HOOK_A"
        assert cmeta["hook_title_ckb"] == expected_hook
        assert cmeta["sha256"] == orig_sha(mp4)

        # Verify all 3 remaining handlers hold _clip_mutation_lock during _update_v8_report_doc.
        _post(
            f"/api/jobs/{job_id}/clips/{clip_id}/export-master",
            {"resolution": "1080p", "enable_grill": False},
        )
        _post(f"/api/jobs/{job_id}/clips/{clip_id}/cover", {"at_seconds": 0.5})
        _post(f"/api/jobs/{job_id}/clips/{clip_id}/export-nle", {"format": "premiere"})
        req_get = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/jobs/{job_id}/clips/{clip_id}/artifacts/premiere_xml",
            headers={"Host": f"127.0.0.1:{port}"},
            method="GET",
        )
        with urllib.request.urlopen(req_get, timeout=5.0) as resp:
            assert resp.status == 200
            assert b"<xmeml/>" in resp.read()
        assert len(lock_states_in_update) == 5
        assert all(lock_states_in_update), (
            f"_clip_mutation_lock was NOT held during _update_v8_report_doc: "
            f"{lock_states_in_update}"
        )
        assert len(report_read_lock_states) >= 11
        assert all(report_read_lock_states), (
            f"_job_save_lock was NOT held during report.json reads: {report_read_lock_states}"
        )
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


# ---------------------------------------------------------------------------
# P0-3: JobManager refcounted locks prevent split-brain under job eviction
# ---------------------------------------------------------------------------


def test_p0_3_job_manager_refcounted_locks_prevent_eviction_split_brain(tmp_path: Path) -> None:
    jm = web.JobManager(jobs_dir=tmp_path / "jobs", create_dir=True)
    target_job_id = "job-1000000000000-target01"
    clip_id = "clip01"
    with jm._lock:
        jm._jobs[target_job_id] = web.JobInfo(
            job_id=target_job_id,
            source="src.mp4",
            status="completed",
            stage="delivery",
            stage_index=6,
            progress_percent=100,
            created_at=1.0,
            updated_at=1.0,
            headline="h",
        )
        for i in range(web._MAX_IN_MEMORY_COMPLETED_JOBS):
            jid = f"job-1000000000{i:03d}-fill{i:04d}"
            jm._jobs[jid] = web.JobInfo(
                job_id=jid,
                source="src.mp4",
                status="completed",
                stage="delivery",
                stage_index=6,
                progress_percent=100,
                created_at=100.0 + i,
                updated_at=100.0 + i,
                headline="h",
            )

    # 1. Clip lock mutual exclusion across concurrent eviction.
    a_entered = threading.Event()
    evicted = threading.Event()
    b_entered_while_a_active = False
    a_active = False
    state_lock = threading.Lock()

    def _thread_a() -> None:
        nonlocal a_active
        with jm._clip_mutation_lock(target_job_id, clip_id):
            with state_lock:
                a_active = True
            a_entered.set()
            assert evicted.wait(timeout=2.0)
            # Stay inside critical section briefly so Thread B definitely contends on the lock.
            threading.Event().wait(0.08)
            with state_lock:
                a_active = False

    def _thread_b() -> None:
        nonlocal b_entered_while_a_active
        assert evicted.wait(timeout=2.0)
        with jm._clip_mutation_lock(target_job_id, clip_id), state_lock:
            if a_active:
                b_entered_while_a_active = True

    ta = threading.Thread(target=_thread_a)
    tb = threading.Thread(target=_thread_b)
    ta.start()
    assert a_entered.wait(timeout=2.0)
    with jm._lock:
        extra_jid = "job-1000000099999-trigger1"
        jm._jobs[extra_jid] = web.JobInfo(
            job_id=extra_jid,
            source="src.mp4",
            status="completed",
            stage="delivery",
            stage_index=6,
            progress_percent=100,
            created_at=9999.0,
            updated_at=9999.0,
            headline="h",
        )
        jm._prune_completed_locked()
    assert target_job_id not in jm._jobs
    tb.start()
    evicted.set()
    ta.join(timeout=3.0)
    tb.join(timeout=3.0)
    assert not b_entered_while_a_active, "_clip_mutation_lock split-brain after eviction!"
    assert (target_job_id, clip_id) not in jm._clip_locks
    assert (target_job_id, clip_id) not in jm._clip_lock_refs

    # 2. Save lock mutual exclusion across concurrent _remove_job_locked (no persisting_counts).
    target_job_id2 = "job-1000000000000-target02"
    with jm._lock:
        jm._jobs[target_job_id2] = web.JobInfo(
            job_id=target_job_id2,
            source="src.mp4",
            status="completed",
            stage="delivery",
            stage_index=6,
            progress_percent=100,
            created_at=2.0,
            updated_at=2.0,
            headline="h",
        )

    sa_entered = threading.Event()
    sevicted = threading.Event()
    sb_overlap = False
    sa_active = False

    def _save_a() -> None:
        nonlocal sa_active
        with jm._job_save_lock(target_job_id2):
            with state_lock:
                sa_active = True
            sa_entered.set()
            assert sevicted.wait(timeout=2.0)
            threading.Event().wait(0.08)
            with state_lock:
                sa_active = False

    def _save_b() -> None:
        nonlocal sb_overlap
        assert sevicted.wait(timeout=2.0)
        with jm._job_save_lock(target_job_id2), state_lock:
            if sa_active:
                sb_overlap = True

    tsa = threading.Thread(target=_save_a)
    tsb = threading.Thread(target=_save_b)
    tsa.start()
    assert sa_entered.wait(timeout=2.0)
    with jm._lock:
        jm._remove_job_locked(target_job_id2)
    tsb.start()
    sevicted.set()
    tsa.join(timeout=3.0)
    tsb.join(timeout=3.0)
    assert not sb_overlap, "_job_save_lock split-brain after eviction!"
    assert target_job_id2 not in jm._save_locks
    assert target_job_id2 not in jm._save_lock_refs


# ---------------------------------------------------------------------------
# P0-4: Ambient HTTP_PROXY must NOT hijack loopback traffic or leak Auth headers
# ---------------------------------------------------------------------------


def test_p0_4_open_without_redirects_bypasses_ambient_proxy_for_loopback() -> None:
    proxy_seen: list[bytes] = []
    target_hits: list[str] = []

    psock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    psock.bind(("127.0.0.1", 0))
    psock.listen(1)
    pport = psock.getsockname()[1]

    def _accept_proxy() -> None:
        try:
            psock.settimeout(2.5)
            conn, _ = psock.accept()
            with conn:
                proxy_seen.append(conn.recv(4096))
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nPROXY")
        except OSError:
            pass
        finally:
            psock.close()

    class _TargetHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            target_hits.append(self.path)
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

    target_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TargetHandler)
    tport = target_srv.server_port
    tt = threading.Thread(target=target_srv.serve_forever, daemon=True)
    pt = threading.Thread(target=_accept_proxy, daemon=True)
    tt.start()
    pt.start()
    try:
        src_root = str(Path(__file__).resolve().parents[1] / "src")
        env = dict(os.environ)
        env["HTTP_PROXY"] = f"http://127.0.0.1:{pport}"
        env["HTTPS_PROXY"] = f"http://127.0.0.1:{pport}"
        env.pop("NO_PROXY", None)
        env.pop("no_proxy", None)
        code = (
            "import sys, urllib.request; "
            f"sys.path.insert(0, {src_root!r}); "
            "from hawedit.http_transport import open_without_redirects; "
            f"req = urllib.request.Request('http://127.0.0.1:{tport}/v1/models', "
            "headers={'Authorization': 'Bearer SECRET-TOKEN'}); "
            "resp = open_without_redirects(req, timeout=3.0); "
            "print(resp.status, resp.read().decode())"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert proc.returncode == 0, f"subprocess failed: {proc.stderr}"
        assert '{"ok": true}' in proc.stdout
        assert target_hits == ["/v1/models"]
        assert proxy_seen == [], f"Loopback request leaked to ambient HTTP_PROXY: {proxy_seen}"
    finally:
        target_srv.shutdown()
        target_srv.server_close()
        tt.join(timeout=2.0)
        pt.join(timeout=3.0)


# ---------------------------------------------------------------------------
# P0-5: _build_fcp7_xml file_id must sanitize XML 1.0 forbidden chars
# ---------------------------------------------------------------------------


def test_p0_5_fcp7_xml_file_id_sanitizes_xml10_forbidden_chars(tmp_path: Path) -> None:
    # 1. Direct _build_fcp7_xml with \x07 and \ufffe in clip_id.
    model = _ClipNLEModel(
        clip_id="bad\x07\ufffe_id",
        media_path=tmp_path / "x.mp4",
        duration_ms=2000,
        fps=25.0,
        width=1080,
        height=1920,
        hook_title_ckb="test",
        segments_ms=((0, 2000),),
        cues=(_SubtitleCue(1, 0, 1000, "hi"),),
    )
    xml_out = _build_fcp7_xml(model)
    root = ET.fromstring(xml_out)
    file_el = root.find(".//file")
    assert file_el is not None
    assert file_el.attrib["id"] == "file-bad_id"

    # 2. End-to-end export_nle_project with real \ufffe filename on disk.
    bad_id = "clip\ufffe_test"
    mp4 = tmp_path / f"{bad_id}.v8.clean.mp4"
    mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32)
    (tmp_path / f"{bad_id}.words.json").write_text(
        json.dumps(
            {
                "clip_id": bad_id,
                "duration_ms": 2000,
                "fps": 25.0,
                "words": [{"w": "سڵاو", "start_ms": 0, "end_ms": 500}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    res = export_nle_project(mp4, fmt="premiere")
    parsed = ET.fromstring(res.output_path.read_text(encoding="utf-8"))
    f_el = parsed.find(".//file")
    assert f_el is not None and f_el.attrib["id"] == "file-clip_test"


# ---------------------------------------------------------------------------
# P1-1: Overlapping/touching NLECameraPunch keyframes sorted & deduplicated
# ---------------------------------------------------------------------------


def _parse_rt(rt_str: str) -> Fraction:
    assert rt_str.endswith("s")
    body = rt_str[:-1]
    if "/" in body:
        n, d = body.split("/", 1)
        return Fraction(int(n), int(d))
    return Fraction(int(body), 1)


def _seed_nle_clip(
    work: Path,
    clip_id: str,
    *,
    fps: float = 25.0,
    duration_ms: int = 10_000,
    seam_cuts_ms: list[int] | None = None,
    words: list[dict[str, Any]] | None = None,
    hook_title: str | None = None,
) -> Path:
    work.mkdir(parents=True, exist_ok=True)
    mp4 = work / f"{clip_id}.v8.clean.mp4"
    mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32)
    meta: dict[str, Any] = {
        "clip_id": clip_id,
        "duration_ms": duration_ms,
        "fps": fps,
        "width": 1080,
        "height": 1920,
        "words": words
        if words is not None
        else [
            {"w": "سڵاو", "start_ms": 0, "end_ms": min(500, duration_ms)},
            {"w": "کوردستان", "start_ms": min(500, duration_ms), "end_ms": duration_ms},
        ],
    }
    if seam_cuts_ms is not None:
        meta["seam_cuts_ms"] = seam_cuts_ms
    (work / f"{clip_id}.words.json").write_text(
        json.dumps(meta, ensure_ascii=False), encoding="utf-8"
    )
    if hook_title is not None:
        (work / f"{clip_id}.director.json").write_text(
            json.dumps({"clip_id": clip_id, "hook_title_ckb": hook_title}, ensure_ascii=False),
            encoding="utf-8",
        )
    return mp4


@pytest.mark.parametrize("fps", [23.976, 29.97, 59.94, 25.0, 30.0])
def test_p1_1_overlapping_and_touching_camera_punches_sorted_and_unique(
    tmp_path: Path, fps: float
) -> None:
    mp4 = _seed_nle_clip(
        tmp_path / f"fps_{str(fps).replace('.', '_')}",
        "punch_test",
        fps=fps,
        duration_ms=10_000,
        seam_cuts_ms=[3333, 6667],
    )
    punches = [
        NLECameraPunch(1000, 3000, 1.0, 1.12),
        NLECameraPunch(2500, 4500, 1.05, 1.15),  # overlapping
        NLECameraPunch(4500, 6000, 1.0, 1.10),  # touching
    ]

    # CapCut
    cc = export_nle_project(mp4, fmt="capcut", camera_punches=punches)
    with zipfile.ZipFile(cc.output_path, "r") as zf:
        content = json.loads(zf.read("draft_content.json").decode("utf-8"))
    for seg in content["tracks"][0]["segments"]:
        dur = seg["target_timerange"]["duration"]
        for kfg in seg.get("common_keyframes", ()):
            times = [kf["time_offset"] for kf in kfg["keyframe_list"]]
            assert times == sorted(set(times)), f"CapCut non-monotonic/dup keyframes: {times}"
            assert all(0 <= t <= dur for t in times)

    # Premiere
    pr = export_nle_project(mp4, fmt="premiere", camera_punches=punches)
    root_p = ET.fromstring(pr.output_path.read_text(encoding="utf-8"))
    for item in root_p.findall(".//video/track/clipitem"):
        s = int(item.findtext("start") or "0")
        e = int(item.findtext("end") or "0")
        for param in item.findall("filter/effect/parameter"):
            whens = [int(kf.findtext("when") or "-1") for kf in param.findall("keyframe")]
            assert whens == sorted(set(whens)), f"Premiere non-monotonic/dup keyframes: {whens}"
            assert all(s <= w <= e for w in whens)

    # FCPXML
    fp = export_nle_project(mp4, fmt="fcpxml", camera_punches=punches)
    root_f = ET.fromstring(fp.output_path.read_text(encoding="utf-8"))
    for ac in root_f.findall(".//spine/asset-clip"):
        st = _parse_rt(ac.attrib["start"])
        dur_f = _parse_rt(ac.attrib["duration"])
        for kfa in ac.findall(".//keyframeAnimation"):
            times_f = [_parse_rt(kf.attrib["time"]) for kf in kfa.findall("keyframe")]
            assert times_f == sorted(set(times_f)), f"FCPXML non-monotonic/dup keyframes: {times_f}"
            assert all(st <= t <= st + dur_f for t in times_f)


# ---------------------------------------------------------------------------
# P1-2: Zip-slip (Windows drive, drive-relative, symlink, Windows device NUL)
# ---------------------------------------------------------------------------


def test_p1_2_strict_zip_member_validation_across_style_web_and_post_compile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    valid_preset = {
        "name": "test_style",
        "display_name": "Test Style",
        "description": "test",
        "active_pill_hex": "#FFD700",
        "active_pill_alpha": 255,
        "active_text_hex": "#0B0B0F",
        "active_pill_border_hex": None,
        "active_pill_border_width_px": 2.0,
        "active_pill_border_alpha": 90,
        "power_pill_hex": "#B8FF2E",
        "power_text_hex": "#0B0B0F",
        "inactive_text_hex": "#FFFFFF",
        "inactive_outline_hex": "#0B0B0F",
        "hook_fill_rgba": [11, 11, 15, 205],
        "hook_border_hex": "#FFD700",
        "hook_border_alpha": 175,
        "interrupt_fill_rgba": [15, 18, 28, 220],
        "interrupt_top_border_hex": "#B8FF2E",
        "interrupt_chest_border_hex": "#FFD700",
        "progress_bar_hex": "#FFD700",
        "allow_camera_moves": True,
        "max_camera_scale": 1.08,
    }

    # 1. style_cloner.load_style_pack_zip rejects drive-abs/rel, backslash, CON, NUL, symlink.
    assert atomic_fs.validate_zip_member_name("a\x00b.txt") is None
    for idx, bad_name in enumerate(
        (
            "C:/Windows/Temp/escape.txt",
            "C:escape.txt",
            "D:\\escape.txt",
            "CON.txt",
            "NUL",
            "bad\x07name.txt",
        )
    ):
        zp = tmp_path / f"bad_{idx}.stylepack.zip"
        with zipfile.ZipFile(zp, "w") as zf:
            zf.writestr("preset.json", json.dumps(valid_preset))
            zf.writestr(bad_name, "payload")
        with pytest.raises(style_cloner.StyleClonerError, match="unsafe member"):
            style_cloner.load_style_pack_zip(zp)

    zp_sym = tmp_path / "sym.stylepack.zip"
    with zipfile.ZipFile(zp_sym, "w") as zf:
        zf.writestr("preset.json", json.dumps(valid_preset))
        zi = zipfile.ZipInfo("link.txt")
        zi.external_attr = 0o120777 << 16
        zf.writestr(zi, "/etc/passwd")
    with pytest.raises(style_cloner.StyleClonerError, match="unsafe member"):
        style_cloner.load_style_pack_zip(zp_sym)

    # 2. post_compile._preserve_social_zip_variants drops Windows reserved device names safely.
    soc_res = tmp_path / "social_reserved.zip"
    with zipfile.ZipFile(soc_res, "w") as zf:
        zf.writestr("post.txt", "hello")
        for dev in ("NUL", "NUL.srt", "CON.srt", "AUX.txt", "PRN.srt", "COM1.srt", "LPT9.srt"):
            zf.writestr(dev, "payload")
    vroot = tmp_path / "vroot"
    post_txt, variants = post_compile._preserve_social_zip_variants(
        soc_res, default_post_text="def", variant_root=vroot
    )
    assert post_txt == "hello"
    assert variants == []

    # 3. Live HTTP web._handle_v8_clip_cover refuses drive-letter & drive-relative zip members.
    jobs_dir = tmp_path / "cover_jobs"
    job_id = "job-1700000000000-abcdef12"
    clip_id = "clip01"
    v8_dir = jobs_dir / job_id / "v8"
    v8_dir.mkdir(parents=True)
    (v8_dir / f"{clip_id}.v8.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    soc_p = v8_dir / f"{clip_id}.v8.social.zip"
    with zipfile.ZipFile(soc_p, "w") as zf:
        zf.writestr("reel.mp4", b"dummy")
        zf.writestr("cover.png", b"old")
        zf.writestr("C:/Windows/Temp/injected.txt", b"zip_slip_drive_abs")
        zf.writestr("C:rel_injected.txt", b"zip_slip_drive_rel")
    (jobs_dir / job_id / "report.json").write_text(
        json.dumps(
            {
                "engine": "v8",
                "episode_manifest": {"clips": [{"clip_id": clip_id, "delivery_dir": "v8"}]},
                "v8_episode": {"clips": {clip_id: {"mp4": f"v8/{clip_id}.v8.mp4"}}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(web, "JOB_MANAGER", web.JobManager(jobs_dir=jobs_dir, create_dir=True))
    monkeypatch.setattr(
        delivery_pack,
        "extract_v8_cover_png",
        lambda _m, out_png, **_kw: (
            out_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16),
            out_png,
        )[1],
    )
    srv = web.ThreadingTCPServer(("127.0.0.1", 0), web.HawEditWebHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        body = json.dumps({"at_seconds": 0.5}).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/jobs/{job_id}/clips/{clip_id}/cover",
            data=body,
            headers={
                "Host": f"127.0.0.1:{port}",
                "Content-Type": "application/json",
                "Content-Length": str(len(body)),
            },
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(req, timeout=5.0)
        assert caught.value.code == 422
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


# ---------------------------------------------------------------------------
# P1-3: SSRF / unvalidated URL boundaries & crash in doctor._check_wsl_asr
# ---------------------------------------------------------------------------


def test_p1_3_ssrf_url_validation_doctor_broll_and_http_transport(tmp_path: Path) -> None:
    # 1. validate_local_endpoint_url rejects port 0 and private/link-local/obfuscated HTTPS IPs.
    with pytest.raises(ValueError, match="port"):
        validate_local_endpoint_url("http://127.0.0.1:0/v1", require_loopback=True)
    for bad_ip_url in (
        "https://169.254.169.254/latest/meta-data",
        "https://[::ffff:127.0.0.1]:1234/v1",
        "https://2130706433:1234/v1",
        "https://127.0.0.2:1234/v1",
        "https://10.0.0.1:1234/v1",
        "https://0.0.0.0:1234/v1",
    ):
        with pytest.raises(ValueError):
            validate_local_endpoint_url(bad_ip_url, label="test", require_loopback=False)
    assert (
        validate_local_endpoint_url("https://llm.example.com/v1/") == "https://llm.example.com/v1"
    )

    # 2. doctor._normalize_models_url enforces loopback.
    for bad_omni in (
        "https://169.254.169.254",
        "https://[::ffff:127.0.0.1]:1234",
        "https://2130706433:1234",
        "https://llm.example.com/v1",
    ):
        with pytest.raises(ValueError):
            doctor._normalize_models_url(bad_omni)

    # 3. doctor._check_wsl_asr does NOT crash on file:// and never contacts obfuscated hosts.
    hit_log: list[str] = []

    class _TrapHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hit_log.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')

        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TrapHandler)
    port = srv.server_port
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        chk_file = doctor._check_wsl_asr(["file:///C:/Windows/win.ini"], timeout_s=1.0)
        assert chk_file.status == "warn"
        assert chk_file.details["healthy_count"] == 0

        for probe_host in (f"2130706433:{port}", f"[::ffff:127.0.0.1]:{port}", f"127.0.0.2:{port}"):
            hit_log.clear()
            chk = doctor._check_wsl_asr([f"http://{probe_host}/asr_probe_hit"], timeout_s=1.0)
            assert chk.details["healthy_count"] == 0
            assert hit_log == [], f"_check_wsl_asr contacted disallowed host {probe_host}!"
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)

    # 4. broll.verify_broll_relevance_local rejects non-loopback / obfuscated URLs before transport.
    img_p = tmp_path / "tiny.jpg"
    img_p.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 32)
    captured: list[str] = []

    def _spy_tx(url: str, _body: bytes | None, _headers: Any) -> tuple[int, bytes]:
        captured.append(url)
        return 200, b"{}"

    for bad_u in (
        "https://169.254.169.254/v1",
        "https://[::ffff:127.0.0.1]:1234/v1",
        "https://2130706433:1234/v1",
        "https://evil.example.com/v1",
    ):
        with pytest.raises(broll.BRollError):
            broll.verify_broll_relevance_local(img_p, "test", base_url=bad_u, transport=_spy_tx)
    assert captured == []

    # 5. broll._is_allowed_https_url rejects creds, CRLF, non-443/invalid ports.
    for bad_media_url in (
        "https://user:pass@upload.wikimedia.org/a.jpg",
        "https://upload.wikimedia.org:8443/a.jpg",
        "https://upload.wikimedia.org/a.jpg\r\nX-Test: 1",
        "https://upload.wikimedia.org:999999/a.jpg",
        "https://upload.wikimedia.org:notaport/a.jpg",
        "https://evil.pexels.com@upload.wikimedia.org/a.jpg",
    ):
        assert not broll._is_allowed_https_url(bad_media_url, exact=broll._WIKIMEDIA_ALLOWED_HOSTS)
    assert broll._is_allowed_https_url(
        "https://upload.wikimedia.org/a.jpg", exact=broll._WIKIMEDIA_ALLOWED_HOSTS
    )
    assert broll._is_allowed_https_url(
        "https://upload.wikimedia.org:443/a.jpg", exact=broll._WIKIMEDIA_ALLOWED_HOSTS
    )


# ---------------------------------------------------------------------------
# P1-4: validate_model_id in broll.py & web.py
# ---------------------------------------------------------------------------


def test_p1_4_model_id_validation_blocks_path_query_fragment_injection(tmp_path: Path) -> None:
    seen: list[str] = []

    def _spy_tx(url: str, _body: Any, _headers: Any) -> tuple[int, bytes]:
        seen.append(url)
        return 200, b"{}"

    with pytest.raises(broll.BRollError):
        broll._embed_gemini_parts(
            [{"text": "hi"}],
            api_key="TEST_KEY",
            model_id="../../files?alt=media#x",
            transport=_spy_tx,
        )
    with pytest.raises(broll.BRollError):
        broll.generate_bespoke_broll_image(
            "mountain",
            tmp_path / "bcache",
            api_key="TEST_KEY",
            model_id="../../files?alt=media#x",
            transport=_spy_tx,
        )
    assert seen == []

    with pytest.raises(ValueError, match="director_model"):
        web._parse_v8_repurpose_payload(
            {
                "schema": 1,
                "source_id": "a" * 32,
                "client_token": "tok_" + "a" * 16,
                "engine": "v8",
                "director": "gemini",
                "cloud_consent_token": "tok_" + "a" * 16,
                "director_model": "../../v1beta/files?key=leak#frag",
            }
        )


# ---------------------------------------------------------------------------
# P1-5: Unified _provenance_lock_path across all broll.py cache writers
# ---------------------------------------------------------------------------


def test_p1_5_broll_cache_uses_unified_provenance_lock_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_paths: list[Path] = []
    orig_lock = atomic_fs.exclusive_file_lock

    def _spy_lock(path: Path, **kw: Any) -> Any:
        lock_paths.append(path)
        return orig_lock(path, **kw)

    monkeypatch.setattr(broll, "exclusive_file_lock", _spy_lock)
    cache = tmp_path / "cache"
    cache.mkdir()

    # 1. Local staging
    src_local = tmp_path / "erbil_skyline.jpg"
    src_local.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 128)
    local_asset = broll._stage_local_broll_asset(
        src_local, query_en="erbil skyline", score=0.9, cache_dir=cache
    )
    assert lock_paths[-1] == broll._provenance_lock_path(local_asset.path)

    # 2. Pexels direct cache write
    def _px_tx(url: str, _body: Any, _headers: Any) -> tuple[int, bytes]:
        if "api.pexels.com" in url:
            return (
                200,
                json.dumps(
                    {
                        "videos": [
                            {
                                "id": 101,
                                "video_files": [
                                    {
                                        "link": "https://videos.pexels.com/video.mp4",
                                        "width": 1280,
                                        "file_type": "video/mp4",
                                    }
                                ],
                            }
                        ]
                    }
                ).encode(),
            )
        return 200, b"\x00" * 20_000

    px_asset = broll.search_pexels_broll("city lights", cache, api_key="px-key", transport=_px_tx)
    assert px_asset is not None
    assert lock_paths[-1] == broll._provenance_lock_path(px_asset.path)

    # 3. Pixabay direct cache write
    def _pb_tx(url: str, _body: Any, _headers: Any) -> tuple[int, bytes]:
        if "pixabay.com/api" in url:
            return (
                200,
                json.dumps(
                    {
                        "hits": [
                            {
                                "id": 202,
                                "videos": {
                                    "medium": {
                                        "url": "https://cdn.pixabay.com/video.mp4",
                                        "width": 1280,
                                    }
                                },
                            }
                        ]
                    }
                ).encode(),
            )
        return 200, b"\x00" * 20_000

    pb_asset = broll.search_pixabay_broll(
        "mountain road", cache, api_key="pb-key", transport=_pb_tx
    )
    assert pb_asset is not None
    assert lock_paths[-1] == broll._provenance_lock_path(pb_asset.path)

    # 4. Wikimedia direct cache write & promotion
    png_arr = np.zeros((32, 32, 3), dtype=np.uint8)
    ok_enc, png_buf = cv2.imencode(".png", png_arr)
    assert ok_enc
    png_bytes = png_buf.tobytes() + b"\x00" * 4096

    def _wm_tx(url: str, _body: Any, _headers: Any) -> tuple[int, bytes]:
        if "w/api.php" in url:
            return (
                200,
                json.dumps(
                    {
                        "query": {
                            "pages": {
                                "1": {
                                    "title": "File:Citadel_view.png",
                                    "imageinfo": [
                                        {
                                            "mime": "image/png",
                                            "width": 1200,
                                            "height": 800,
                                            "thumburl": "https://upload.wikimedia.org/citadel.png",
                                            "extmetadata": {"LicenseShortName": {"value": "CC0"}},
                                        }
                                    ],
                                }
                            }
                        }
                    }
                ).encode(),
            )
        return 200, png_bytes

    wm_asset = broll.search_wikimedia_broll("citadel view", cache, transport=_wm_tx)
    assert wm_asset is not None
    assert lock_paths[-1] == broll._provenance_lock_path(wm_asset.path)

    wm_promoted = broll._promote_verified_wikimedia_candidate(
        wm_asset, cache_dir=cache, key="promo_key"
    )
    assert lock_paths[-1] == broll._provenance_lock_path(wm_promoted.path)

    # 5. Gemini bespoke image direct cache write
    fake_png_b64 = base64.b64encode(png_buf.tobytes()).decode("ascii")

    def _ai_tx(_url: str, _body: Any, _headers: Any) -> tuple[int, bytes]:
        return (
            200,
            json.dumps(
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {"inlineData": {"mimeType": "image/png", "data": fake_png_b64}}
                                ]
                            }
                        }
                    ]
                }
            ).encode(),
        )

    nb_asset = broll.generate_bespoke_broll_image(
        "kurdish coffee cup", cache, api_key="gem-key", transport=_ai_tx
    )
    assert nb_asset is not None
    assert lock_paths[-1] == broll._provenance_lock_path(nb_asset.path)


# ---------------------------------------------------------------------------
# P1-6: Phase 2 AI pool deduplicates identical queries & claimed_asset_ids
# ---------------------------------------------------------------------------


def test_p1_6_resolve_visual_cues_phase2_ai_dedups_identical_queries(tmp_path: Path) -> None:
    png_arr = np.zeros((32, 32, 3), dtype=np.uint8)
    ok_enc, png_buf = cv2.imencode(".png", png_arr)
    assert ok_enc
    fake_png_b64 = base64.b64encode(png_buf.tobytes()).decode("ascii")
    ai_calls = 0

    def _fake_ai_tx(_url: str, _body: bytes | None, _headers: Any) -> tuple[int, bytes]:
        nonlocal ai_calls
        ai_calls += 1
        return (
            200,
            json.dumps(
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {"inlineData": {"mimeType": "image/png", "data": fake_png_b64}}
                                ]
                            }
                        }
                    ]
                }
            ).encode(),
        )

    cues = [
        VisualCue(
            anchor_word_idx=0,
            duration_ms=2500,
            query_en="erbil citadel sunset skyline",
            layout="broll_fullscreen",
        ),
        VisualCue(
            anchor_word_idx=1,
            duration_ms=2500,
            query_en="erbil citadel sunset skyline",
            layout="broll_fullscreen",
            stat_hero="٧٠٪",
            label_ckb="ئاماری قەڵا",
        ),
    ]
    items, cards = broll.resolve_visual_cues_to_broll(
        cues,
        {0: 5_000, 1: 12_000},
        duration_ms=20_000,
        cache_dir=tmp_path / "ai_cache",
        enable_web_stock=False,
        enable_ai_images=True,
        max_ai_images=2,
        verify_with_gemini=False,
        verify_with_local_vision=False,
        verify_with_mirage=False,
        api_key="fake-key",
        transport=_fake_ai_tx,
    )
    assert ai_calls == 1, f"Expected 1 AI image call for duplicate query, got {ai_calls}"
    assert len(items) == 1
    assert len(cards) == 1


# ---------------------------------------------------------------------------
# P1-7: Atomic .preview.png write prevents torn PNG reads under concurrency
# ---------------------------------------------------------------------------


def test_p1_7_style_cloner_atomic_preview_png_zero_torn_reads(tmp_path: Path) -> None:
    ref_mp4 = tmp_path / "ref.mp4"
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")  # type: ignore[attr-defined]
    vw = cv2.VideoWriter(str(ref_mp4), fourcc, 10.0, (160, 160))
    for _ in range(8):
        vw.write(np.full((160, 160, 3), (20, 180, 240), dtype=np.uint8))
    vw.release()
    assert ref_mp4.is_file() and ref_mp4.stat().st_size > 0

    out_zip = tmp_path / "shared.stylepack.zip"
    preview_p = out_zip.with_suffix(".preview.png")
    sc_errs: list[tuple[str, str]] = []
    partial_pngs = 0
    err_lock = threading.Lock()
    stop_r = threading.Event()

    def _png_reader() -> None:
        nonlocal partial_pngs
        while not stop_r.is_set():
            try:
                if preview_p.is_file():
                    data = preview_p.read_bytes()
                    if not data.startswith(b"\x89PNG\r\n\x1a\n") or not data.endswith(
                        b"IEND\xaeB`\x82"
                    ):
                        with err_lock:
                            partial_pngs += 1
            except OSError:
                pass

    pr = threading.Thread(target=_png_reader, daemon=True)
    pr.start()
    bar_sc = threading.Barrier(8)

    def _sc_worker(_tid: int) -> None:
        bar_sc.wait()
        for _ in range(6):
            try:
                style_cloner.clone_style_from_video(
                    ref_mp4, name="shared_style", out_zip=out_zip, write_preview_png=True
                )
            except Exception as exc:  # pragma: no cover
                with err_lock:
                    sc_errs.append((type(exc).__name__, str(exc)))

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(_sc_worker, range(8)))
    finally:
        stop_r.set()
        pr.join(timeout=2.0)

    assert sc_errs == [], f"clone_style_from_video errors: {sc_errs[:3]}"
    assert partial_pngs == 0, f"Detected {partial_pngs} torn .preview.png reads!"


# ---------------------------------------------------------------------------
# P1-8: delivery_pack._rel_href XSS bypass & clip_id with '/' crash
# ---------------------------------------------------------------------------


def test_p1_8_delivery_pack_rel_href_blocks_javascript_and_guards_clip_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    js_href = _rel_href(Path("."), Path("javascript:alert_1"))
    assert not js_href.lower().startswith("javascript:")
    assert "%3A" in js_href

    # Cross-drive fallback must HTML-escape '&' and "'" while preserving clean URIs.
    monkeypatch.setattr(
        os.path, "relpath", lambda *_a, **_kw: (_ for _ in ()).throw(ValueError("cross-drive"))
    )
    weird_target = tmp_path / "dir&name" / "clip'1.mp4"
    weird_target.parent.mkdir(parents=True)
    weird_target.write_bytes(b"mp4")
    cross_href = _rel_href(tmp_path, weird_target)
    assert "&#x27;" in cross_href or "%27" in cross_href
    assert "'" not in cross_href
    assert "&amp;" in cross_href or "%26" in cross_href
    monkeypatch.undo()

    # write_client_review_html must not crash when clip_id contains '/'.
    hdir = tmp_path / "html_slash"
    hdir.mkdir()
    for fn, content in (
        ("c.v8.mp4", b"mp4"),
        ("c.v8.srt", b"1\n00:00:00,000 --> 00:00:01,000\nhi\n"),
        ("c.v8.edl", b"TITLE: t\n"),
        ("c.v8.otio", b'{"OTIO_SCHEMA":"Timeline.1"}\n'),
        ("c.v8.cover.png", b"\x89PNG\r\n\x1a\n"),
        ("c.director.json", b'{"clip_id":"c"}'),
    ):
        (hdir / fn).write_bytes(content)
    pack = ClientDeliveryPack(
        clip_id="a/b",
        mp4_path=hdir / "c.v8.mp4",
        srt_path=hdir / "c.v8.srt",
        edl_path=hdir / "c.v8.edl",
        otio_path=hdir / "c.v8.otio",
        cover_png_path=hdir / "c.v8.cover.png",
        director_json_path=hdir / "c.director.json",
        grill_json_path=None,
    )
    out_html = write_client_review_html([pack], hdir / "client-review.html")
    assert out_html.is_file()


# ---------------------------------------------------------------------------
# P2-1 .. P2-4: NLE export edge cases (59.94 NTSC, caller JL, L-cut clamp,
#               marker bounds, empty clip_id, lone surrogates, fuzz invariant)
# ---------------------------------------------------------------------------


def test_p2_1_premiere_5994_fps_emits_ntsc_true(tmp_path: Path) -> None:
    mp4 = _seed_nle_clip(tmp_path, "ntsc5994", fps=59.94, duration_ms=5000)
    res = export_nle_project(mp4, fmt="premiere")
    root = ET.fromstring(res.output_path.read_text(encoding="utf-8"))
    rate = root.find("sequence/rate")
    assert rate is not None
    assert rate.findtext("timebase") == "60"
    assert rate.findtext("ntsc") == "TRUE"


def test_p2_2_caller_jl_cut_offsets_split_single_segment_clip(tmp_path: Path) -> None:
    mp4 = _seed_nle_clip(tmp_path, "jl_single", fps=25.0, duration_ms=10_000)
    cc = export_nle_project(
        mp4, fmt="capcut", jl_cut_offsets_ms=[NLEJLCutOffset(cut_ms=5000, offset_ms=-300)]
    )
    assert cc.segment_count == 2
    with zipfile.ZipFile(cc.output_path, "r") as zf:
        doc = json.loads(zf.read("draft_content.json").decode("utf-8"))
    audio_tracks = [t for t in doc["tracks"] if t["type"] == "audio"]
    assert len(audio_tracks) == 1
    assert audio_tracks[0]["segments"][0]["target_timerange"]["duration"] == 4_700_000


def test_p2_3_audio_ms_bounds_preserves_lcut_direction_on_short_adjacent_segment() -> None:
    ab_l = _compute_audio_ms_bounds([(0, 500), (500, 520), (520, 1000)], {1: +200}, 1000)
    assert ab_l == [(0, 500), (500, 520), (520, 1000)]
    assert ab_l[0][1] >= 500

    ab_j = _compute_audio_ms_bounds([(0, 20), (20, 500), (500, 1000)], {1: -200}, 1000)
    assert ab_j == [(0, 20), (20, 500), (500, 1000)]
    assert ab_j[0][1] <= 20


def test_p2_4_premiere_markers_clamped_empty_clip_id_rejected_and_capcut_surrogates(
    tmp_path: Path,
) -> None:
    # (a) Words past duration_ms must not emit Premiere markers past sequence duration.
    mp4 = _seed_nle_clip(
        tmp_path / "past_dur",
        "past_dur",
        fps=25.0,
        duration_ms=2000,
        words=[
            {"w": "a", "start_ms": 0, "end_ms": 500},
            {"w": "b", "start_ms": 1800, "end_ms": 3500},
            {"w": "c", "start_ms": 5000, "end_ms": 8000},
        ],
    )
    prem = export_nle_project(mp4, fmt="premiere")
    root = ET.fromstring(prem.output_path.read_text(encoding="utf-8"))
    seq = root.find("sequence")
    assert seq is not None
    dur = int(seq.findtext("duration") or "0")
    markers = seq.findall("marker")
    assert len(markers) >= 1
    for m in markers:
        mi = int(m.findtext("in") or "-1")
        mo = int(m.findtext("out") or "-1")
        assert 0 <= mi < mo <= dur

    # (b) Empty clip_id (".v8.clean.mp4") and Windows reserved clip_id fail closed.
    empty_mp4 = tmp_path / "empty_id" / ".v8.clean.mp4"
    empty_mp4.parent.mkdir()
    empty_mp4.write_bytes(b"\x00" * 64)
    with pytest.raises(NLEExportError, match="Empty clip_id"):
        export_nle_project(empty_mp4, fmt="capcut")
    with pytest.raises(NLEExportError, match="reserved clip_id"):
        export_nle_project(tmp_path / "NUL.v8.mp4", fmt="premiere")

    # (c) Lone UTF-16 surrogate in JSON succeeds cleanly in CapCut, Premiere, and FCPXML.
    d_surr = tmp_path / "surr"
    d_surr.mkdir()
    m_surr = d_surr / "surr.v8.clean.mp4"
    m_surr.write_bytes(b"\x00" * 64)
    (d_surr / "surr.words.json").write_text(
        '{"duration_ms": 2000, "fps": 25.0, '
        '"words": [{"w": "a\\ud800b", "start_ms": 0, "end_ms": 500}]}',
        encoding="utf-8",
    )
    (d_surr / "surr.director.json").write_text(
        '{"clip_id": "surr", "hook_title_ckb": "bad\\ud800title"}',
        encoding="utf-8",
    )
    fmts: tuple[Literal["capcut", "premiere", "fcpxml"], ...] = ("capcut", "premiere", "fcpxml")
    for fmt in fmts:
        res = export_nle_project(m_surr, fmt=fmt)
        assert res.output_path.is_file() and res.output_path.stat().st_size > 0
        if fmt == "capcut":
            with zipfile.ZipFile(res.output_path, "r") as zf:
                content = json.loads(zf.read("draft_content.json").decode("utf-8"))
                assert content["name"] == "badtitle"
        else:
            ET.fromstring(res.output_path.read_text(encoding="utf-8"))

    # (d) Property fuzz check across 50 random scenarios (all 3 formats, 0 structural violations).
    rng = random.Random(20261210)
    for idx in range(50):
        fps = rng.choice([23.976, 29.97, 59.94, 25.0, 30.0])
        dur_ms = rng.choice([40, 100, 1000, 12345])
        cuts = sorted({rng.randint(1, dur_ms - 1) for _ in range(rng.randint(0, 6))})
        punches = [
            NLECameraPunch(
                start_ms=rng.randint(-200, dur_ms + 200),
                end_ms=rng.randint(-200, dur_ms + 200),
                scale_start=rng.uniform(0.8, 1.5),
                scale_end=rng.uniform(0.8, 1.5),
            )
            for _ in range(rng.randint(0, 5))
        ]
        jls = [
            NLEJLCutOffset(
                cut_ms=c + rng.randint(-80, 80),
                offset_ms=rng.choice([-10000, -300, 300, 10000]),
            )
            for c in cuts
            if rng.random() < 0.7
        ]
        words = [
            {
                "w": f"وشە{wi}",
                "start_ms": (ws := rng.randint(0, dur_ms)),
                "end_ms": ws + rng.choice([0, 10, 500]),
            }
            for wi in range(rng.randint(1, 6))
        ]
        f_mp4 = _seed_nle_clip(
            tmp_path / f"fuzz_{idx}",
            f"f{idx}",
            fps=fps,
            duration_ms=dur_ms,
            seam_cuts_ms=cuts,
            words=words,
        )
        p_res = export_nle_project(
            f_mp4, fmt="premiere", camera_punches=punches, jl_cut_offsets_ms=jls
        )
        p_root = ET.fromstring(p_res.output_path.read_text(encoding="utf-8"))
        p_seq = p_root.find("sequence")
        assert p_seq is not None
        p_dur = int(p_seq.findtext("duration") or "0")
        for m in p_seq.findall("marker"):
            mi = int(m.findtext("in") or "-1")
            mo = int(m.findtext("out") or "-1")
            assert 0 <= mi < mo <= p_dur
        for param in p_seq.findall(".//clipitem/filter/effect/parameter"):
            whens = [int(kf.findtext("when") or "-1") for kf in param.findall("keyframe")]
            assert whens == sorted(set(whens))


# ---------------------------------------------------------------------------
# P2-5 & P2-6: editor-state null timestamp handling & Windows reserved artifact names
# ---------------------------------------------------------------------------


def test_p2_5_and_p2_6_editor_state_null_timestamps_and_windows_device_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs_dir = tmp_path / "web_p2_jobs"
    job_id = "job-1700000000002-ed123456"
    clip_id = "clip01"
    v8 = jobs_dir / job_id / "v8"
    v8.mkdir(parents=True)
    (v8 / f"{clip_id}.v8.mp4").write_bytes(b"\x00" * 64)
    (v8 / f"{clip_id}.words.json").write_text(
        json.dumps(
            {
                "words": [{"w": "hi", "start_ms": None, "end_ms": None}],
                "split_screen_windows_ms": [[None, 500]],
            }
        ),
        encoding="utf-8",
    )
    (v8 / f"{clip_id}.director.json").write_text(
        json.dumps(
            {
                "hook_title_ckb": "سڵاو",
                "visual_interrupts": [{"start_ms": None, "end_ms": "bad", "text_ckb": "card"}],
            }
        ),
        encoding="utf-8",
    )
    (jobs_dir / job_id / "report.json").write_text(
        json.dumps(
            {
                "engine": "v8",
                "episode_manifest": {"clips": [{"clip_id": clip_id, "delivery_dir": "v8"}]},
                "v8_episode": {"clips": {clip_id: {"mp4": f"v8/{clip_id}.v8.mp4"}}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(web, "JOB_MANAGER", web.JobManager(jobs_dir=jobs_dir, create_dir=True))
    srv = web.ThreadingTCPServer(("127.0.0.1", 0), web.HawEditWebHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        # P2-5: editor-state returns 200 with coerced 0 timestamps instead of dropping connection.
        req_ed = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/jobs/{job_id}/clips/{clip_id}/editor-state",
            headers={"Host": f"127.0.0.1:{port}"},
        )
        with urllib.request.urlopen(req_ed, timeout=3.0) as resp:
            assert resp.status == 200
            body = json.loads(resp.read().decode("utf-8"))
        assert body["words"][0]["start_ms"] == 0
        assert body["words"][0]["end_ms"] == 0
        assert body["visual_interrupts"][0]["start_ms"] == 0
        assert body["visual_interrupts"][0]["end_ms"] == 0

        # P2-6: Windows reserved device names & '..' substrings return HTTP 400 (not 404).
        for bad_art in (
            "NUL.v8.srt",
            "CON.v8.srt",
            "AUX.v8.srt",
            "PRN.v8.srt",
            "COM1.v8.srt",
            "LPT9.v8.srt",
            "clip..bad.srt",
        ):
            req_dev = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/jobs/{job_id}/artifacts/{bad_art}",
                headers={"Host": f"127.0.0.1:{port}"},
            )
            with pytest.raises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(req_dev, timeout=3.0)
            assert caught.value.code == 400, (
                f"Expected HTTP 400 for {bad_art!r}, got {caught.value.code}"
            )
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)
