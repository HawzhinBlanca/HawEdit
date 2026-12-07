"""Focused regression suite covering all 17 Ponytail-ultra audit fixes (D-403)."""

from __future__ import annotations

import errno
import hashlib
import http.client
import io
import json
import math
import os
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import types
import wave
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import IO, Any
from unittest.mock import MagicMock

import pytest

from hawedit import asr, atomic_fs, captions, credentials, gate, ingest, pipeline, web
from hawedit.artifact_bundle import ArtifactBundle, BundleError
from hawedit.captions import CaptionStyle, CaptionVerificationError
from hawedit.clip import DiscoveryPath, Qc
from hawedit.content_type import resolve_effective_configuration
from hawedit.delivery import DeliveryError
from hawedit.discovery import MergedCandidate
from hawedit.events import RunEvent, RunState
from hawedit.ingest import IngestResult, SpeechSegment
from hawedit.judge import KURDISH_EDITORIAL_JUDGE, JudgeVerdict
from hawedit.measure import measure_clip
from hawedit.normalize import normalize_sorani
from hawedit.pipeline import StageSkipped, _render_episode_single_clip, run_pipeline
from hawedit.render import Encoder, Reframe, RenderResult
from hawedit.sentences import segment_sentences
from hawedit.transcripts import (
    AsrProvenance,
    NormalizedTranscript,
    RawTranscript,
    Word,
    validate_media_id,
)
from hawedit.v8 import broll, compiler, episode, instagram, omni_http_asr, story_editor
from hawedit.v8.compiler import (
    SubtitleArtifact,
    V8CompileResult,
    _cached_source_sha256,
    _safe_clip_media_id,
    remux_v8_clip_subtitles,
)
from hawedit.v8.delivery_pack import DeliveryPackError
from hawedit.v8.episode import V8EpisodeConfig, compile_v8_episode
from hawedit.v8.instagram import InstagramClient, InstagramError, publish_approved
from hawedit.v8.omni_http_asr import (
    OmniHttpAsrError,
    _cut_wav_slice,
    _default_transport,
    _parse_aligned_words,
)
from hawedit.v8.schema import DirectorScript, WordRepair
from hawedit.v8.story_editor import (
    MultiCutStoryRecipe,
    WordSpan,
    _load_pcm16_mono,
    _load_pcm16_mono_slice,
    compile_story_to_assembly_spans,
)
from hawedit.v8.team_review import ReviewStore, load_release_candidates, team_cli

ROOT = Path(__file__).resolve().parents[1]


def _write_16k_mono_pcm16_wav(path: Path, samples: list[int]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16_000)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return path


def _read_wav_samples(path: Path) -> tuple[int, list[int]]:
    with wave.open(str(path), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    count = len(raw) // 2
    return sr, list(struct.unpack(f"<{count}h", raw))


# --- #1 & #7: team_review.py ---------------------------------------------------------------


@pytest.mark.parametrize(
    "bind_ip",
    ["0.0.0.0", "169.254.1.1", "224.0.0.1", "240.0.0.1", "8.8.8.8"],
)
def test_team_cli_rejects_unsafe_bind_addresses_even_with_tls(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], bind_ip: str
) -> None:
    ep = tmp_path / "ep"
    ep.mkdir()
    store = tmp_path / "store"
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_text("dummy-cert", encoding="utf-8")
    key.write_text("dummy-key", encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        team_cli(
            [
                "--state",
                str(store),
                "serve",
                str(ep),
                "--bind",
                bind_ip,
                "--tls-cert",
                str(cert),
                "--tls-key",
                str(key),
            ]
        )
    assert exc_info.value.code == 2
    assert "private interface and TLS" in capsys.readouterr().err


def test_load_release_candidates_accepts_dotted_clip_id_and_rejects_traversal(
    tmp_path: Path,
) -> None:
    ep = tmp_path / "ep"
    ep.mkdir()
    snap = tmp_path / "snap"
    snap.mkdir()
    clip_id = "ep.29-r01-mc"
    (ep / "episode.v8.json").write_text(
        json.dumps({"clips": [{"clip_id": clip_id, "grill_passed": True}]}),
        encoding="utf-8",
    )
    with zipfile.ZipFile(ep / f"{clip_id}.v8.social.zip", "w") as zf:
        zf.writestr("reel.mp4", b"video-data")
        zf.writestr("post.txt", "Dotted clip caption")

    clips = load_release_candidates(ep, snap)
    assert len(clips) == 1
    loaded = next(iter(clips.values()))
    assert loaded.package.name == f"{clip_id}.zip"
    assert loaded.post == "Dotted clip caption"

    for bad_id in ("ep..29-r01", ".leading-dot"):
        bad_ep = tmp_path / f"bad_{bad_id.replace('.', '_')}"
        bad_ep.mkdir()
        (bad_ep / "episode.v8.json").write_text(
            json.dumps({"clips": [{"clip_id": bad_id, "grill_passed": True}]}),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="Invalid candidate identifier"):
            load_release_candidates(bad_ep, tmp_path / f"snap_{bad_id.replace('.', '_')}")


# --- #2: gate.py AST-normalized Python 3.11/3.12 coverage parity ---------------------------


def test_get_executable_lines_normalizes_py311_py312_ast_constructs() -> None:
    src = (
        "from typing import Protocol\n"
        "\n"
        "def default_count() -> int:\n"
        "    return 3\n"
        "\n"
        "class Worker(Protocol):\n"
        "    def run(\n"
        "        self,\n"
        "        item: str,\n"
        "    ) -> str: ...\n"
        "\n"
        "def process(\n"
        "    alpha: str,\n"
        "    count: int = default_count(),\n"
        ") -> tuple[\n"
        "    str,\n"
        "    int,\n"
        "]:\n"
        "    if (\n"
        "        alpha\n"
        "        and count > 0\n"
        "    ):\n"
        "        with (\n"
        "            open(__file__, encoding='utf-8')\n"
        "        ) as _fh:\n"
        "            msg = (\n"
        '                f"prefix {alpha} "\n'
        '                f"static continuation line"\n'
        "            )\n"
        "            picked = (\n"
        '                "chosen"\n'
        "                if count > 1\n"
        '                else "other"\n'
        "            )\n"
        "            kept = [\n"
        "                ch\n"
        "                for ch in alpha\n"
        "                if ch.isalpha()\n"
        "            ]\n"
        "            return (msg, count if kept else len(picked))\n"
        '    return ("", 0)\n'
    )
    lines = src.splitlines()

    def _ln(needle: str) -> int:
        matches = [i + 1 for i, text in enumerate(lines) if needle in text]
        assert len(matches) == 1, f"expected 1 match for {needle!r}, got {matches}"
        return matches[0]

    code = compile(src, "synthetic_parity.py", "exec")
    normalized = gate.get_executable_lines(code, source=src)

    # Excluded version-dependent lines across Python 3.11 vs 3.12:
    assert _ln("item: str,") not in normalized
    assert _ln(") -> str: ...") not in normalized
    assert _ln("alpha: str,") not in normalized
    assert _ln(") -> tuple[") not in normalized
    assert _ln("if (") not in normalized
    assert _ln("with (") not in normalized
    assert _ln('f"static continuation line"') not in normalized
    assert _ln('"chosen"') not in normalized
    assert _ln("                ch") not in normalized

    # Preserved executable lines (defaults, expressions, normal statements):
    assert _ln("def process(") in normalized
    assert _ln("count: int = default_count(),") in normalized
    assert _ln("return 3") in normalized
    assert _ln("if count > 1") in normalized
    assert _ln("return (msg, count if kept else len(picked))") in normalized
    assert _ln('return ("", 0)') in normalized


# --- #3: broll.py portable default cache dir -----------------------------------------------


def test_default_broll_cache_dir_is_portable_and_honors_env(tmp_path: Path) -> None:
    assert str(broll.DEFAULT_BROLL_CACHE_DIR).lower() != r"d:\hawedit-media\broll_cache"
    custom = tmp_path / "custom_broll_cache"

    # Probe in fresh subprocesses so importlib.reload never replaces broll.BRollError in-process.
    probe = "from hawedit.v8.broll import DEFAULT_BROLL_CACHE_DIR; print(DEFAULT_BROLL_CACHE_DIR)"
    env_custom = {**os.environ, "HAWEDIT_BROLL_CACHE_DIR": str(custom)}
    res_custom = subprocess.run(
        [sys.executable, "-c", probe],
        env=env_custom,
        capture_output=True,
        text=True,
        check=True,
        timeout=30.0,
    )
    assert Path(res_custom.stdout.strip()) == custom

    env_unset = {k: v for k, v in os.environ.items() if k != "HAWEDIT_BROLL_CACHE_DIR"}
    res_default = subprocess.run(
        [sys.executable, "-c", probe],
        env=env_unset,
        capture_output=True,
        text=True,
        check=True,
        timeout=30.0,
    )
    expected_default = Path.home() / ".cache" / "hawedit" / "broll_cache"
    assert Path(res_default.stdout.strip()) == expected_default


# --- #4: compiler.py _safe_clip_media_id ---------------------------------------------------


def test_safe_clip_media_id_normalizes_kurdish_traversal_and_reserved_names() -> None:
    long_kurdish = "کوردستان_پۆدکاست_" * 8  # > 100 chars and > 180 UTF-8 bytes
    assert len(long_kurdish) > 100
    assert len(long_kurdish.encode("utf-8")) > 180

    cases = [
        long_kurdish,
        "ep..29",
        ".leading",
        "CON",
        "CON.mp4",
        "clip...   ",
        "   ...   ",
    ]
    for raw in cases:
        mid = _safe_clip_media_id(raw)
        assert validate_media_id(mid) == mid
        assert len(mid.encode("utf-8")) <= 180
        assert ".." not in mid
        assert not mid.startswith((".", " "))
        assert not mid.endswith((".", " "))
        assert mid.split(".", 1)[0].upper() != "CON"


# --- #5: instagram.py HTTP validation, bounded post.txt, schema migration & lease recovery -


def test_instagram_client_rejects_redirect_and_oversized_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _MetaStubHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "https://attacker.invalid/steal")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif self.path == "/overflow":
                payload = b'{"x":"' + (b"a" * (256 * 1024 + 64)) + b'"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            else:
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    monkeypatch.setattr(instagram, "HTTPSConnection", http.client.HTTPConnection)
    with ThreadingHTTPServer(("127.0.0.1", 0), _MetaStubHandler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            host = f"127.0.0.1:{server.server_port}"
            client = InstagramClient("tok")
            assert client.call(host, "GET", "/ok", None, {}) == {"ok": True}
            with pytest.raises(InstagramError, match="HTTP 302"):
                client.call(host, "GET", "/redirect", None, {})
            with pytest.raises(InstagramError, match="exceeded"):
                client.call(host, "GET", "/overflow", None, {})
        finally:
            server.shutdown()
            thread.join()


def _make_approved_package(store: ReviewStore, path: Path, caption: str) -> str:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("reel.mp4", b"video-bytes")
        zf.writestr("post.txt", caption)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    scores = dict.fromkeys(("opening", "payoff", "meaning", "caption_accuracy", "framing"), 5)
    store.record(digest, ("approver", True), {"decision": "approve", "notes": "", "scores": scores})
    return digest


def test_publish_approved_bounds_caption_migrates_schema_and_recovers_leases(
    tmp_path: Path,
) -> None:
    class _FakeMeta(InstagramClient):
        def __init__(self, status_code: str = "FINISHED") -> None:
            super().__init__("tok")
            self.status_code = status_code
            self.create_calls = 0
            self.upload_calls = 0
            self.publish_calls = 0

        def graph(self, route: str, fields: dict[str, str] | None = None) -> dict[str, Any]:
            if route.endswith("/media"):
                self.create_calls += 1
                return {"id": "777001"}
            if route.endswith("/media_publish"):
                self.publish_calls += 1
                return {"id": "999001"}
            return {"status_code": self.status_code}

        def upload(self, container: str, movie: IO[bytes], size: int) -> None:
            del container, size
            movie.read()
            self.upload_calls += 1

    # 1. > 64 KiB post.txt is refused before calling Meta.
    store1 = ReviewStore(tmp_path / "s1")
    big_pkg = tmp_path / "big.zip"
    _make_approved_package(store1, big_pkg, "x" * (64 * 1024 + 1))
    api1 = _FakeMeta()
    with pytest.raises(ValueError, match=r"post\.txt exceeds"):
        publish_approved(store1, big_pkg, "12345", api1)
    assert api1.create_calls == 0

    # 2. Legacy 5-column SQLite schema is migrated idempotently.
    store2 = ReviewStore(tmp_path / "s2")
    pkg2 = tmp_path / "pkg2.zip"
    bundle2 = _make_approved_package(store2, pkg2, "Legacy schema test")
    with sqlite3.connect(store2.db) as db:
        db.execute(
            "CREATE TABLE instagram("
            "bundle TEXT, account TEXT, container TEXT, phase TEXT, receipt TEXT, "
            "PRIMARY KEY(bundle, account))"
        )
        db.commit()
    api2 = _FakeMeta()
    assert publish_approved(store2, pkg2, "12345", api2) == "999001"
    with sqlite3.connect(store2.db) as db:
        cols = {r[1] for r in db.execute("PRAGMA table_info(instagram)").fetchall()}
        assert "phase_updated_at" in cols
        row = db.execute(
            "SELECT phase, phase_updated_at FROM instagram WHERE bundle=?", (bundle2,)
        ).fetchone()
        assert row is not None and row[0] == "published" and float(row[1]) > 0.0

    # 3. Expired 'creating' lease recovers; fresh 'creating' lease is still rejected.
    store3 = ReviewStore(tmp_path / "s3")
    pkg3 = tmp_path / "pkg3.zip"
    bundle3 = _make_approved_package(store3, pkg3, "Lease creating test")
    with sqlite3.connect(store3.db) as db:
        db.execute(
            "CREATE TABLE instagram("
            "bundle TEXT, account TEXT, container TEXT, phase TEXT, receipt TEXT, "
            "phase_updated_at REAL DEFAULT 0.0, PRIMARY KEY(bundle, account))"
        )
        db.execute(
            "INSERT INTO instagram VALUES(?,?,?,?,?,?)",
            (bundle3, "12345", "", "creating", "", time.time()),
        )
        db.commit()
    api3 = _FakeMeta()
    with pytest.raises(ValueError, match="already in progress"):
        publish_approved(store3, pkg3, "12345", api3, stale_lease_s=60.0)
    with sqlite3.connect(store3.db) as db:
        db.execute(
            "UPDATE instagram SET phase_updated_at=? WHERE bundle=?",
            (time.time() - 3600.0, bundle3),
        )
        db.commit()
    assert publish_approved(store3, pkg3, "12345", api3, stale_lease_s=60.0) == "999001"
    assert api3.create_calls == 1 and api3.upload_calls == 1

    # 4. Expired 'uploading' lease reconciles via status_code (FINISHED skips re-upload).
    store4 = ReviewStore(tmp_path / "s4")
    pkg4 = tmp_path / "pkg4.zip"
    bundle4 = _make_approved_package(store4, pkg4, "Lease uploading finished")
    with sqlite3.connect(store4.db) as db:
        db.execute(
            "CREATE TABLE instagram("
            "bundle TEXT, account TEXT, container TEXT, phase TEXT, receipt TEXT, "
            "phase_updated_at REAL DEFAULT 0.0, PRIMARY KEY(bundle, account))"
        )
        db.execute(
            "INSERT INTO instagram VALUES(?,?,?,?,?,?)",
            (bundle4, "12345", "777001", "uploading", "", time.time() - 3600.0),
        )
        db.commit()
    api4 = _FakeMeta(status_code="FINISHED")
    assert publish_approved(store4, pkg4, "12345", api4, stale_lease_s=60.0) == "999001"
    assert api4.upload_calls == 0 and api4.publish_calls == 1

    # 5. Expired 'uploading' lease with EXPIRED status deletes dead row and raises InstagramError.
    store5 = ReviewStore(tmp_path / "s5")
    pkg5 = tmp_path / "pkg5.zip"
    bundle5 = _make_approved_package(store5, pkg5, "Lease uploading expired")
    with sqlite3.connect(store5.db) as db:
        db.execute(
            "CREATE TABLE instagram("
            "bundle TEXT, account TEXT, container TEXT, phase TEXT, receipt TEXT, "
            "phase_updated_at REAL DEFAULT 0.0, PRIMARY KEY(bundle, account))"
        )
        db.execute(
            "INSERT INTO instagram VALUES(?,?,?,?,?,?)",
            (bundle5, "12345", "777002", "uploading", "", time.time() - 3600.0),
        )
        db.commit()
    api5 = _FakeMeta(status_code="EXPIRED")
    with pytest.raises(InstagramError, match="EXPIRED"):
        publish_approved(store5, pkg5, "12345", api5, stale_lease_s=60.0)
    with sqlite3.connect(store5.db) as db:
        assert db.execute("SELECT 1 FROM instagram WHERE bundle=?", (bundle5,)).fetchone() is None


# --- #6: compiler.py atomic cover staging & episode.py quarantine sidecars ------------------


def test_remux_v8_clip_subtitles_cover_failure_preserves_live_mp4_and_cleans_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clip_id = "coverfail-r01"
    mp4 = tmp_path / f"{clip_id}.v8.mp4"
    clean = tmp_path / f"{clip_id}.v8.clean.mp4"
    srt = tmp_path / f"{clip_id}.v8.srt"
    cover = tmp_path / f"{clip_id}.v8.cover.png"
    social = tmp_path / f"{clip_id}.v8.social.zip"
    words_json = tmp_path / f"{clip_id}.words.json"
    script_json = tmp_path / f"{clip_id}.director.json"

    mp4.write_bytes(b"LIVE_MP4_ORIGINAL_BYTES")
    clean.write_bytes(b"CLEAN_BASE_BYTES")
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nLIVE\n", encoding="utf-8")
    cover.write_bytes(b"\x89PNG\r\n\x1a\nLIVE_COVER")
    social.write_bytes(b"LIVE_SOCIAL_ZIP")
    script = DirectorScript(clip_id=clip_id, hook_title_ckb="سەرەتا")
    script_json.write_text(script.to_json(indent=2), encoding="utf-8")
    words_json.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "duration_ms": 1500,
                "fps": 25.0,
                "width": 1080,
                "height": 1920,
                "sub_engine": "skia",
                "words": [{"w": "مانگە", "start_ms": 0, "end_ms": 800, "conf": 0.99}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    class _FakeSub:
        def render_subtitles(
            self,
            *,
            words: Any,
            script: DirectorScript,
            clip_duration_ms: int,
            out_dir: Path,
            engine: Any,
        ) -> SubtitleArtifact:
            del words, clip_duration_ms
            ov = out_dir / f"{script.clip_id}.v8.overlay.mov"
            ov.write_bytes(b"staged-overlay")
            ass = out_dir / f"{script.clip_id}.v8.ass"
            ass.write_bytes(b"staged-ass")
            return SubtitleArtifact(engine=engine, ass_path=ass, overlay_path=ov, chunk_count=1)

    monkeypatch.setattr(
        compiler,
        "composite_subtitle_overlay_onto_clean_base",
        lambda _clean, _ov, out_mp4, **_kw: (out_mp4.write_bytes(b"STAGED_NEW_MP4"), out_mp4)[1],
    )
    monkeypatch.setattr(
        "hawedit.v8.delivery_pack.extract_v8_cover_png",
        lambda *_a, **_kw: (_ for _ in ()).throw(DeliveryPackError("cover extraction boom")),
    )

    with pytest.raises(DeliveryPackError, match="cover extraction boom"):
        remux_v8_clip_subtitles(
            mp4,
            [WordRepair(0, "مانگە", "مانگ", "fix")],
            enable_grill=False,
            subtitle_renderer=_FakeSub(),
        )

    assert mp4.read_bytes() == b"LIVE_MP4_ORIGINAL_BYTES"
    assert srt.read_text(encoding="utf-8").endswith("LIVE\n")
    assert cover.read_bytes() == b"\x89PNG\r\n\x1a\nLIVE_COVER"
    assert social.read_bytes() == b"LIVE_SOCIAL_ZIP"
    assert not (tmp_path / f"{clip_id}.remux_stage.mp4").exists()
    assert not list(tmp_path.glob(".rmx_*"))
    assert not list(tmp_path.glob(f".{clip_id}_remux_sub_*"))


def test_episode_quarantine_moves_all_delivery_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "ep_quarantine.mp4"
    src.write_bytes(b"FAKE_MP4")
    wav_path = _write_16k_mono_pcm16_wav(tmp_path / "ep.wav", [0] * (16_000 * 3))
    tokens = ["ئەمە", "چیرۆکی", "یەکەمە", "بەڕاستی.", "ئەمە", "چیرۆکی", "دووەمە", "تەواو."]
    words = [
        Word(w=tok, start_ms=100 + idx * 300, end_ms=350 + idx * 300, conf=0.98)
        for idx, tok in enumerate(tokens)
    ]
    transcript_json = tmp_path / "ep.transcript.json"
    transcript_json.write_text(
        json.dumps(
            {
                "words": [
                    {"w": w.w, "start_ms": w.start_ms, "end_ms": w.end_ms, "conf": w.conf}
                    for w in words
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(episode, "probe_duration_ms", lambda _p, _ff: 3000)
    monkeypatch.setattr(episode, "refine_story_pruning", lambda _w, rec, **_kw: rec)
    monkeypatch.setattr(
        episode,
        "verify_story_meaning_preservation",
        lambda _w, rec, **_kw: (rec, types.SimpleNamespace(restored_drop_indices=())),
    )

    recipes = (
        MultiCutStoryRecipe(
            story_id="cand-partial-fail",
            hook_title_ckb="چیرۆکی یەکەم",
            keep_spans=(WordSpan(0, 3, "hook"),),
            drop_ranges=(),
            visual_cues=(),
            viral_score=0.95,
            rationale_ckb="c1",
        ),
        MultiCutStoryRecipe(
            story_id="cand-clean-win",
            hook_title_ckb="چیرۆکی دووەم",
            keep_spans=(WordSpan(4, 7, "hook"),),
            drop_ranges=(),
            visual_cues=(),
            viral_score=0.90,
            rationale_ckb="c2",
        ),
    )

    extra_suffixes = (".v8.srt", ".v8.edl", ".v8.otio", ".v8.cover.png", ".v8.social.zip")
    calls = 0

    def _compiler_partial_then_ok(**kwargs: Any) -> V8CompileResult:
        nonlocal calls
        calls += 1
        out_dir = Path(kwargs["out_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        cid = str(kwargs["clip_id"])
        if calls == 1:
            (out_dir / f"{cid}.v8.mp4").write_bytes(b"bad-mp4")
            for suf in extra_suffixes:
                (out_dir / f"{cid}{suf}").write_bytes(f"bad-{suf}".encode())
            raise DeliveryPackError("failed after partial delivery sidecars")

        mp4 = out_dir / f"{cid}.v8.mp4"
        mp4.write_bytes(b"good-mp4")
        ass = out_dir / f"{cid}.v8.ass"
        ass.write_text("[Script Info]\n", encoding="utf-8")
        script = DirectorScript(clip_id=cid, hook_title_ckb=str(kwargs["semantic_hook_title_ckb"]))
        sp = out_dir / f"{cid}.director.json"
        sp.write_text(script.to_json(indent=2), encoding="utf-8")
        return V8CompileResult(
            clip_id=cid,
            output_mp4=mp4,
            script=script,
            script_path=sp,
            repaired_words=tuple(kwargs["words"]),
            camera_filter="",
            camera_jump_cuts_ms=(),
            subtitles=SubtitleArtifact(engine="libass", ass_path=ass, overlay_path=None),
            locked_crops=(),
            critique=None,
            critique_revisions=0,
            director_backend="local-omni",
            sub_engine="libass",
            effective_fps=25.0,
        )

    out_dir = tmp_path / "ep_out"
    res = compile_v8_episode(
        src,
        out_dir,
        transcript_path=transcript_json,
        audio_wav_path=wav_path,
        story_recipes=recipes,
        config=V8EpisodeConfig(
            director="local-omni",
            story_mode="semantic-multicut",
            max_clips=1,
            overgenerate_candidates=True,
            cold_open=False,
        ),
        clip_compiler=_compiler_partial_then_ok,
        cover_extractor=lambda _mp4, dst, _t: (dst.write_bytes(b"\x89PNG\r\n\x1a\n"), dst)[1],
    )
    assert len(res.clips) == 1
    assert len(res.quarantined) == 1
    q_dir = out_dir / "quarantine"
    q_ev = set(res.quarantined[0]["evidence_files"])
    prefix = "cand-01-cand-partial-fail"
    for suf in (".v8.mp4", *extra_suffixes):
        q_file = q_dir / f"{prefix}{suf}"
        assert q_file.is_file(), f"missing quarantined sidecar {q_file.name}"
        assert q_file.name in q_ev
        expected = b"bad-mp4" if suf == ".v8.mp4" else f"bad-{suf}".encode()
        assert q_file.read_bytes() == expected


# --- #8 & #9: web.py ASR cache key invalidation & evicted legacy preview fallback ----------


def test_v8_asr_cache_invalidates_on_adapter_or_checkpoint_env_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Isolate from any locally installed checkpoints/adapters on the host machine.
    monkeypatch.setattr(
        asr,
        "resolve_champion_checkpoint",
        lambda *_a, **_kw: (_ for _ in ()).throw(asr.ChampionUnavailable("none")),
    )
    monkeypatch.setattr(asr, "discover_default_champion_checkpoint", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        asr,
        "resolve_champion_adapter",
        lambda *_a, **_kw: (_ for _ in ()).throw(asr.ChampionUnavailable("none")),
    )
    monkeypatch.delenv(asr.CHAMPION_ADAPTER_ENV, raising=False)
    monkeypatch.delenv(asr.CHAMPION_CHECKPOINT_ENV, raising=False)

    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    mgr = web.JobManager(jobs_dir=jobs_dir, create_dir=True)
    transcript = jobs_dir / "job-1" / "v8" / ".work" / "transcript.json"
    audio = jobs_dir / "job-1" / "v8" / ".work" / "audio.wav"
    transcript.parent.mkdir(parents=True)
    transcript.write_text('{"words":[]}', encoding="utf-8")
    audio.write_bytes(b"RIFFdemo")

    src_sha = "b" * 64
    base_key = web.JobManager._v8_asr_cache_key(src_sha, web.JobManager._v8_asr_cache_identity())
    mgr._store_cached_v8_asr(src_sha, transcript, audio)
    assert mgr._load_cached_v8_asr(src_sha) == (transcript.resolve(), audio.resolve())

    monkeypatch.setenv(asr.CHAMPION_ADAPTER_ENV, "/models/adapter-v1")
    adapter_v1_key = web.JobManager._v8_asr_cache_key(
        src_sha, web.JobManager._v8_asr_cache_identity()
    )
    assert adapter_v1_key != base_key
    assert mgr._load_cached_v8_asr(src_sha) is None

    monkeypatch.setenv(asr.CHAMPION_ADAPTER_ENV, "/models/adapter-v2")
    adapter_v2_key = web.JobManager._v8_asr_cache_key(
        src_sha, web.JobManager._v8_asr_cache_identity()
    )
    assert adapter_v2_key not in {base_key, adapter_v1_key}

    monkeypatch.delenv(asr.CHAMPION_ADAPTER_ENV, raising=False)
    monkeypatch.setenv(asr.CHAMPION_CHECKPOINT_ENV, "/models/ckpt-v12.pt")
    ckpt_v1_key = web.JobManager._v8_asr_cache_key(src_sha, web.JobManager._v8_asr_cache_identity())
    assert ckpt_v1_key not in {base_key, adapter_v1_key, adapter_v2_key}
    assert mgr._load_cached_v8_asr(src_sha) is None

    monkeypatch.setenv(asr.CHAMPION_CHECKPOINT_ENV, "/models/ckpt-v13.pt")
    ckpt_v2_key = web.JobManager._v8_asr_cache_key(src_sha, web.JobManager._v8_asr_cache_identity())
    assert ckpt_v2_key != ckpt_v1_key


def test_serve_preview_falls_through_to_disk_for_evicted_legacy_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture_mp4 = ROOT / "tests" / "fixtures" / "kurdish-speech-3cuts.mp4"
    payload = fixture_mp4.read_bytes()
    measurement = measure_clip(fixture_mp4).to_dict()

    jobs_dir = tmp_path / "jobs"
    job_id = "evicted-legacy-job"
    clip_id = "clip-one"
    clip_dir = jobs_dir / job_id / "review" / clip_id
    clip_dir.mkdir(parents=True)
    (clip_dir / f"{clip_id}.mp4").write_bytes(payload)
    (clip_dir / f"{clip_id}.measured.json").write_text(json.dumps(measurement), encoding="utf-8")
    (jobs_dir / job_id / "report.json").write_text(
        json.dumps(
            {
                "episode_manifest": {
                    "clips": [{"clip_id": clip_id, "delivery_dir": f"review/{clip_id}"}]
                }
            }
        ),
        encoding="utf-8",
    )

    manager = web.JobManager(jobs_dir)
    manager._jobs.clear()
    assert manager.get_job(job_id) is None
    monkeypatch.setattr(web, "JOB_MANAGER", manager)

    class _MemSock:
        def __init__(self, req: bytes) -> None:
            self.rfile = io.BytesIO(req)
            self.wfile = io.BytesIO()

        def makefile(self, mode: str, *_a: object, **_kw: object) -> io.BytesIO:
            return self.rfile if "r" in mode else self.wfile

        def sendall(self, data: bytes) -> None:
            self.wfile.write(data)

    raw_req = (
        f"GET /api/jobs/{job_id}/clips/{clip_id}/preview HTTP/1.1\r\nHost: localhost:8080\r\n\r\n"
    ).encode("ascii")
    sock = _MemSock(raw_req)
    _ = web.HawEditWebHandler(sock, ("127.0.0.1", 8080), MagicMock())  # type: ignore[arg-type]
    raw_resp = sock.wfile.getvalue()
    head, _, body = raw_resp.partition(b"\r\n\r\n")
    head_lines = head.decode("utf-8").split("\r\n")
    status = int(head_lines[0].split()[1])
    hdrs = {
        k.lower(): v for line in head_lines[1:] if ": " in line for k, v in [line.split(": ", 1)]
    }

    assert status == 200
    assert body == payload
    assert hdrs["etag"].strip('"') == hashlib.sha256(payload).hexdigest()
    assert hdrs["x-hawedit-artifact-state"] == "private-preview"


# --- #10 & #13b: omni_http_asr.py bounds, response cap & stdlib wave slicing ---------------


def test_omni_http_asr_bounds_overflow_and_pure_wave_slicing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. _parse_aligned_words fails-stop on out-of-window timings and clamps slight edge drift.
    with pytest.raises(OmniHttpAsrError, match="outside segment duration"):
        _parse_aligned_words(
            {"words": [{"start": -0.8, "end": 0.4, "confidence": 0.9}]},
            ["سڵاو"],
            seg_start_ms=1000,
            seg_end_ms=3000,
        )
    with pytest.raises(OmniHttpAsrError, match="outside segment duration"):
        _parse_aligned_words(
            {"words": [{"start": 0.1, "end": 2.9, "confidence": 0.9}]},
            ["سڵاو"],
            seg_start_ms=1000,
            seg_end_ms=3000,
        )
    with pytest.raises(OmniHttpAsrError, match="outside segment duration"):
        _parse_aligned_words(
            {"words": [{"start": 1.4, "end": 0.5, "confidence": 0.9}]},
            ["سڵاو"],
            seg_start_ms=1000,
            seg_end_ms=3000,
        )

    clamped = _parse_aligned_words(
        {
            "words": [
                {"start": -0.1, "end": 0.9, "confidence": 0.95},
                {"start": 1.1, "end": 2.2, "confidence": 0.90},
            ]
        },
        ["سڵاو", "کوردستان"],
        seg_start_ms=1000,
        seg_end_ms=3000,
    )
    assert len(clamped) == 2
    assert 1000 <= clamped[0].start_ms < clamped[0].end_ms <= clamped[1].start_ms
    assert clamped[1].start_ms < clamped[1].end_ms <= 3000

    # 2. _default_transport fails-stop when response exceeds _MAX_RESPONSE_BYTES.
    class _BigBodyHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            content_len = int(self.headers.get("Content-Length", "0"))
            if content_len:
                self.rfile.read(content_len)
            body = b"x" * 256
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    monkeypatch.setattr(omni_http_asr, "_MAX_RESPONSE_BYTES", 128)
    with ThreadingHTTPServer(("127.0.0.1", 0), _BigBodyHandler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            transport = _default_transport(timeout_s=5.0)
            with pytest.raises(OmniHttpAsrError, match="exceeded 128 bytes"):
                transport(f"http://127.0.0.1:{server.server_port}/asr", b"body", {})
        finally:
            server.shutdown()
            thread.join()

    # 3. _cut_wav_slice slices 16 kHz mono PCM16 WAV via stdlib wave with zero subprocess calls.
    src_samples = [((i * 13) % 20_000) - 10_000 for i in range(16_000)]
    src_wav = _write_16k_mono_pcm16_wav(tmp_path / "in.wav", src_samples)
    out_wav = tmp_path / "slice.wav"
    monkeypatch.setattr(
        "hawedit.v8.omni_http_asr.subprocess.run",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("subprocess.run must not fire")),
    )
    raw_bytes = _cut_wav_slice(Path("nonexistent-ffmpeg"), src_wav, 250, 750, out_wav)
    assert raw_bytes == out_wav.read_bytes()
    sr, sliced = _read_wav_samples(out_wav)
    assert sr == 16_000
    assert sliced == src_samples[4_000:12_000]


# --- #11 & #20: compiler._cached_source_sha256 & story_editor._load_pcm16_mono_slice -------


def test_cached_source_sha256_and_pcm16_mono_slice_parity(tmp_path: Path) -> None:
    _cached_source_sha256.cache_clear()
    media = tmp_path / "ep.mp4"
    media.write_bytes(b"first-version-bytes")
    st1 = media.stat()
    resolved = str(media.resolve())

    d1 = _cached_source_sha256(resolved, st1.st_mtime_ns, st1.st_size)
    d2 = _cached_source_sha256(resolved, st1.st_mtime_ns, st1.st_size)
    assert d1 == d2 == hashlib.sha256(b"first-version-bytes").hexdigest()
    info = _cached_source_sha256.cache_info()
    assert info.misses == 1 and info.hits == 1

    media.write_bytes(b"second-version-with-different-length")
    st2 = media.stat()
    d3 = _cached_source_sha256(resolved, st2.st_mtime_ns, st2.st_size)
    assert d3 == hashlib.sha256(b"second-version-with-different-length").hexdigest()
    assert d3 != d1
    assert _cached_source_sha256.cache_info().misses == 2

    # _load_pcm16_mono_slice parity against full _load_pcm16_mono without reading full file.
    full_samples = [((i * 17) % 30_000) - 15_000 for i in range(16_000 * 4)]
    wav_path = _write_16k_mono_pcm16_wav(tmp_path / "story.wav", full_samples)
    full_res = _load_pcm16_mono(wav_path)
    slice_res = _load_pcm16_mono_slice(wav_path, 1350, 2700)
    assert full_res is not None and slice_res is not None
    full_arr, full_sr = full_res
    sliced_arr, slice_sr, offset_ms = slice_res
    assert slice_sr == full_sr == 16_000
    assert offset_ms == 1000
    assert len(sliced_arr) < len(full_arr)
    start_idx = (offset_ms // 1000) * slice_sr
    assert list(sliced_arr) == list(full_arr[start_idx : start_idx + len(sliced_arr)])
    assert story_editor._load_pcm16_mono_slice(wav_path, 2000, 1000) is None


# --- #12a, #13a & #14: ingest VAD cache, asr zero-ffmpeg slice & captions fast paths -------


def test_silero_vad_cache_asr_zero_ffmpeg_slice_and_captions_fast_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. #12a: _cached_silero_vad caches per loader callable.
    ingest._cached_silero_vad.cache_clear()
    calls_a = 0
    calls_b = 0

    def loader_a(*, onnx: bool = True) -> object:
        nonlocal calls_a
        assert onnx is True
        calls_a += 1
        return {"model": "a", "n": calls_a}

    def loader_b(*, onnx: bool = True) -> object:
        nonlocal calls_b
        assert onnx is True
        calls_b += 1
        return {"model": "b", "n": calls_b}

    m1 = ingest._cached_silero_vad(loader_a)
    m2 = ingest._cached_silero_vad(loader_a)
    m3 = ingest._cached_silero_vad(loader_b)
    assert m1 is m2 and calls_a == 1
    assert m3 is not m1 and calls_b == 1

    # 2. #13a: asr._cut_speech_regions slices 16 kHz mono PCM16 WAV with zero ffmpeg spawns.
    src_samples = [((i * 29) % 24_000) - 12_000 for i in range(16_000 * 2)]
    wav_path = _write_16k_mono_pcm16_wav(tmp_path / "stage0.wav", src_samples)
    monkeypatch.setattr(
        "hawedit.asr.subprocess.run",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("ffmpeg must not be spawned")),
    )
    monkeypatch.setattr(asr, "find_ffmpeg", lambda: None)
    segs = (SpeechSegment(start_ms=100, end_ms=600), SpeechSegment(start_ms=900, end_ms=1700))
    prepared = asr._cut_speech_regions(wav_path, segs, tmp_path / "asr_segs", ffmpeg=None)
    assert len(prepared) == 2
    assert prepared[0].duration_s == pytest.approx(0.5)
    assert prepared[1].duration_s == pytest.approx(0.8)
    _, s0 = _read_wav_samples(prepared[0].path)
    _, s1 = _read_wav_samples(prepared[1].path)
    assert s0 == src_samples[1_600:9_600]
    assert s1 == src_samples[14_400:27_200]

    # 3. #14: captions font cmap & family-name caches hit on repeated checks.
    font_path = ROOT / "assets" / "fonts" / "NotoNaskhArabic-Regular.ttf"
    captions._cached_font_cmap.cache_clear()
    captions._cached_font_family_names.cache_clear()
    captions.assert_font_covers_kurdish(font_path)
    captions.assert_font_covers_kurdish(font_path)
    names_1 = captions._font_family_names(font_path)
    names_2 = captions._font_family_names(font_path)
    assert names_1 == names_2 and "Noto Naskh Arabic" in names_1
    assert captions._cached_font_cmap.cache_info().hits >= 1
    assert captions._cached_font_family_names.cache_info().hits >= 1

    # 4. #14: _measure_word_boxes numpy pixel scan matches pure-Python fallback identically.
    w_px, h_px = 120, 80
    frame = bytearray(w_px * h_px * 3)
    pal0 = captions._WORD_BOX_PALETTE[0]
    pal1 = captions._WORD_BOX_PALETTE[1]
    for y in range(20, 35):
        for x in range(10, 40):
            off = (y * w_px + x) * 3
            frame[off : off + 3] = bytes(pal0)
    for y in range(22, 34):
        for x in range(60, 95):
            off = (y * w_px + x) * 3
            frame[off : off + 3] = bytes(pal1)

    fake_ffmpeg = tmp_path / "fake_ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"stub")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: subprocess.CompletedProcess(args=[], returncode=0, stdout=bytes(frame)),
    )
    words_line = [[Word("سڵاو", 0, 400, 0.99), Word("کوردستان", 420, 900, 0.99)]]
    theme = captions.CaptionTheme()

    with captions._WIDTH_LOCK:
        captions._WORD_BOX_CACHE.clear()
    boxes_np = captions._measure_word_boxes(
        words_line,
        theme=theme,
        font_name=captions.DEFAULT_CAPTION_FONT,
        font_size=48,
        is_top=False,
        play_res_x=w_px,
        play_res_y=h_px,
        fonts_dir=ROOT / "assets" / "fonts",
        ffmpeg=fake_ffmpeg,
    )
    assert len(boxes_np) == 2
    assert boxes_np[0][0] == 8 and boxes_np[0][2] == 42
    assert boxes_np[1][0] == 58 and boxes_np[1][2] == 97
    assert boxes_np[0][1] < 20 and boxes_np[0][3] > 35

    # Compare against pure-Python fallback path with numpy import blocked.
    with captions._WIDTH_LOCK:
        captions._WORD_BOX_CACHE.clear()
    monkeypatch.setitem(sys.modules, "numpy", None)
    boxes_py = captions._measure_word_boxes(
        words_line,
        theme=theme,
        font_name=captions.DEFAULT_CAPTION_FONT,
        font_size=48,
        is_top=False,
        play_res_x=w_px,
        play_res_y=h_px,
        fonts_dir=ROOT / "assets" / "fonts",
        ffmpeg=fake_ffmpeg,
    )
    assert boxes_np == boxes_py


# --- #17: atomic_fs.py write_bytes_atomic & exclusive_file_lock ----------------------------


def test_atomic_fs_write_bytes_and_exclusive_file_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "nested" / "payload.bin"
    atomic_fs.write_bytes_atomic(target, b"initial-bytes")
    assert target.read_bytes() == b"initial-bytes"

    def _fail_replace(_src: Path | str, _dst: Path | str) -> None:
        raise OSError("simulated replace failure")

    monkeypatch.setattr("hawedit.atomic_fs.os.replace", _fail_replace)
    with pytest.raises(OSError, match="simulated replace failure"):
        atomic_fs.write_bytes_atomic(target, b"replacement-bytes")
    assert target.read_bytes() == b"initial-bytes"
    assert not list(target.parent.glob("*.tmp"))

    class _LockError(RuntimeError):
        pass

    lock_path = tmp_path / "locks" / "state.lock"
    with atomic_fs.exclusive_file_lock(
        lock_path, label="test lock", error_cls=_LockError, create_parent=True
    ):
        assert lock_path.is_file()
    # Cleanly re-acquirable after release.
    with atomic_fs.exclusive_file_lock(lock_path, label="test lock", error_cls=_LockError):
        pass

    # Directory at lock path is refused.
    dir_lock = tmp_path / "dir_as_lock"
    dir_lock.mkdir()
    with (
        pytest.raises(_LockError, match="regular"),
        atomic_fs.exclusive_file_lock(dir_lock, label="dir lock", error_cls=_LockError),
    ):
        pass

    # Simulated contention timeout raises custom error cleanly on all platforms.
    fake_msvcrt = types.SimpleNamespace(
        LK_NBLCK=2,
        LK_UNLCK=0,
        locking=lambda *_a: (_ for _ in ()).throw(OSError(errno.EACCES, "busy")),
    )
    with (
        pytest.raises(_LockError, match="timed out"),
        atomic_fs.exclusive_file_lock(
            lock_path,
            label="busy lock",
            error_cls=_LockError,
            timeout_s=0.0,
            retry_s=0.0,
            windows_host=True,
            import_module=lambda _name: fake_msvcrt,
            sleep=lambda _s: None,
        ),
    ):
        pass


# --- #19: credentials.py validation & symlink refusal before read --------------------------


@pytest.mark.parametrize("bad_name", ["bad-key", "1ABC", "", "lower_case", "KEY=VAL"])
def test_write_credential_rejects_invalid_key_names(tmp_path: Path, bad_name: str) -> None:
    env_file = tmp_path / "credentials.env"
    with pytest.raises(credentials.CredentialError, match="invalid credential name"):
        credentials.write_credential(
            bad_name, "secret-value", env_file=env_file, check_ignored=False
        )
    assert not env_file.exists()


@pytest.mark.parametrize("bad_value", ["abc\ndef", "abc\rdef", "abc\x00def"])
def test_write_credential_rejects_control_chars_in_value(tmp_path: Path, bad_value: str) -> None:
    env_file = tmp_path / "credentials.env"
    with pytest.raises(credentials.CredentialError, match="control characters"):
        credentials.write_credential(
            "GEMINI_API_KEY", bad_value, env_file=env_file, check_ignored=False
        )
    assert not env_file.exists()


def test_write_credential_refuses_symlink_before_reading_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / "credentials.env"
    env_file.write_text("EXISTING_KEY=should-never-be-read-via-read_text\n", encoding="utf-8")

    # Prove write_credential never calls Path.read_text() before the symlink/O_NOFOLLOW check.
    def _forbid_read_text(self: Path, *_a: object, **_kw: object) -> str:
        raise AssertionError(f"write_credential must not call read_text on {self}")

    monkeypatch.setattr(Path, "read_text", _forbid_read_text)

    # Branch A: Windows / no-O_NOFOLLOW path (is_symlink check fires before open or read).
    monkeypatch.setattr(credentials, "_O_NOFOLLOW", 0)
    real_is_symlink = Path.is_symlink
    monkeypatch.setattr(
        Path, "is_symlink", lambda self: True if self == env_file else real_is_symlink(self)
    )
    with pytest.raises(credentials.CredentialError, match="symbolic link"):
        credentials.write_credential(
            "GEMINI_API_KEY", "AIzaSyValidValue", env_file=env_file, check_ignored=False
        )

    # Branch B: POSIX O_NOFOLLOW path (kernel ELOOP refuses before reading descriptor).
    monkeypatch.setattr(Path, "is_symlink", real_is_symlink)
    monkeypatch.setattr(credentials, "_O_NOFOLLOW", 0x20000)
    real_open = os.open

    def _eloop_open(path: object, flags: int, mode: int = 0o777) -> int:
        if str(path) == str(env_file):
            raise OSError(errno.ELOOP, "Too many levels of symbolic links")
        return real_open(path, flags, mode)  # type: ignore[arg-type]

    monkeypatch.setattr("hawedit.credentials.os.open", _eloop_open)
    with pytest.raises(credentials.CredentialError, match="symbolic link"):
        credentials.write_credential(
            "GEMINI_API_KEY", "AIzaSyValidValue", env_file=env_file, check_ignored=False
        )


# --- Round-2 adversarial review regressions (#133/#136/#137) -------------------------------


def test_instagram_lease_fencing_concurrent_deletion_and_transactional_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_connect = sqlite3.connect

    # 1. Legacy 5-column DB executes ALTER TABLE strictly inside BEGIN IMMEDIATE.
    store_mig = ReviewStore(tmp_path / "mig")
    pkg_mig = tmp_path / "mig.zip"
    _make_approved_package(store_mig, pkg_mig, "Legacy tx migration")
    with real_connect(store_mig.db) as db:
        db.execute(
            "CREATE TABLE instagram("
            "bundle TEXT, account TEXT, container TEXT, phase TEXT, receipt TEXT, "
            "PRIMARY KEY(bundle, account))"
        )
        db.commit()

    alter_in_tx: list[bool] = []
    seen_sql: list[str] = []

    class _TracingConn(sqlite3.Connection):
        def execute(self, sql: str, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
            seen_sql.append(sql.strip())
            if "ALTER TABLE instagram ADD COLUMN phase_updated_at" in sql:
                alter_in_tx.append(self.in_transaction)
            return super().execute(sql, *args, **kwargs)

    class _SimpleMeta(InstagramClient):
        def __init__(self) -> None:
            super().__init__("tok")

        def graph(self, route: str, fields: dict[str, str] | None = None) -> dict[str, Any]:
            if route.endswith("/media"):
                return {"id": "777100"}
            if route.endswith("/media_publish"):
                return {"id": "999100"}
            return {"status_code": "FINISHED"}

        def upload(self, container: str, movie: IO[bytes], size: int) -> None:
            del container, size
            movie.read()

    monkeypatch.setattr(
        "hawedit.v8.instagram.sqlite3.connect",
        lambda *a, **kw: real_connect(*a, factory=_TracingConn, **kw),
    )
    assert publish_approved(store_mig, pkg_mig, "12345", _SimpleMeta()) == "999100"
    assert alter_in_tx == [True]
    begin_idx = next(i for i, s in enumerate(seen_sql) if s.startswith("BEGIN IMMEDIATE"))
    alter_idx = next(i for i, s in enumerate(seen_sql) if "ALTER TABLE instagram" in s)
    assert begin_idx < alter_idx

    # 2. Concurrent row deletion before second BEGIN IMMEDIATE raises InstagramError.
    store_del = ReviewStore(tmp_path / "del")
    pkg_del = tmp_path / "del.zip"
    bundle_del = _make_approved_package(store_del, pkg_del, "Deleted concurrently")
    with real_connect(store_del.db) as db:
        db.execute(
            "CREATE TABLE instagram("
            "bundle TEXT, account TEXT, container TEXT, phase TEXT, receipt TEXT, "
            "phase_updated_at REAL DEFAULT 0.0, PRIMARY KEY(bundle, account))"
        )
        db.execute(
            "INSERT INTO instagram VALUES(?,?,?,?,?,?)",
            (bundle_del, "12345", "777101", "new", "", time.time()),
        )
        db.commit()

    class _DeleteAfterFirstCommitConn(sqlite3.Connection):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._commits = 0

        def commit(self) -> None:
            super().commit()
            self._commits += 1
            if self._commits == 1:
                with real_connect(store_del.db) as peer:
                    peer.execute("DELETE FROM instagram WHERE bundle=?", (bundle_del,))
                    peer.commit()

    monkeypatch.setattr(
        "hawedit.v8.instagram.sqlite3.connect",
        lambda *a, **kw: real_connect(*a, factory=_DeleteAfterFirstCommitConn, **kw),
    )
    with pytest.raises(InstagramError, match="reset concurrently"):
        publish_approved(store_del, pkg_del, "12345", _SimpleMeta())
    monkeypatch.setattr("hawedit.v8.instagram.sqlite3.connect", real_connect)

    # 3. Superseded 'creating' lease: success raises InstagramError; late error preserves peer row.
    for fail_during_create in (False, True):
        store_c = ReviewStore(tmp_path / f"create_{fail_during_create}")
        pkg_c = tmp_path / f"create_{fail_during_create}.zip"
        bundle_c = _make_approved_package(store_c, pkg_c, "Superseded create")
        peer_ts = time.time() + 500.0

        class _SupersededCreateMeta(_SimpleMeta):
            def __init__(self, db_path: Path, b_hash: str, p_ts: float, should_fail: bool) -> None:
                super().__init__()
                self._db = db_path
                self._bundle = b_hash
                self._peer_ts = p_ts
                self._fail = should_fail

            def graph(self, route: str, fields: dict[str, str] | None = None) -> dict[str, Any]:
                if route.endswith("/media"):
                    with real_connect(self._db) as peer:
                        peer.execute(
                            "UPDATE instagram SET phase='creating', phase_updated_at=? "
                            "WHERE bundle=?",
                            (self._peer_ts, self._bundle),
                        )
                        peer.commit()
                    if self._fail:
                        raise RuntimeError("late worker create timeout")
                return super().graph(route, fields)

        api_c = _SupersededCreateMeta(store_c.db, bundle_c, peer_ts, fail_during_create)
        if fail_during_create:
            with pytest.raises(RuntimeError, match="late worker create timeout"):
                publish_approved(store_c, pkg_c, "12345", api_c)
        else:
            with pytest.raises(InstagramError, match="lease was superseded"):
                publish_approved(store_c, pkg_c, "12345", api_c)
        with real_connect(store_c.db) as check_db:
            row = check_db.execute(
                "SELECT phase, phase_updated_at FROM instagram WHERE bundle=?", (bundle_c,)
            ).fetchone()
            assert row is not None
            assert row[0] == "creating"
            assert float(row[1]) == pytest.approx(peer_ts)

    # 4. Superseded 'uploading' lease: success raises InstagramError; late error keeps peer row.
    for fail_during_upload in (False, True):
        store_u = ReviewStore(tmp_path / f"upload_{fail_during_upload}")
        pkg_u = tmp_path / f"upload_{fail_during_upload}.zip"
        bundle_u = _make_approved_package(store_u, pkg_u, "Superseded upload")
        with real_connect(store_u.db) as db:
            db.execute(
                "CREATE TABLE instagram("
                "bundle TEXT, account TEXT, container TEXT, phase TEXT, receipt TEXT, "
                "phase_updated_at REAL DEFAULT 0.0, PRIMARY KEY(bundle, account))"
            )
            db.execute(
                "INSERT INTO instagram VALUES(?,?,?,?,?,?)",
                (bundle_u, "12345", "777102", "new", "", time.time() - 5.0),
            )
            db.commit()
        peer_ts = time.time() + 500.0

        class _SupersededUploadMeta(_SimpleMeta):
            def __init__(self, db_path: Path, b_hash: str, p_ts: float, should_fail: bool) -> None:
                super().__init__()
                self._db = db_path
                self._bundle = b_hash
                self._peer_ts = p_ts
                self._fail = should_fail

            def upload(self, container: str, movie: IO[bytes], size: int) -> None:
                super().upload(container, movie, size)
                with real_connect(self._db) as peer:
                    peer.execute(
                        "UPDATE instagram SET phase='uploading', phase_updated_at=? WHERE bundle=?",
                        (self._peer_ts, self._bundle),
                    )
                    peer.commit()
                if self._fail:
                    raise RuntimeError("late worker upload timeout")

        api_u = _SupersededUploadMeta(store_u.db, bundle_u, peer_ts, fail_during_upload)
        if fail_during_upload:
            with pytest.raises(RuntimeError, match="late worker upload timeout"):
                publish_approved(store_u, pkg_u, "12345", api_u)
        else:
            with pytest.raises(InstagramError, match="lease was superseded"):
                publish_approved(store_u, pkg_u, "12345", api_u)
        with real_connect(store_u.db) as check_db:
            row = check_db.execute(
                "SELECT phase, phase_updated_at FROM instagram WHERE bundle=?", (bundle_u,)
            ).fetchone()
            assert row is not None
            assert row[0] == "uploading"
            assert float(row[1]) == pytest.approx(peer_ts)


def test_omni_http_asr_rejects_too_short_segment_and_keeps_tail_words_monotonic() -> None:
    # 1. Segment shorter than len(expected_tokens) ms fails-stop.
    with pytest.raises(OmniHttpAsrError, match="too short"):
        _parse_aligned_words(
            {
                "words": [
                    {"start": 0.0, "end": 0.001, "confidence": 0.9},
                    {"start": 0.001, "end": 0.002, "confidence": 0.9},
                    {"start": 0.001, "end": 0.002, "confidence": 0.9},
                ]
            },
            ["یەک", "دوو", "سێ"],
            seg_start_ms=1000,
            seg_end_ms=1002,
        )

    # 2. Five words bunched in final 20 ms stay strictly monotonic and within segment bounds.
    tokens = ["یەک", "دوو", "سێ", "چوار", "پێنج"]
    tail_words = _parse_aligned_words(
        {"words": [{"start": 1.995, "end": 2.0, "confidence": 0.9} for _ in tokens]},
        tokens,
        seg_start_ms=1000,
        seg_end_ms=3000,
    )
    assert len(tail_words) == 5
    prev_end = 1000
    for word in tail_words:
        assert word.start_ms >= prev_end
        assert word.end_ms > word.start_ms
        assert word.end_ms <= 3000
        prev_end = word.end_ms

    # 3. Exact 1 ms/token window packs cleanly without overlap.
    tight = _parse_aligned_words(
        {"words": [{"start": 0.0, "end": 0.003, "confidence": 0.95} for _ in range(3)]},
        ["ئەم", "کورتە", "ڕستەیە"],
        seg_start_ms=1000,
        seg_end_ms=1003,
    )
    assert [(w.start_ms, w.end_ms) for w in tight] == [(1000, 1001), (1001, 1002), (1002, 1003)]


def test_pipeline_delivery_cleanup_single_discard_and_delivery_caption_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = ROOT / "tests" / "fixtures" / "kurdish-speech-3cuts.mp4"
    fixture_sha = hashlib.sha256(fixture.read_bytes()).hexdigest()
    words = (
        Word(w="ڕۆژنامەوانی", start_ms=100, end_ms=800, conf=0.95),
        Word(w="کوردی.", start_ms=800, end_ms=1_700, conf=0.94),
    )
    transcript = RawTranscript(
        media_id="pipe-r2",
        text_ckb="ڕۆژنامەوانی کوردی.",
        words=words,
        asr=AsrProvenance(canonical="omniASR_LLM_7B_v2", aligner="ctc_viterbi"),
        media_sha256=fixture_sha,
    )
    verdict = JudgeVerdict(
        candidate_id="pipe-r2-0",
        hook_score=0.85,
        self_contained=True,
        payoff_at_ms=900,
        meaning_fidelity=0.92,
        misleading_edit_risk=0.04,
        cultural_landing=0.85,
        narrative_role="payoff",
        title_ckb="ڕۆژنامەوانی کوردی",
        description_ckb="وەسفی کورت",
        hashtags_ckb=("#کوردی",),
        judge=KURDISH_EDITORIAL_JUDGE,
        clip_in_ms=100,
        clip_out_ms=1_700,
    )
    qc = Qc(
        auto_pass=True,
        flags=(),
        human_reviewed=True,
        reviewed_by="Hawa",
        reviewed_at="2026-09-02T19:00:00Z",
        reviewed_sha256="a" * 64,
    )

    def _fake_render_clip(
        clip: Any,
        _source: Path,
        _ass: Path,
        _fonts: Path,
        out_mp4: Path,
        **_kw: Any,
    ) -> RenderResult:
        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        out_mp4.write_bytes(b"stub-mp4")
        return RenderResult(
            clip_id=clip.clip_id,
            path=str(out_mp4),
            width=1080,
            height=1920,
            requested_duration_ms=clip.out_ms - clip.in_ms,
            measured_duration_ms=clip.out_ms - clip.in_ms,
            reframe=Reframe.STATIC_CENTRE,
            encoder=Encoder.X264,
            captions_burned_in=True,
            ffmpeg_version="stub-ffmpeg",
        )

    monkeypatch.setattr(pipeline, "render_clip", _fake_render_clip)
    monkeypatch.setattr(pipeline, "resolve_encoder", lambda *_a, **_kw: Encoder.X264)

    # 1. _run_pipeline_impl calls bundle.discard() once and wraps DeliveryError once.
    discard_calls = 0

    def _failing_discard(self: ArtifactBundle) -> None:
        nonlocal discard_calls
        del self
        discard_calls += 1
        raise BundleError("cleanup boom")

    monkeypatch.setattr(ArtifactBundle, "discard", _failing_discard)
    monkeypatch.setattr(
        pipeline,
        "build_edl",
        lambda *_a, **_kw: (_ for _ in ()).throw(DeliveryError("edl boom")),
    )
    run_deliv = run_pipeline(
        fixture,
        tmp_path / "work_deliv",
        media_id="pipe-r2",
        transcript=transcript,
        select_sentences=(0,),
        qc=qc,
        verdict=verdict,
    )
    assert discard_calls == 1
    assert isinstance(run_deliv.delivery, StageSkipped)
    assert run_deliv.delivery.reason.count("private bundle cleanup also failed:") == 1
    assert "edl boom" in run_deliv.delivery.reason

    # 2. CaptionVerificationError during phase == "delivery" logs delivery failure, not 2x render.
    discard_calls = 0
    events: list[RunEvent] = []
    monkeypatch.setattr(ArtifactBundle, "discard", lambda _self: None)
    monkeypatch.setattr(
        pipeline,
        "build_edl",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            CaptionVerificationError("late delivery caption error")
        ),
    )
    run_cap = run_pipeline(
        fixture,
        tmp_path / "work_cap",
        media_id="pipe-r2",
        transcript=transcript,
        select_sentences=(0,),
        qc=qc,
        verdict=verdict,
        on_event=events.append,
    )
    render_done = [
        e
        for e in events
        if e.stage == "render" and e.state in (RunState.COMPLETED, RunState.SKIPPED)
    ]
    delivery_done = [
        e
        for e in events
        if e.stage == "delivery" and e.state in (RunState.COMPLETED, RunState.SKIPPED)
    ]
    assert len(render_done) == 1 and render_done[0].state is RunState.COMPLETED
    assert len(delivery_done) == 1 and delivery_done[0].state is RunState.SKIPPED
    assert "late delivery caption error" in delivery_done[0].reason
    assert isinstance(run_cap.delivery, StageSkipped)
    assert run_cap.delivery.blocked_by == ("§2 delivery set",)

    # 3. _render_episode_single_clip calls bundle.discard() once without masking primary error.
    ep_discard_calls = 0

    def _ep_failing_discard(self: ArtifactBundle) -> None:
        nonlocal ep_discard_calls
        del self
        ep_discard_calls += 1
        raise BundleError("ep cleanup boom")

    monkeypatch.setattr(ArtifactBundle, "discard", _ep_failing_discard)
    monkeypatch.setattr(
        pipeline,
        "build_edl",
        lambda *_a, **_kw: (_ for _ in ()).throw(ValueError("primary edl failure")),
    )
    sentences = segment_sentences(words)
    assert isinstance(run_deliv.ingest, IngestResult)
    normalized = NormalizedTranscript(
        media_id="pipe-r2",
        text_ckb=normalize_sorani(transcript.text_ckb),
        source_sha256=fixture_sha,
        words=words,
    )
    candidate = MergedCandidate(
        candidate_id="pipe-r2-cand0",
        media_id="pipe-r2",
        in_ms=100,
        out_ms=1_700,
        discovery_path=DiscoveryPath.VERBAL,
        sources=("v0",),
    )
    work_ep = tmp_path / "work_ep"
    work_ep.mkdir()
    with pytest.raises(ValueError, match="primary edl failure") as exc_info:
        _render_episode_single_clip(
            candidate=candidate,
            winning_run=(0,),
            verdict=verdict,
            source=fixture,
            work_dir=work_ep,
            identifier="pipe-r2",
            ingested=run_deliv.ingest,
            normalized=normalized,
            transcript=transcript,
            sentences=sentences,
            subject_tracker=None,
            speaker_tracker=None,
            temporal_grounder=None,
            first_frame_gate=False,
            min_face_share=None,
            eased_push=False,
            two_person_split="never",
            brand_kit=None,
            resolved_caption_style=CaptionStyle.BROADCAST_STUDIO,
            keyword_emphasis=False,
            silence_threshold_ms=0,
            silence_target_gap_ms=150,
            excise_fillers=False,
            filler_tokens=None,
            music_bed_path=None,
            music_ducking_volume=0.25,
            assemble=False,
            profile="default",
            is_review_render=True,
            visual_windows=(),
            ffmpeg=None,
            fps=25.0,
            config=resolve_effective_configuration(min_clip_ms=500),
            encoder=Encoder.X264,
        )
    assert type(exc_info.value) is ValueError
    assert ep_discard_calls == 1


def test_story_editor_compile_spans_with_nonzero_pcm_offset_and_polish_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. compile_story_to_assembly_spans with non-zero offset_ms (>= 2000) matches offset_ms=0.
    sr = 16_000
    total_s = 6
    samples: list[int] = []
    for i in range(sr * total_s):
        ms = (i * 1000) / sr
        active = (2250.0 <= ms <= 3750.0) or (4450.0 <= ms <= 5450.0)
        amp = 12_000.0 if active else 30.0
        samples.append(int(amp * math.sin(2.0 * math.pi * 240.0 * (i / sr))))
    wav_path = _write_16k_mono_pcm16_wav(tmp_path / "offset_story.wav", samples)

    words = (
        Word("ئەمە", 2300, 2700, 0.96),
        Word("چیرۆکی", 2720, 3200, 0.95),
        Word("گرنگە.", 3220, 3700, 0.97),
        Word("بەڵام", 4500, 4900, 0.94),
        Word("تەواوە.", 4920, 5400, 0.96),
    )
    recipe = MultiCutStoryRecipe(
        story_id="offset-parity",
        hook_title_ckb="چیرۆکی گرنگ",
        keep_spans=(WordSpan(0, 4, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        viral_score=0.92,
        rationale_ckb="test",
    )

    slice_check = _load_pcm16_mono_slice(wav_path, 2200, 5600)
    assert slice_check is not None and slice_check[2] >= 2000

    res_sliced = compile_story_to_assembly_spans(
        words,
        recipe,
        audio_wav=wav_path,
        source_duration_ms=total_s * 1000,
        auto_prune_fillers=False,
        max_internal_pause_ms=500,
    )
    full_pcm = _load_pcm16_mono(wav_path)
    assert full_pcm is not None
    monkeypatch.setattr(
        story_editor,
        "_load_pcm16_mono_slice",
        lambda _p, _s, _e: (full_pcm[0], full_pcm[1], 0),
    )
    res_full = compile_story_to_assembly_spans(
        words,
        recipe,
        audio_wav=wav_path,
        source_duration_ms=total_s * 1000,
        auto_prune_fillers=False,
        max_internal_pause_ms=500,
    )
    assert res_sliced.assembly_spans == res_full.assembly_spans
    assert res_sliced.remapped_words == res_full.remapped_words

    # 2. _safe_clip_media_id strips Unicode whitespace together with adjacent dots.
    for raw, expected in (
        (".\u00a0foo\u2009.", "foo"),
        ("foo\u00a0.", "foo"),
        (".\u2009bar\u00a0.", "bar"),
    ):
        mid = _safe_clip_media_id(raw)
        assert mid == expected
        assert validate_media_id(mid) == mid
    long_nbsp = _safe_clip_media_id(".\u00a0" + ("کوردستان_" * 14) + "\u2009.")
    assert validate_media_id(long_nbsp) == long_nbsp
    assert not long_nbsp[0].isspace() and not long_nbsp[-1].isspace()

    # 3. atomic_fs.exclusive_file_lock(..., error_cls=OSError) does not double-wrap identity errors.
    backing = tmp_path / "backing.lock"
    backing.write_bytes(b"\0")
    hardlink = tmp_path / "hardlinked.lock"
    os.link(backing, hardlink)
    with (
        pytest.raises(OSError, match="must be one regular link") as lock_exc,
        atomic_fs.exclusive_file_lock(hardlink, label="test lock", error_cls=OSError),
    ):
        pass
    assert "cannot initialize" not in str(lock_exc.value)
