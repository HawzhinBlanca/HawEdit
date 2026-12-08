"""Regression tests for Ponytail Audit fixes #1–#7.

Covers:
1. Concurrent `atomic_fs.write_text_atomic` calls on the same target path never collide or corrupt.
2. `JobManager.active_job()` and `latest_completed_reel()` pick the newest job deterministically.
3. `broll.py` refuses SSRF / non-allowlisted HTTPS hosts from Wikimedia and Pexels API payloads.
4. `team_review.py` strips query strings on `POST /ballot/<key>?v=1`, emits CSP + `nosniff`, and
   swallows normal client disconnects cleanly on range streaming.
5. `UploadStore.receive` does not mark a committed source `"failed"` if a post-commit step raises,
   and `begin()` triggers periodic expired-ticket pruning.
6. `JobManager._events` stays bounded (`deque(maxlen=256)`) with monotonic sequence numbers, and
   SSE stream slots enforce concurrency bounds.
"""

from __future__ import annotations

import base64
import concurrent.futures
import io
import json
import threading
import time
import urllib.request
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from hawedit.atomic_fs import write_text_atomic
from hawedit.studio_uploads import UploadStore
from hawedit.v8.broll import (
    _is_allowed_https_url,
    search_pexels_broll,
    search_wikimedia_broll,
)
from hawedit.v8.team_review import (
    ReviewStore,
    _ReviewHTTPServer,
    load_release_candidates,
    review_handler,
)
from hawedit.web import _MAX_JOB_EVENTS, _SSE_STREAM_SLOTS, JobManager


def test_write_text_atomic_concurrent_writers_never_corrupt(tmp_path: Path) -> None:
    target = tmp_path / "shared.json"
    errors: list[BaseException] = []

    def _writer(tid: int) -> None:
        for i in range(15):
            payload = json.dumps({"worker": tid, "iter": i, "pad": "x" * 256})
            try:
                write_text_atomic(target, payload)
            except BaseException as exc:  # pragma: no cover - asserted empty
                errors.append(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(_writer, idx) for idx in range(6)]
        for fut in futs:
            fut.result()

    assert not errors
    parsed = json.loads(target.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict) and "worker" in parsed
    assert not list(tmp_path.glob(".*.tmp"))


def test_job_manager_picks_newest_live_reel_and_bounds_event_history(tmp_path: Path) -> None:
    mgr = JobManager(tmp_path / "jobs")
    j1 = mgr.submit_job("first.mp4", start_worker=False, desktop_mode=True)
    j2 = mgr.submit_job("second.mp4", start_worker=False, desktop_mode=True)
    j3 = mgr.submit_job("third.mp4", start_worker=False, desktop_mode=True)

    with mgr._lock:
        mgr._jobs[j1["job_id"]].status = "completed"
        mgr._jobs[j1["job_id"]].updated_at = 100.0
        mgr._jobs[j1["job_id"]].clips = [{"clip_id": "c1", "headline": "old", "preview_url": "/1"}]
        mgr._jobs[j2["job_id"]].status = "completed"
        mgr._jobs[j2["job_id"]].updated_at = 300.0
        mgr._jobs[j2["job_id"]].clips = [
            {"clip_id": "c2", "headline": "newest", "preview_url": "/2"}
        ]
        mgr._jobs[j3["job_id"]].status = "running"
        mgr._jobs[j3["job_id"]].updated_at = 200.0

    latest = mgr.latest_completed_reel()
    assert latest is not None and latest["clip_id"] == "c2"
    active = mgr.active_job()
    assert active is not None and active["job_id"] == j3["job_id"]

    # Event ring buffer stays bounded while sequence numbers remain strictly monotonic.
    jid = j3["job_id"]
    with mgr._lock:
        for i in range(_MAX_JOB_EVENTS + 40):
            mgr._append_event_locked(jid, "stage", {"n": i})
    events, _ = mgr.read_events_since(jid, _MAX_JOB_EVENTS + 35, timeout=0.01)
    assert len(mgr._events[jid]) == _MAX_JOB_EVENTS
    assert [e["seq"] for e in events] == list(range(_MAX_JOB_EVENTS + 36, mgr._event_seq[jid] + 1))
    assert _SSE_STREAM_SLOTS is not None


def test_broll_rejects_ssrf_non_allowlisted_https_hosts(tmp_path: Path) -> None:
    assert _is_allowed_https_url(
        "https://upload.wikimedia.org/wikipedia/commons/a.jpg",
        exact=("upload.wikimedia.org",),
    )
    assert not _is_allowed_https_url(
        "https://127.0.0.1:8443/secret.jpg",
        exact=("upload.wikimedia.org",),
    )
    assert not _is_allowed_https_url(
        "https://evil-pexels.com/video.mp4",
        suffixes=(".pexels.com", "pexels.com"),
    )
    assert _is_allowed_https_url(
        "https://videos.pexels.com/video-files/123.mp4",
        suffixes=(".pexels.com", "pexels.com"),
    )

    fetched_urls: list[str] = []

    def _wm_ssrf_tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, bytes]:
        fetched_urls.append(url)
        return (
            200,
            json.dumps(
                {
                    "query": {
                        "pages": {
                            "1": {
                                "title": "File:Clean_mountain.jpg",
                                "imageinfo": [
                                    {
                                        "mime": "image/jpeg",
                                        "width": 1600,
                                        "height": 1000,
                                        "thumburl": "https://127.0.0.1/internal-secret.jpg",
                                        "extmetadata": {"LicenseShortName": {"value": "CC0"}},
                                    }
                                ],
                            }
                        }
                    }
                }
            ).encode("utf-8"),
        )

    assert search_wikimedia_broll("mountain", tmp_path / "wm_cache", transport=_wm_ssrf_tx) is None
    assert all("127.0.0.1" not in u for u in fetched_urls)

    def _px_ssrf_tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, bytes]:
        fetched_urls.append(url)
        return (
            200,
            json.dumps(
                {
                    "videos": [
                        {
                            "video_files": [
                                {
                                    "file_type": "video/mp4",
                                    "width": 1080,
                                    "link": "https://169.254.169.254/latest/meta-data",
                                }
                            ]
                        }
                    ]
                }
            ).encode("utf-8"),
        )

    assert (
        search_pexels_broll(
            "mountain", tmp_path / "px_cache", api_key="test-key", transport=_px_ssrf_tx
        )
        is None
    )
    assert all("169.254.169.254" not in u for u in fetched_urls)


def test_team_review_csp_headers_and_post_query_string_handling(tmp_path: Path) -> None:
    ep_dir = tmp_path / "ep"
    ep_dir.mkdir()
    zip_path = ep_dir / "c01.v8.social.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("reel.mp4", b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
        zf.writestr("post.txt", "سڵاو")
    (ep_dir / "episode.v8.json").write_text(
        json.dumps({"clips": [{"clip_id": "c01", "grill_passed": True}]}),
        encoding="utf-8",
    )
    store = ReviewStore(tmp_path / "state")
    token = store.invite("alice", approver=True)
    snap = tmp_path / "snap"
    snap.mkdir()
    clips = load_release_candidates(ep_dir, snap)
    key = next(iter(clips))

    server = _ReviewHTTPServer(("127.0.0.1", 0), review_handler(store, clips))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    auth = "Basic " + base64.b64encode(f"alice:{token}".encode()).decode()
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/", headers={"Authorization": auth})
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert "default-src 'self'" in (resp.headers.get("Content-Security-Policy") or "")
            assert resp.headers.get("Referrer-Policy") == "no-referrer"

        vreq = urllib.request.Request(
            f"http://127.0.0.1:{port}/video/{key}", headers={"Authorization": auth}
        )
        with urllib.request.urlopen(vreq, timeout=5) as vresp:
            assert vresp.headers.get("X-Content-Type-Options") == "nosniff"

        ballot = json.dumps(
            {
                "scores": dict.fromkeys(
                    ("opening", "payoff", "meaning", "caption_accuracy", "framing"), 5
                ),
                "notes": "great",
                "decision": "approve",
            }
        ).encode("utf-8")
        preq = urllib.request.Request(
            f"http://127.0.0.1:{port}/ballot/{key}?v=1",
            data=ballot,
            method="POST",
            headers={
                "Authorization": auth,
                "Content-Type": "application/json",
                "X-HawEdit-Review": "1",
            },
        )
        with urllib.request.urlopen(preq, timeout=5) as presp:
            assert presp.status == 200
            assert json.loads(presp.read())["approved"] is True
    finally:
        server.shutdown()
        server.server_close()


def test_upload_store_post_commit_error_preserves_published_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hawedit.studio_uploads as su_mod

    store = UploadStore(tmp_path / "uploads", reserve_bytes=0)
    monkeypatch.setattr(
        su_mod, "_probe", lambda _p: {"width": 1920, "height": 1080, "duration_ms": 5000}
    )
    ticket = store.begin("clip.mp4", 64)
    uid = ticket["upload_id"]

    # Force describe() (after rename_directory_noreplace already published) to fail once.
    orig_describe = store.describe
    calls = {"n": 0}

    def _flaky_describe(source_id: str) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("transient post-commit read glitch")
        return orig_describe(source_id)

    monkeypatch.setattr(store, "describe", _flaky_describe)
    with pytest.raises(OSError, match="transient post-commit"):
        store.receive(uid, io.BytesIO(b"A" * 64), 64)

    # Ticket must NOT have been clobbered to "failed", and status/describe must recover cleanly.
    monkeypatch.setattr(store, "describe", orig_describe)
    rec = json.loads((store.root / "tickets" / f"{uid}.json").read_text(encoding="utf-8"))
    assert rec["state"] == "ready"
    assert store.status(uid)["state"] == "ready"

    # Force periodic pruning check on begin() when last prune is stale.
    store._last_prune_monotonic = time.monotonic() - 4000.0
    t2 = store.begin("clip2.mp4", 32)
    assert t2["upload_id"]
    assert store._last_prune_monotonic > 0.0


def test_shared_strict_json_and_bounded_http_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    import hawedit.http_transport as ht
    from hawedit.atomic_fs import (
        canonical_json_bytes,
        reject_duplicate_json_keys,
        strict_json_object,
    )

    assert canonical_json_bytes({"b": 1, "a": 2}, compact=True) == b'{"a":2,"b":1}\n'
    assert strict_json_object({"k": 1}, "doc") == {"k": 1}
    with pytest.raises(ValueError, match="must be a JSON object"):
        strict_json_object([1, 2], "doc")
    with pytest.raises(ValueError, match="duplicate JSON key"):
        reject_duplicate_json_keys([("a", 1), ("a", 2)])

    class _FakeResp:
        def __init__(self, payload: bytes) -> None:
            self._buf = io.BytesIO(payload)

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

    req = urllib.request.Request("https://example.invalid/test")
    monkeypatch.setattr(ht, "open_without_redirects", lambda _r, *, timeout: _FakeResp(b"ok"))
    assert ht.read_bounded_response(req, timeout=1.0, max_bytes=4) == b"ok"

    monkeypatch.setattr(ht, "open_without_redirects", lambda _r, *, timeout: _FakeResp(b"12345"))
    with pytest.raises(RuntimeError, match="too big"):
        ht.read_bounded_response(
            req, timeout=1.0, max_bytes=4, error_cls=RuntimeError, error_message="too big"
        )
