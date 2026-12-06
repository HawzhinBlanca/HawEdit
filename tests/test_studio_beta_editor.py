"""D-417 Milestone 3 tests: Studio Beta 3-Tab Clip Editor HTTP endpoints & UI invariants."""

from __future__ import annotations

import http.client
import json
import threading
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import hawedit.web as web
from hawedit.v8.compiler import RemuxSubsResult
from hawedit.v8.schema import WordRepair


def _seed_studio_v8_job(
    jobs_dir: Path, job_id: str = "beta-job-01", clip_id: str = "clip-01"
) -> Path:
    job_dir = jobs_dir / job_id
    v8_dir = job_dir / "v8"
    v8_dir.mkdir(parents=True, exist_ok=True)
    mp4 = v8_dir / f"{clip_id}.v8.mp4"
    clean = v8_dir / f"{clip_id}.v8.clean.mp4"
    cover = v8_dir / f"{clip_id}.v8.cover.png"
    srt = v8_dir / f"{clip_id}.v8.srt"
    social_zip = v8_dir / f"{clip_id}.v8.social.zip"

    mp4.write_bytes(b"mp4-v1-bytes")
    clean.write_bytes(b"clean-base-bytes")
    cover.write_bytes(b"\x89PNG\r\n\x1a\n" + b"1" * 16)
    srt.write_text("1\n00:00:00,100 --> 00:00:01,500\nئەمە باشە\n", encoding="utf-8")
    with zipfile.ZipFile(social_zip, "w") as zf:
        zf.writestr("reel.mp4", b"mp4-v1-bytes")
        zf.writestr("cover.png", b"\x89PNG\r\n\x1a\n" + b"1" * 16)
        zf.writestr("post.txt", "ناونیشانی کۆن\n")

    (v8_dir / f"{clip_id}.director.json").write_text(
        json.dumps({"clip_id": clip_id, "hook_title_ckb": "ناونیشانی کۆن"}),
        encoding="utf-8",
    )
    (v8_dir / f"{clip_id}.words.json").write_text(
        json.dumps(
            {
                "clip_id": clip_id,
                "duration_ms": 4_000,
                "fps": 25.0,
                "width": 1080,
                "height": 1920,
                "seam_cuts_ms": [2_000],
                "words": [
                    {"w": "ئەمە", "start_ms": 100, "end_ms": 600, "conf": 0.99},
                    {"w": "باشە", "start_ms": 650, "end_ms": 1_500, "conf": 0.99},
                ],
                "split_screen_windows_ms": [[2_000, 3_800]],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (v8_dir / f"{clip_id}.camera_plan.json").write_text(
        json.dumps({"shots": [{"start_ms": 0, "end_ms": 4_000}]}),
        encoding="utf-8",
    )
    report_doc = {
        "engine": "v8",
        "episode_manifest": {"clips": [{"clip_id": clip_id, "delivery_dir": "v8"}]},
        "v8_episode": {
            "clips": {
                clip_id: {
                    "mp4": f"v8/{clip_id}.v8.mp4",
                    "cover": f"v8/{clip_id}.v8.cover.png",
                    "social_zip": f"v8/{clip_id}.v8.social.zip",
                    "srt": f"v8/{clip_id}.v8.srt",
                }
            },
            "clip_meta": {
                clip_id: {
                    "hook_title_ckb": "ناونیشانی کۆن",
                    "grill_passed": True,
                    "revision": 1,
                }
            },
        },
    }
    (job_dir / "report.json").write_text(
        json.dumps(report_doc, ensure_ascii=False), encoding="utf-8"
    )
    job_info = web.JobInfo(
        job_id=job_id,
        status="completed",
        stage="done",
        stage_index=1,
        progress_percent=100,
        created_at=1_700_000_000.0,
        updated_at=1_700_000_001.0,
        source="episode.mp4",
        headline="ناونیشانی کۆن",
        options={"engine": "v8"},
        clips=[
            {
                "clip_id": clip_id,
                "headline": "ناونیشانی کۆن",
                "hook_title_ckb": "ناونیشانی کۆن",
                "grill_passed": True,
                "revision": 1,
                "download_urls": {"mp4": f"/api/jobs/{job_id}/clips/{clip_id}/artifacts/mp4"},
            }
        ],
    )
    (job_dir / "job.json").write_text(
        json.dumps(job_info.to_dict(), ensure_ascii=False), encoding="utf-8"
    )
    return mp4


def _req(
    port: int, method: str, path: str, body: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    headers = {"Host": f"127.0.0.1:{port}"}
    raw_body: bytes | None = None
    if body is not None:
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=raw_body, headers=headers)
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    parsed = json.loads(data.decode("utf-8")) if data.startswith(b"{") else {}
    return resp.status, parsed, data


def test_studio_beta_editor_endpoints_and_nle_downloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-417: editor-state, revise (remux-subs), cover update, and NLE export work end-to-end."""
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    mp4 = _seed_studio_v8_job(jobs_dir)
    monkeypatch.setattr(web.JOB_MANAGER, "_jobs_dir", jobs_dir)

    server = ThreadingHTTPServer(("127.0.0.1", 0), web.HawEditWebHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # 1. GET editor-state returns words, hook title, clean-base flag, shots, and splits.
        st, doc, _ = _req(port, "GET", "/api/jobs/beta-job-01/clips/clip-01/editor-state")
        assert st == 200
        assert doc["can_remux_subs"] is True
        assert doc["hook_title_ckb"] == "ناونیشانی کۆن"
        assert len(doc["words"]) == 2
        assert doc["split_screen_windows_ms"] == [[2_000, 3_800]]
        assert len(doc["camera_shots"]) == 1

        # 2. POST revise invokes remux_v8_clip_subtitles, increments revision, updates report.json.
        def _fake_remux(
            clip_target: Path,
            repairs: Any,
            *,
            hook_title_ckb: str | None = None,
            **_kw: Any,
        ) -> RemuxSubsResult:
            clip_target.write_bytes(b"mp4-v2-revised-bytes")
            return RemuxSubsResult(
                clip_id="clip-01",
                mp4_path=clip_target,
                clean_base_path=clip_target.parent / "clip-01.v8.clean.mp4",
                srt_path=clip_target.parent / "clip-01.v8.srt",
                cover_png_path=clip_target.parent / "clip-01.v8.cover.png",
                words_json_path=clip_target.parent / "clip-01.words.json",
                director_json_path=clip_target.parent / "clip-01.director.json",
                social_zip_path=clip_target.parent / "clip-01.v8.social.zip",
                repairs_applied=tuple(repairs),
                wall_seconds=2.4,
                grill_passed=True,
                vmaf_score=None,
            )

        monkeypatch.setattr("hawedit.v8.compiler.remux_v8_clip_subtitles", _fake_remux)
        st_rev, doc_rev, _ = _req(
            port,
            "POST",
            "/api/jobs/beta-job-01/clips/clip-01/revise",
            {
                "repairs": [{"word_index": 1, "original": "باشە", "repaired": "نایابە"}],
                "hook_title_ckb": "ناونیشانی نوێی بێتا",
            },
        )
        assert st_rev == 200
        assert doc_rev["revision"] == 2
        assert doc_rev["repairs_applied"] == 1
        assert doc_rev["hook_title_ckb"] == "ناونیشانی نوێی بێتا"
        assert doc_rev["grill_passed"] is True
        assert "?rev=2" in doc_rev["preview_url"]

        # 3. POST cover updates cover.png AND refreshes cover.png inside .v8.social.zip.
        new_png = b"\x89PNG\r\n\x1a\n" + b"NEWCOVER" * 8
        monkeypatch.setattr(
            "hawedit.v8.delivery_pack.extract_v8_cover_png",
            lambda _m, dst, **_kw: (dst.write_bytes(new_png), dst)[1],
        )
        st_cov, doc_cov, _ = _req(
            port, "POST", "/api/jobs/beta-job-01/clips/clip-01/cover", {"at_seconds": 1.75}
        )
        assert st_cov == 200
        assert doc_cov["at_seconds"] == 1.75
        assert (mp4.parent / "clip-01.v8.cover.png").read_bytes() == new_png
        with zipfile.ZipFile(mp4.parent / "clip-01.v8.social.zip", "r") as zf:
            assert zf.read("cover.png") == new_png
            assert "post.txt" in zf.namelist()

        # 4. POST export-nle builds CapCut zip & Premiere XML and registers downloadable artifacts.
        for fmt, expected_kind in (
            ("capcut", "capcut_zip"),
            ("premiere", "premiere_xml"),
            ("fcpxml", "fcpxml"),
        ):
            st_nle, doc_nle, _ = _req(
                port,
                "POST",
                "/api/jobs/beta-job-01/clips/clip-01/export-nle",
                {"format": fmt},
            )
            assert st_nle == 200
            assert doc_nle["artifact_kind"] == expected_kind
            st_dl, _, raw_dl = _req(port, "GET", doc_nle["download_url"])
            assert st_dl == 200
            assert len(raw_dl) > 100

        # 5. Persisted job.json reflects revision, cover_url, and NLE download_urls after reload.
        persisted_job = json.loads(
            (jobs_dir / "beta-job-01" / "job.json").read_text(encoding="utf-8")
        )
        p_clip = persisted_job["clips"][0]
        assert p_clip["hook_title_ckb"] == "ناونیشانی نوێی بێتا"
        assert p_clip["headline"] == "ناونیشانی نوێی بێتا"
        assert p_clip["revision"] == 2
        assert "/cover.png?v=" in p_clip["cover_url"]
        for k in ("capcut_zip", "premiere_xml", "fcpxml"):
            assert p_clip["download_urls"][k].endswith(f"/artifacts/{k}")

        # Historical GET /api/jobs/<id> reload preserves NLE download_urls, cover ?v=, & hook title.
        st_hist, doc_hist, _ = _req(port, "GET", "/api/jobs/beta-job-01")
        assert st_hist == 200
        h_clip = doc_hist["clips"][0]
        assert h_clip["hook_title_ckb"] == "ناونیشانی نوێی بێتا"
        assert "/cover.png?v=" in h_clip["cover_url"]
        for k in ("capcut_zip", "premiere_xml", "fcpxml"):
            assert h_clip["download_urls"][k].endswith(f"/artifacts/{k}")

        assert WordRepair(0, "a", "b", "r").word_index == 0
        assert "editorTabCaptions" in web.DASHBOARD_HTML
        assert "coverLightbox" in web.DASHBOARD_HTML
        assert "exportCapcutBtn" in web.DASHBOARD_HTML
        assert '<bdi dir="ltr">Condense to 35–48 s</bdi>' in web.DASHBOARD_HTML
        assert "desc.dir = 'auto';" in web.DASHBOARD_HTML
        assert "renderEditorWords();" in web.DASHBOARD_HTML
        assert "contrastingInkHex" in web.DASHBOARD_HTML
        assert "['CapCut', dl.capcut_zip, true]" in web.DASHBOARD_HTML
    finally:
        server.shutdown()
        server.server_close()
