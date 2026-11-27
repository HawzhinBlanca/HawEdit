"""Regression tests covering brutal-audit security, concurrency, parity & quality fixes."""

from __future__ import annotations

import hashlib
import io
import json
import os
import threading
import time
from pathlib import Path

import pytest

import hawedit.studio_uploads as studio_uploads
import hawedit.web as web
from hawedit.atomic_fs import sha256_file
from hawedit.studio_history import read_historical_job
from hawedit.studio_ui import DASHBOARD_HTML
from hawedit.studio_uploads import UploadError, UploadStore
from hawedit.transcripts import Word
from hawedit.v8.broll import extract_kurdish_insight_callouts
from hawedit.v8.ckb_lexicon import CKB_CLIMAX_MARKERS, CKB_INSIGHT_ANCHORS
from hawedit.v8.doctor import probe_hyperframes_readiness
from hawedit.v8.episode import HAWEDIT_ENGINE_VERSION, V8EpisodeConfig
from hawedit.v8.youtube import resolve_youtube_source
from studio_test_storage import create_private_test_root
from test_web import _handle_request

MEDIA = Path(__file__).parent / "fixtures" / "kurdish-speech-3cuts.mp4"


@pytest.fixture(name="tmp_path")
def _private_tmp_path(tmp_path: Path) -> Path:
    return create_private_test_root(tmp_path)


def test_v8_studio_pro_v13_options_parity_and_validation() -> None:
    """Fix #1: Studio /api/repurpose forwards Pro V13 planner & local-omni options."""
    source_id = "a" * 32
    token = "pro-v13-token-0001"
    sid, tok, opts = web._parse_v8_repurpose_payload(
        {
            "schema": 1,
            "source_id": source_id,
            "client_token": token,
            "options": {
                "engine": "v8",
                "style_preset": "viral_gold",
                "director": "local-omni",
                "director_model": "qwen3.8-27b-obliterated",
                "local_modality": "text",
                "story_mode": "semantic-multicut",
                "allow_web_stock": True,
                "sub_engine": "hyperframes",
                "music_mood": "curious",
                "condense": True,
                "cold_open": True,
                "max_clips": 3,
            },
        }
    )
    assert sid == source_id and tok == token
    assert opts["director_model"] == "qwen3.8-27b-obliterated"
    assert opts["local_modality"] == "text"
    assert opts["story_mode"] == "semantic-multicut"
    assert opts["allow_web_stock"] is True

    cfg = web._build_v8_episode_config(V8EpisodeConfig, opts)
    assert cfg.director == "local-omni"
    assert cfg.director_model == "qwen3.8-27b-obliterated"
    assert cfg.local_modality == "text"
    assert cfg.story_mode == "semantic-multicut"
    assert cfg.allow_web_stock is True
    assert cfg.sub_engine == "hyperframes"

    for bad_field, bad_val in (
        ("local_modality", "audio-only"),
        ("story_mode", "magic"),
        ("allow_web_stock", "yes"),
        ("director_model", "bad\x00model"),
    ):
        with pytest.raises(ValueError):
            web._parse_v8_repurpose_payload(
                {
                    "schema": 1,
                    "source_id": source_id,
                    "client_token": token,
                    "options": {"engine": "v8", bad_field: bad_val},
                }
            )

    assert 'id="optStoryMode"' in DASHBOARD_HTML
    assert 'id="optLocalModality"' in DASHBOARD_HTML
    assert 'id="optDirectorModel"' in DASHBOARD_HTML
    assert "semantic-multicut" in DASHBOARD_HTML


def test_legacy_runner_fails_stop_on_probe_error_and_never_fabricates_scores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix #2: Legacy Studio runner fails on probe errors and emits None for unmeasured scores."""
    from hawedit.pipeline import PipelineRun
    from hawedit.render import Encoder, Reframe, RenderResult

    jm = web.JobManager(tmp_path / "jobs")
    bad_render = tmp_path / "rendered.mp4"
    bad_render.write_bytes(b"corrupt")
    run_broken = PipelineRun(
        media_id="broken",
        source=str(MEDIA),
        work_dir=str(tmp_path / "work"),
        render=RenderResult(
            clip_id="broken-01",
            path=str(bad_render),
            width=1080,
            height=1920,
            requested_duration_ms=10_000,
            measured_duration_ms=10_000,
            reframe=Reframe.STATIC_CENTRE,
            encoder=Encoder.X264,
            captions_burned_in=True,
            ffmpeg_version="7.0",
        ),
    )
    monkeypatch.setattr("hawedit.pipeline.run_pipeline", lambda **_: run_broken)
    monkeypatch.setattr(
        "hawedit.ingest.probe_duration_ms",
        lambda _p: (_ for _ in ()).throw(RuntimeError("ffprobe exploded")),
    )
    job = jm.submit_job(str(MEDIA), start_worker=False)
    jm.run_job_sync(job["job_id"])
    failed = jm.get_job(job["job_id"])
    assert failed is not None
    assert failed["status"] == "failed"
    assert "ffprobe exploded" in str(failed["error"])
    assert all(c.get("duration_s") != 45.0 for c in failed["clips"])

    # When probing succeeds without a measured hook_score, virality_score stays None.
    monkeypatch.setattr("hawedit.ingest.probe_duration_ms", lambda _p: 12_340)
    job2 = jm.submit_job(str(MEDIA), start_worker=False)
    jm.run_job_sync(job2["job_id"])
    done = jm.get_job(job2["job_id"])
    assert done is not None and done["status"] == "completed"
    assert done["clips"][0]["duration_s"] == 12.34
    assert done["clips"][0]["virality_score"] is None


def test_job_manager_queue_cap_is_atomic_under_concurrent_submissions(tmp_path: Path) -> None:
    """Fix #3: Parallel submissions cannot race past max_active."""
    jm = web.JobManager(tmp_path / "jobs")
    barrier = threading.Barrier(8)
    accepted: list[str] = []
    rejected: list[str] = []
    guard = threading.Lock()

    def _worker(idx: int) -> None:
        barrier.wait(timeout=5.0)
        try:
            res = jm.submit_job(
                str(MEDIA),
                client_token=f"concurrent-token-{idx:04d}",
                start_worker=False,
                desktop_mode=True,
                max_active=2,
            )
            with guard:
                accepted.append(res["job_id"])
        except web.JobQueueFullError as exc:
            with guard:
                rejected.append(str(exc))

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert len(accepted) == 2
    assert len(rejected) == 6
    assert jm.active_queue_depth() == 2


def test_upload_receive_does_not_verify_acls_per_chunk_and_large_source_skips_http_rehash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fixes #4, #5 & #13: O(1) ACL checks, fast large-file HTTP validation, and ticket GC."""
    data = MEDIA.read_bytes()
    store = UploadStore(tmp_path / "uploads")
    verify_calls = 0
    orig_verify = store._verify

    def _counted_verify() -> None:
        nonlocal verify_calls
        verify_calls += 1
        orig_verify()

    monkeypatch.setattr(store, "_verify", _counted_verify)
    ticket = store.begin("podcast.mp4", len(data))
    verify_calls = 0

    class _SmallChunkReader:
        def __init__(self, payload: bytes) -> None:
            self._buf = io.BytesIO(payload)

        def read(self, size: int = -1, /) -> bytes:
            # Force 20+ chunks to prove _verify is O(1) rather than O(chunks).
            return self._buf.read(min(size if size > 0 else 16_384, 16_384))

    source = store.receive(ticket["upload_id"], _SmallChunkReader(data), len(data))
    assert verify_calls <= 15, f"Expected O(1) ACL checks during streaming, got {verify_calls}"

    # Force fast-path threshold below fixture size to verify the >64 MiB HTTP path cleanly.
    monkeypatch.setattr(studio_uploads, "_FAST_SOURCE_HASH_THRESHOLD_BYTES", 1024)
    full_hash_calls = 0
    orig_sha = studio_uploads._sha256

    def _counted_sha(path: Path) -> str:
        nonlocal full_hash_calls
        full_hash_calls += 1
        return orig_sha(path)

    monkeypatch.setattr(studio_uploads, "_sha256", _counted_sha)
    path, digest, full_verified = store.source_for_job(source["source_id"])
    assert path.is_file()
    assert digest == source["sha256"]
    assert full_verified is False
    assert full_hash_calls == 0

    # Tampering head/tail bytes is still caught immediately even on the fast path.
    orig_bytes = path.read_bytes()
    mtime_ns = path.stat().st_mtime_ns
    path.write_bytes(bytes([orig_bytes[0] ^ 0xFF]) + orig_bytes[1:])
    os.utime(path, ns=(mtime_ns, mtime_ns))
    with pytest.raises(UploadError, match="changed"):
        store.source_for_job(source["source_id"])
    path.write_bytes(orig_bytes)

    # Expired reservation tickets are pruned cleanly without touching ready sources.
    exp = store.begin("expired.mp4", 10)
    tpath = store.root / "tickets" / f"{exp['upload_id']}.json"
    rec = json.loads(tpath.read_text(encoding="utf-8"))
    rec["expires_at"] = 1.0
    tpath.write_text(json.dumps(rec), encoding="utf-8")
    assert store.prune_expired_tickets(max_age_s=60.0) == 1
    assert not tpath.exists()
    assert (store.root / "tickets" / f"{source['source_id']}.json").is_file()


def test_probe_hyperframes_readiness_requires_gsap_and_chrome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix #6: HyperFrames doctor warns if vendored gsap.min.js or Chrome is missing."""
    import hawedit.v8.hyperframes_subs as hf_subs

    fake_cli = tmp_path / "hyperframes.mjs"
    fake_cli.write_text("// stub", encoding="utf-8")
    fake_gsap = tmp_path / "gsap.min.js"
    fake_gsap.write_text("// gsap", encoding="utf-8")
    fake_chrome = tmp_path / "chrome.exe"
    fake_chrome.write_text("stub", encoding="utf-8")

    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/node" if name == "node" else None)
    monkeypatch.setattr(hf_subs, "find_hyperframes_cli", lambda: fake_cli)

    monkeypatch.setattr(hf_subs, "find_vendored_gsap", lambda _cli=None: None)
    monkeypatch.setattr(hf_subs, "find_hyperframes_chrome", lambda: fake_chrome)
    chk_no_gsap = probe_hyperframes_readiness()
    assert chk_no_gsap.status == "warn"
    assert "gsap.min.js" in chk_no_gsap.summary

    monkeypatch.setattr(hf_subs, "find_vendored_gsap", lambda _cli=None: fake_gsap)
    monkeypatch.setattr(hf_subs, "find_hyperframes_chrome", lambda: None)
    chk_no_chrome = probe_hyperframes_readiness()
    assert chk_no_chrome.status == "warn"
    assert "Chrome/Chromium" in chk_no_chrome.summary

    monkeypatch.setattr(hf_subs, "find_hyperframes_chrome", lambda: fake_chrome)
    chk_ok = probe_hyperframes_readiness()
    assert chk_ok.status == "ok"


def test_studio_and_review_html_emit_security_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix #7: Studio dashboard and review HTML emit CSP, X-Frame-Options & Referrer-Policy."""
    status, headers, _ = _handle_request(b"GET / HTTP/1.1\r\nHost: localhost:8080\r\n\r\n")
    assert status == 200
    assert headers["x-frame-options"] == "DENY"
    assert headers["referrer-policy"] == "no-referrer"
    assert headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'none'" in headers["content-security-policy"]

    jm = web.JobManager(tmp_path / "jobs")
    monkeypatch.setattr(web, "JOB_MANAGER", jm)
    review_dir = jm._jobs_dir / "job-sec-1" / "v8"
    review_dir.mkdir(parents=True)
    (review_dir / "client-review.html").write_text(
        "<!doctype html><html><head></head><body>ok</body></html>", encoding="utf-8"
    )
    r_status, r_headers, _ = _handle_request(
        b"GET /api/jobs/job-sec-1/review.html HTTP/1.1\r\nHost: localhost:8080\r\n\r\n"
    )
    assert r_status == 200
    assert r_headers["x-frame-options"] == "DENY"
    assert "connect-src 'none'" in r_headers["content-security-policy"]
    assert "frame-ancestors 'none'" in r_headers["content-security-policy"]


def test_youtube_source_fails_stop_when_ffmpeg_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix #8: resolve_youtube_source fails loudly if pinned FFmpeg cannot be resolved."""
    monkeypatch.setattr(
        "shutil.which", lambda name: "/usr/bin/yt-dlp" if name == "yt-dlp" else None
    )
    monkeypatch.setattr("hawedit.captions.find_ffmpeg", lambda: None)
    with pytest.raises(ValueError, match="FFmpeg"):
        resolve_youtube_source("https://youtu.be/RO1PmSoqmCM", tmp_path)


def test_verified_v8_job_preserves_completed_status_and_stages_after_reload(
    tmp_path: Path,
) -> None:
    """Fix #9: Reloading a completed V8 job with verified evidence keeps status and stages."""
    root = tmp_path / "jobs"
    job_id = "job-v8-verified"
    job_dir = root / job_id
    job_dir.mkdir(parents=True)
    job_doc = web.JobInfo(
        job_id=job_id,
        source="C:/studio/episode.mp4",
        status="completed",
        stage="delivery",
        stage_index=6,
        progress_percent=100,
        created_at=100.0,
        updated_at=200.0,
        headline="«ناونیشانی تاقیکردنەوە»",
        clips=[],
        stages=[
            {"stage": "stage0_ingest", "state": "completed"},
            {"stage": "v8_episode_compile", "state": "completed"},
        ],
    ).to_dict()
    (job_dir / "job.json").write_text(json.dumps(job_doc), encoding="utf-8")
    report_doc = {
        "engine": "v8",
        "episode_manifest": {
            "clips": [{"clip_id": "clip-r01", "delivery_dir": "v8", "title_ckb": "ناونیشان"}]
        },
        "v8_episode": {
            "clips": {"clip-r01": {"mp4": "v8/clip-r01.v8.mp4"}},
            "clip_meta": {
                "clip-r01": {
                    "duration_s": 42.5,
                    "sha256": "a" * 64,
                    "grill_passed": True,
                }
            },
        },
    }
    (job_dir / "report.json").write_text(json.dumps(report_doc), encoding="utf-8")

    view = read_historical_job(root, job_id)
    assert view["status"] == "completed"
    assert view["v8_verified"] is True
    assert view["publication_verified"] is False
    assert view["code"] == "v8_verified_complete"
    assert view["stages"] == [
        {"stage": "stage0_ingest", "state": "completed"},
        {"stage": "v8_episode_compile", "state": "completed"},
    ]


def test_kurdish_insight_callouts_generalize_to_unseen_domains_without_zar_tokens() -> None:
    """Fix #10 & #16: No Zar-episode nouns in shared lexicons; unseen topics get insight cards."""
    for zar_specific in (
        "شناوە",
        "شناوەکەن",
        "توات",
        "واتسئەپ",
        "تەلێگرام",
        "داتاکانت",
        "چاتەکانت",
        "مەوعید",
    ):
        assert zar_specific not in CKB_CLIMAX_MARKERS
        assert zar_specific not in CKB_INSIGHT_ANCHORS

    # Unseen sports/medicine Kurdish words containing zero Tier-1 anchor keywords.
    tokens = [
        "لە",
        "یاریگای",
        "تۆپی",
        "پێدا",
        "ڕاهێنانی",
        "بەردەوامی",
        "دڵ",
        "بەهێز",
        "دەکات",
        "پزیشکانی",
        "وەرزشی",
        "پشکنینی",
        "هەناسەدان",
        "پێشنیار",
        "دەکەن",
        "بۆ",
        "یاریزانان",
        "بە",
        "تایبەت",
        "لە",
        "کاتی",
        "پێشبڕکێی",
        "نێودەوڵەتی",
        "بەرزدا",
    ]
    words: list[Word] = []
    t_ms = 12_000
    for tok in tokens:
        words.append(Word(tok, t_ms, t_ms + 320, 0.99))
        t_ms += 380

    cards = extract_kurdish_insight_callouts(words, duration_ms=34_000, max_cards=1)
    assert len(cards) == 1
    assert cards[0].text_ckb.startswith("خاڵی سەرەکی | ")
    assert len(cards[0].text_ckb.split("|", 1)[1].strip()) >= 10


def test_shared_sha256_file_and_v13_version_constant(tmp_path: Path) -> None:
    """Fixes #16 & #17: Single shared sha256_file helper and consistent V13 branding constant."""
    sample = tmp_path / "sample.bin"
    payload = b"hawedit-v14-audit-hardening" * 100
    sample.write_bytes(payload)
    assert sha256_file(sample) == hashlib.sha256(payload).hexdigest()
    assert HAWEDIT_ENGINE_VERSION == "V13"


def test_job_manager_prune_asr_cache_evicts_dangling_and_oldest(tmp_path: Path) -> None:
    """Fix #13: ASR cache pruning drops dangling pointers and bounds manifest count."""
    jm = web.JobManager(tmp_path / "jobs")
    cache_dir = jm._v8_asr_cache_dir()
    cache_dir.mkdir(parents=True)

    # 1 dangling manifest pointing to nonexistent transcript.
    (cache_dir / f"{'0' * 64}.json").write_text(
        json.dumps({"source_sha256": "0" * 64, "transcript_rel": "missing/t.json"}),
        encoding="utf-8",
    )
    # 3 valid manifests.
    for idx in range(3):
        t_file = jm._jobs_dir / f"job-{idx}" / "transcript.json"
        t_file.parent.mkdir(parents=True)
        t_file.write_text("{}", encoding="utf-8")
        manifest = cache_dir / f"{str(idx + 1) * 64}.json"
        manifest.write_text(
            json.dumps(
                {
                    "source_sha256": str(idx + 1) * 64,
                    "transcript_rel": f"job-{idx}/transcript.json",
                }
            ),
            encoding="utf-8",
        )
        time.sleep(0.02)

    removed = jm.prune_asr_cache(max_entries=2)
    assert removed == 2
    remaining = sorted(p.name for p in cache_dir.glob("*.json"))
    assert len(remaining) == 2
    assert f"{'0' * 64}.json" not in remaining


def test_job_manager_persists_job_json_outside_global_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix #18: JobManager atomic disk writes must not hold the global _lock."""
    from hawedit.atomic_fs import write_text_atomic as orig_write

    jm = web.JobManager(tmp_path / "jobs")
    lock_states: list[bool] = []

    def _spy_write(path: Path, text: str) -> None:
        if path.name == "job.json":
            lock_states.append(jm._lock.locked())
        orig_write(path, text)

    monkeypatch.setattr(web, "write_text_atomic", _spy_write)
    job = jm.submit_job(str(MEDIA), start_worker=False, desktop_mode=True)
    jm.update_job_caption(job["job_id"], "«سەردێڕی نوێ»")
    assert lock_states and all(locked is False for locked in lock_states)


def test_v8_worker_reuses_verified_sha256_and_catches_post_enqueue_tampering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix #4: Verified source_sha256 skips worker re-hash; large sources verify once."""
    import sys
    import types

    jm = web.JobManager(tmp_path / "jobs")
    src = tmp_path / "source.mp4"
    src.write_bytes(MEDIA.read_bytes())
    real_sha = sha256_file(src)

    hash_calls = 0
    orig_sha = web._sha256_file

    def _spy_sha(path: Path) -> str:
        nonlocal hash_calls
        if path.resolve() == src.resolve():
            hash_calls += 1
        return orig_sha(path)

    monkeypatch.setattr(web, "_sha256_file", _spy_sha)

    stub_ep = types.ModuleType("hawedit.v8.episode")
    stub_ep.V8EpisodeConfig = V8EpisodeConfig  # type: ignore[attr-defined]
    stub_ep.compile_v8_episode = lambda *_a, **_kw: types.SimpleNamespace(  # type: ignore[attr-defined]
        clips=(),
        review_html_path=None,
        all_grills_passed=False,
        total_wall_s=0.1,
    )
    monkeypatch.setitem(sys.modules, "hawedit.v8.episode", stub_ep)

    # 1. Already verified at HTTP enqueue -> 0 source re-hashes in worker.
    job1 = jm.submit_job(
        str(src),
        options={"engine": "v8", "use_omni_asr": True},
        start_worker=False,
        desktop_mode=True,
        source_sha256=real_sha,
        source_hash_verified=True,
    )
    jm.run_job_sync(job1["job_id"])
    assert hash_calls == 0

    # 2. Fast-path unverified large source with tampered bytes -> fails loudly after 1 hash.
    job2 = jm.submit_job(
        str(src),
        options={"engine": "v8", "use_omni_asr": True},
        start_worker=False,
        desktop_mode=True,
        source_sha256="0" * 64,
        source_hash_verified=False,
    )
    jm.run_job_sync(job2["job_id"])
    failed = jm.get_job(job2["job_id"])
    assert hash_calls == 1
    assert failed is not None and failed["status"] == "failed"
    assert "changed after upload" in str(failed["error"])
