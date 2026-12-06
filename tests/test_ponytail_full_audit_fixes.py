"""Focused regression suite covering all 29 Ponytail full-audit fixes (D-404)."""

from __future__ import annotations

import ctypes
import hashlib
import io
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import time
import types
import wave
import zipfile
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from urllib.request import Request

import cv2
import numpy as np
import pytest

from hawedit import (
    assembly,
    atomic_fs,
    bounded_audit_io,
    captions,
    credentials,
    durable_workflow,
    editorial_bench,
    http_transport,
    judge,
    measure,
    models,
    pipeline,
    release,
    release_approval,
    render,
    setup_panel,
    studio_artifacts,
    studio_history,
    studio_uploads,
    transcripts,
    web,
    windows_security,
    workflow_control,
)
from hawedit.assembly import (
    AssembledReel,
    AssemblySpan,
    _needs_per_span_inputs,
    _per_span_input_args,
    assembled_splice_filter,
    render_assembled_reel,
)
from hawedit.boundary import Boundary
from hawedit.brand import SpeakerBio
from hawedit.caption_layout import plan_caption_layout
from hawedit.captions import (
    CaptionsOutsideClip,
    CaptionStyle,
    CaptionVerificationError,
    build_ass,
    chunk_caption_events,
    verify_caption_geometry,
)
from hawedit.clip import (
    Clip,
    ClipTranscript,
    DiscoveryPath,
    Editorial,
    Output,
    Provenance,
    QcRecord,
)
from hawedit.condenser import (
    GeminiStoryEvaluator,
    StoryCondensationError,
    condense_multiple_arcs,
    condense_story,
)
from hawedit.corpus import Dialect
from hawedit.credentials import CredentialError
from hawedit.delivery import build_effective_source_cuts
from hawedit.diarization import Segment
from hawedit.editorial_bench import Preference
from hawedit.gemini import GeminiUnavailable, Governance
from hawedit.judge import (
    JUDGE_SHADOW,
    KURDISH_EDITORIAL_JUDGE,
    MIN_REGRESSION_ITEMS,
    JudgeVerdict,
)
from hawedit.learning import (
    DecisionOutcome,
    ReasonCode,
    read_decision_deltas,
    record_decision_delta,
)
from hawedit.measure import (
    _parse_ass_dialogue_cues_with_bands,
    detect_caption_ink_in_band,
    measure_clip,
    probe_audio_dynamics,
    probe_caption_ink,
)
from hawedit.normalize import normalize_sorani
from hawedit.proposals import (
    RevisionRejected,
    commit_boundary_revision,
    commit_caption_revision,
    propose_boundary_revision,
    propose_caption_revision,
)
from hawedit.registry import REGISTRY, Provisioning
from hawedit.release_approval import ReleaseApprovalError
from hawedit.render import Encoder
from hawedit.sentences import Sentence
from hawedit.shot_plan import ProtectedContentRegion, ProtectedRegionKind
from hawedit.silence import (
    SilencePlan,
    plan_silence_tightening,
    tighten_clip,
    tighten_sentences,
    tighten_silence,
)
from hawedit.studio_uploads import UploadStore
from hawedit.transcripts import (
    AsrProvenance,
    RawTranscript,
    RawTranscriptImmutable,
    TranscriptStore,
    Word,
    validate_media_id,
)
from hawedit.v8 import (
    blind_review,
    broll,
    compiler,
    director,
    episode,
    hyperframes_subs,
    retention_loop,
    story_editor,
    team_review,
    visual_aware,
    youtube,
)
from hawedit.v8.compiler import SubtitleArtifact, V8CompileConfig, V8CompileError
from hawedit.v8.director import (
    DirectorUnavailable,
    LocalOmniDirector,
    OfflineRestrainedDirector,
)
from hawedit.v8.retention_loop import RetentionOutcomeRecord, append_outcome_records
from hawedit.v8.schema import DirectorScript, WordRepair
from hawedit.v8.story_editor import VisualCue
from hawedit.v8.tiktok_subs import pace_viral_captions

ROOT = Path(__file__).resolve().parents[1]


def _bash() -> Path:
    candidates: list[Path] = []
    if configured := os.environ.get("HAWEDIT_BASH"):
        candidates.append(Path(configured))
    if git := shutil.which("git"):
        candidates.append(Path(git).resolve().parent.parent / "bin" / "bash.exe")
    if program_files := os.environ.get("PROGRAMFILES"):
        candidates.append(Path(program_files) / "Git" / "bin" / "bash.exe")
    if sys.platform != "win32" and (found := shutil.which("bash")):
        candidates.append(Path(found))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise AssertionError("Bash is required for script regression checks")


def _write_executable(path: Path, body: str) -> None:
    path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body, encoding="utf-8")
    path.chmod(0o755)


def _write_16k_mono_pcm16_wav(path: Path, samples: list[int]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16_000)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return path


def _make_clip(
    words: tuple[Word, ...],
    *,
    in_ms: int,
    out_ms: int,
    raw_ckb: str | None = None,
    output: Output | None = None,
) -> Clip:
    text = raw_ckb if raw_ckb is not None else " ".join(w.w for w in words)
    boundary = Boundary(
        anchor_in_ms=in_ms,
        anchor_out_ms=out_ms,
        final_in_ms=in_ms,
        final_out_ms=out_ms,
        in_extended_by="vad_onset",
        out_extended_by="tail",
        sentence_complete=True,
        confidence=None,
    )
    return Clip(
        clip_id="audit-clip-01",
        media_id="audit-media",
        media_sha256="a" * 64,
        in_ms=in_ms,
        out_ms=out_ms,
        discovery_path=DiscoveryPath.VERBAL,
        boundary=boundary,
        transcript=ClipTranscript(
            raw_ckb=text,
            norm_ckb=normalize_sorani(text),
            en_aux=None,
            words=words,
            asr=AsrProvenance(canonical="omniASR_LLM_7B_v2", aligner="ctc_viterbi"),
        ),
        output=output,
    )


class _MemSock:
    def __init__(self, req: bytes) -> None:
        self.rfile = io.BytesIO(req)
        self.wfile = io.BytesIO()

    def makefile(self, mode: str, *_a: object, **_kw: object) -> io.BytesIO:
        return self.rfile if "r" in mode else self.wfile

    def sendall(self, data: bytes) -> None:
        self.wfile.write(data)


def _http_get(path: str) -> tuple[int, dict[str, Any]]:
    raw_req = f"GET {path} HTTP/1.1\r\nHost: localhost:8080\r\n\r\n".encode("ascii")
    sock = _MemSock(raw_req)
    _ = web.HawEditWebHandler(sock, ("127.0.0.1", 8080), MagicMock())  # type: ignore[arg-type]
    raw_resp = sock.wfile.getvalue()
    head, _, body = raw_resp.partition(b"\r\n\r\n")
    status = int(head.decode("utf-8").split("\r\n")[0].split()[1])
    return status, json.loads(body.decode("utf-8"))


# --- #1: release.py _GateIdentity <-> release_approval._validate_gate 14-key round-trip ----


def test_gate_identity_to_dict_round_trips_through_release_approval_validate_gate() -> None:
    revision = "a" * 40
    identity = release._GateIdentity(
        repository="HawzhinBlanca/HawEdit",
        workflow=".github/workflows/gate.yml",
        run_id=441,
        run_attempt=1,
        event="push",
        branch="main",
        revision=revision,
        url="https://github.com/HawzhinBlanca/HawEdit/actions/runs/441",
        completed_at="2026-12-01T10:00:00Z",
        job_id=991,
        job_url="https://github.com/HawzhinBlanca/HawEdit/actions/runs/441/job/991",
    )
    payload = identity.to_dict()
    assert len(payload) == 14

    validated = release_approval._validate_gate(payload, revision)
    assert validated == payload
    assert validated["status"] == "completed"
    assert validated["conclusion"] == "success"
    assert validated["job"] == "gate"

    bad_conclusion = {**payload, "conclusion": "failure"}
    with pytest.raises(ReleaseApprovalError, match="conclusion"):
        release_approval._validate_gate(bad_conclusion, revision)

    missing_job = {k: v for k, v in payload.items() if k != "job"}
    with pytest.raises(ReleaseApprovalError, match=r"missing=\['job'\]"):
        release_approval._validate_gate(missing_job, revision)


# --- #2: fetch-ffmpeg.sh custom HAWEDIT_FFMPEG_DIR & inline SHA-256 fallback ---------------


def test_fetch_ffmpeg_accepts_explicit_dir_and_inline_sha256_pass_and_refusal(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    scripts_dir = project / "scripts"
    scripts_dir.mkdir(parents=True)
    # Deliberately omit verify-sha256.sh to exercise the wheel-installed inline SHA-256 fallback.
    shutil.copy2(ROOT / "scripts" / "fetch-ffmpeg.sh", scripts_dir / "fetch-ffmpeg.sh")

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    _write_executable(fake_bin / "uname", 'printf "%s\\n" Linux\n')
    _write_executable(fake_bin / "flock", "exit 0\n")
    _write_executable(
        fake_bin / "ffmpeg",
        'printf "%s\\n" "configuration: no RTL libraries"\nexit 1\n',
    )
    _write_executable(
        fake_bin / "curl",
        """
output=
while (($#)); do
  if [[ "$1" == "-o" ]]; then output="$2"; shift 2; else shift; fi
done
printf 'fixture-archive-bytes' >"$output"
""",
    )
    _write_executable(
        fake_bin / "sha256sum",
        """
printf '%s  %s\\n' "${FAKE_ARCHIVE_SHA}" "$1"
""",
    )
    _write_executable(
        fake_bin / "unzip",
        """
dest=
while (($#)); do
  if [[ "$1" == "-d" ]]; then dest="$2"; shift 2; else shift; fi
done
mkdir -p "$dest/bin"
cat >"$dest/bin/ffmpeg" <<'EOF'
#!/usr/bin/env bash
if [[ "$*" == *-buildconf* ]]; then
  printf '%s\\n' 'configuration: --enable-libass --enable-libharfbuzz --enable-libfribidi'
else
  printf '%s\\n' 'ffmpeg fixture'
fi
EOF
cat >"$dest/bin/ffprobe" <<'EOF'
#!/usr/bin/env bash
printf '%s\\n' 'ffprobe fixture'
EOF
chmod 700 "$dest/bin/ffmpeg" "$dest/bin/ffprobe"
""",
    )

    bash_exe = _bash()
    fetch_text = (ROOT / "scripts" / "fetch-ffmpeg.sh").read_text(encoding="utf-8")
    digest_line = next(
        line.strip() for line in fetch_text.splitlines() if line.startswith("linux_zip_sha256=")
    )
    expected_sha = digest_line.split("=", 1)[1].strip().strip('"')

    custom_dir = tmp_path / "custom-ffmpeg-root"
    base_env = {
        **os.environ,
        "HAWEDIT_FFMPEG": "",
        "HAWEDIT_FFMPEG_DIR": f"{custom_dir.as_posix()}/",
    }
    fetch_cmd = [
        str(bash_exe),
        "--noprofile",
        "--norc",
        "-c",
        'fake_bin="$(cd "$1" && pwd -P)"; export PATH="$fake_bin:$PATH"; exec "$2"',
        "hawedit-ffmpeg-test",
        str(fake_bin),
        (scripts_dir / "fetch-ffmpeg.sh").as_posix(),
    ]

    # 1. Inline SHA-256 mismatch refuses without unpacking or publishing binaries.
    bad_res = subprocess.run(
        fetch_cmd,
        cwd=project,
        env={**base_env, "FAKE_ARCHIVE_SHA": "0" * 64},
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    assert bad_res.returncode != 0
    assert "does not match" in bad_res.stderr or "SHA-256 did not match" in bad_res.stderr
    assert not (custom_dir / "ffmpeg").exists()

    # 2. Inline SHA-256 match succeeds into explicit HAWEDIT_FFMPEG_DIR with trailing slash.
    ok_res = subprocess.run(
        fetch_cmd,
        cwd=project,
        env={**base_env, "FAKE_ARCHIVE_SHA": expected_sha},
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    assert ok_res.returncode == 0, ok_res.stderr
    assert (custom_dir / "ffmpeg").is_file()
    assert (custom_dir / "ffprobe").is_file()


# --- #3: OfflineRestrainedDirector(emit_cuts=False) ----------------------------------------


def test_offline_restrained_director_suppresses_cuts_but_keeps_derived_jump_cuts(
    tmp_path: Path,
) -> None:
    dummy_mp4 = tmp_path / "src.mp4"
    dummy_mp4.write_bytes(b"mp4")
    words = (
        Word("ئەمڕۆ", 0, 500, 0.99),
        Word("چیرۆکێکی", 550, 1200, 0.99),
        Word("گرنگ", 1250, 1800, 0.99),
        Word("یانی", 2000, 2300, 0.99),  # isolated filler
        Word("باسدەکەین", 2500, 3200, 0.99),
        # 1200 ms pause (>= 600 ms) between index 4 and 5 -> derived jump cut at 3275 ms
        Word("دەرەنجام", 4400, 5200, 0.99),
        Word("سەرکەوتنی", 5250, 6000, 0.99),
        Word("گەورە", 6050, 6800, 0.99),
        Word("بوو", 6850, 7400, 0.99),
        Word("بۆ", 7450, 7900, 0.99),
        Word("هەموومان.", 7950, 8800, 0.99),
    )
    dir_no_cuts = OfflineRestrainedDirector(emit_cuts=False)
    captured_jumps: list[Any] = []
    orig_plan = OfflineRestrainedDirector._plan_restrained_camera_moves

    def _spy_plan(**kwargs: Any) -> Any:
        captured_jumps.append(list(kwargs["jump_cuts_ms"]))
        return orig_plan(**kwargs)

    dir_no_cuts._plan_restrained_camera_moves = _spy_plan  # type: ignore[method-assign]
    script_no_cuts = dir_no_cuts.direct_clip(
        source_mp4=dummy_mp4,
        clip_in_ms=0,
        clip_out_ms=9000,
        clip_id="no-cuts-r01",
        words=words,
    )
    assert script_no_cuts.cuts == ()
    assert captured_jumps == [[(3275, 1200)]]

    # Control: default emit_cuts=True still emits cuts on the same words.
    script_with_cuts = OfflineRestrainedDirector(emit_cuts=True).direct_clip(
        source_mp4=dummy_mp4,
        clip_in_ms=0,
        clip_out_ms=9000,
        clip_id="with-cuts-r01",
        words=words,
    )
    assert len(script_with_cuts.cuts) >= 1


# --- #4: durable_workflow JSON serializer + workflow_control read-only SQLite --------------


def test_durable_workflow_uses_portable_json_and_workflow_control_reads_sqlite_readonly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dbos import DBOSPortableJSONSerializer

    captured_configs: list[dict[str, Any]] = []
    launch_calls = 0

    class _FakeDBOS:
        def __init__(self, *, config: dict[str, Any]) -> None:
            captured_configs.append(config)

        @staticmethod
        def launch() -> None:
            nonlocal launch_calls
            launch_calls += 1

    monkeypatch.setattr(durable_workflow, "DBOS", _FakeDBOS)
    db_file = tmp_path / "dbos_private" / "hawedit.sqlite"
    durable_workflow.configure_dbos(f"sqlite:///{db_file.as_posix()}")
    assert launch_calls == 1
    assert len(captured_configs) == 1
    assert isinstance(captured_configs[0]["serializer"], DBOSPortableJSONSerializer)
    assert db_file.parent.is_dir()

    # Read-only proposal inspection without calling configure_dbos() / DBOS.launch().
    ro_db = tmp_path / "ro_db" / "hawedit.sqlite"
    ro_db.parent.mkdir(parents=True)
    pending_dir = tmp_path / "run_pending"
    cancelled_dir = tmp_path / "run_cancelled"
    pending_dir.mkdir()
    cancelled_dir.mkdir()
    pending_id = workflow_control.dbos_run_id_for(pending_dir)
    cancelled_id = workflow_control.dbos_run_id_for(cancelled_dir)

    with sqlite3.connect(ro_db) as conn:
        conn.execute("CREATE TABLE workflow_status(workflow_uuid TEXT PRIMARY KEY, status TEXT)")
        conn.execute("INSERT INTO workflow_status VALUES(?, ?)", (pending_id, "PENDING"))
        conn.execute("INSERT INTO workflow_status VALUES(?, ?)", (cancelled_id, "CANCELLED"))
        conn.commit()

    monkeypatch.setattr(durable_workflow, "_DEFAULT_SYSTEM_DB", ro_db)
    monkeypatch.setattr(
        durable_workflow,
        "configure_dbos",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not call configure_dbos")),
    )
    if "dbos._dbos" in sys.modules:
        monkeypatch.setattr(sys.modules["dbos._dbos"], "_dbos_global_instance", None)

    cancel_prop = workflow_control.propose_cancel_run(pending_dir)
    assert cancel_prop.valid is True
    assert cancel_prop.current_status == "PENDING"

    resume_prop = workflow_control.propose_resume_run(cancelled_dir)
    assert resume_prop.valid is True
    assert resume_prop.current_status == "CANCELLED"

    # Missing DB must never be created by read-only proposals.
    missing_db = tmp_path / "never_created" / "hawedit.sqlite"
    monkeypatch.setattr(durable_workflow, "_DEFAULT_SYSTEM_DB", missing_db)
    assert workflow_control.propose_cancel_run(pending_dir).valid is False
    assert workflow_control.propose_resume_run(cancelled_dir).valid is False
    assert not missing_db.exists()


# --- #5: guard-pretooluse.sh backslash normalization & coverage.floor ----------------------


@pytest.mark.parametrize(
    "raw_path",
    [
        r"scripts\verify.sh",
        r".gate\last-test-run.xml",
        "scripts/coverage.floor",
        r"scripts\coverage.floor",
    ],
)
def test_guard_pretooluse_blocks_windows_backslashes_and_coverage_floor(raw_path: str) -> None:
    assert not (ROOT / ".codystem-allow-self-edit").exists()
    payload = json.dumps({"tool_name": "Edit", "tool_input": {"file_path": raw_path}})
    res = subprocess.run(
        [str(_bash()), str(ROOT / "scripts" / "guard-pretooluse.sh")],
        cwd=ROOT,
        input=payload,
        capture_output=True,
        text=True,
        timeout=20.0,
        check=False,
    )
    assert res.returncode == 2, f"expected block (exit 2) for {raw_path!r}, got {res.returncode}"
    assert "BLOCKED:" in res.stderr


# --- #6: http_transport scheme check + team_review stream-bounded zip read -----------------


@pytest.mark.parametrize(
    "bad_url", ["file:///etc/passwd", "ftp://example.com/a", "data:text/plain,x"]
)
def test_http_transport_rejects_non_http_schemes(bad_url: str) -> None:
    with pytest.raises(ValueError, match="Unsupported URL scheme"):
        http_transport.open_without_redirects(Request(bad_url), timeout=1.0)


def test_team_review_read_bounded_zip_member_refuses_decompressed_zip_bomb(tmp_path: Path) -> None:
    zpath = tmp_path / "bomb.zip"
    payload = b"A" * 1024
    with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("post.txt", payload)

    with zipfile.ZipFile(zpath, "r") as zf:
        with pytest.raises(ValueError, match="exceeds size limit"):
            team_review._read_bounded_zip_member(zf, "post.txt", max_bytes=128)
        assert team_review._read_bounded_zip_member(zf, "post.txt", max_bytes=2048) == payload

    # Spoofed header file_size below limit: stream read must stop at max_bytes + 1 and refuse.
    read_sizes: list[int] = []

    class _TrackedStream:
        def __init__(self, data: bytes) -> None:
            self._buf = io.BytesIO(data)

        def __enter__(self) -> _TrackedStream:
            return self

        def __exit__(self, *_a: object) -> None:
            self._buf.close()

        def read(self, size: int = -1) -> bytes:
            read_sizes.append(size)
            return self._buf.read(size)

    class _SpoofedZip:
        def getinfo(self, name: str) -> Any:
            return types.SimpleNamespace(filename=name, file_size=16)

        def open(self, _info: Any, _mode: str = "r") -> _TrackedStream:
            return _TrackedStream(b"B" * 10_000)

    with pytest.raises(ValueError, match="exceeds size limit"):
        team_review._read_bounded_zip_member(_SpoofedZip(), "post.txt", max_bytes=128)  # type: ignore[arg-type]
    assert read_sizes == [129]


# --- #7: pipeline avoidance double-subtraction + silence tighten_clip & protected fillers --


def test_resolve_caption_avoidance_intervals_no_double_subtraction_with_silence_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # clip.in_ms (50_000) > clip duration (10_000): double subtraction would clamp to 0.
    words = (
        Word("ئەمە", 50_200, 50_800, 0.99),
        Word("تاقیکردنەوەیە.", 55_000, 56_000, 0.99),
    )
    clip = _make_clip(words, in_ms=50_000, out_ms=60_000)
    plan = SilencePlan(
        clip_in_ms=50_000,
        clip_out_ms=60_000,
        retained_intervals_ms=((0, 2_000), (4_000, 10_000)),
        removed_intervals_ms=((2_000, 4_000),),
        total_removed_ms=2_000,
        threshold_ms=600,
        target_gap_ms=200,
    )
    sent = Sentence(words=words, complete=True)
    region = ProtectedContentRegion(
        region_id="face-1",
        kind=ProtectedRegionKind.SPEAKER_FACE,
        box=(0.2, 0.2, 0.6, 0.7),
        start_ms=55_000,
        end_ms=58_000,
    )
    captured_protected: list[tuple[ProtectedContentRegion, ...]] = []

    monkeypatch.setattr(pipeline, "detect_protected_visual_regions", lambda *_a, **_kw: (region,))
    orig_layout = plan_caption_layout

    def _spy_layout(w: Any, prot: Any, **kw: Any) -> Any:
        captured_protected.append(tuple(prot))
        return orig_layout(w, prot, **kw)

    monkeypatch.setattr(pipeline, "plan_caption_layout", _spy_layout)
    pipeline._resolve_caption_avoidance_intervals(
        tmp_path / "dummy.mp4",
        clip,
        (sent,),
        silence_plan=plan,
        source_dimensions=(1920, 1080),
        focus_points=(),
        per_shot_boxes=(),
        face_center_y=None,
        face_height=None,
        max_words_per_event=None,
        ffmpeg=None,
    )
    assert len(captured_protected) == 1
    remapped = captured_protected[0][0]
    # 55_000 -> clip-rel 5_000 minus 2_000 removed = 3_000 -> + clip.in_ms 50_000 = 53_000.
    assert remapped.start_ms == 53_000
    assert remapped.end_ms == 56_000


def test_tighten_clip_normalizes_sorani_and_preserves_output_fields() -> None:
    words = (
        Word("ئه‌مه‌", 0, 500, 0.99),  # ه + ZWNJ -> ئەمە
        Word("كوردي", 2000, 2600, 0.99),  # Arabic Kaf/Yeh -> کوردی, with 1500 ms pause
    )
    orig_output = Output(
        title_ckb="سەردێڕ",
        description_ckb="وەسف",
        crop_target="9:16",
        caption_style="popup",
        durations=(30,),
        hashtags_ckb=("#کوردی",),
        loudness={"integrated_lufs": -14.0, "true_peak_db": -1.0},
        title_variants_ckb=("سەردێڕ ١", "سەردێڕ ٢"),
        cover_frame_ms=420,
        silence_removed_ms=100,
    )
    clip = _make_clip(words, in_ms=0, out_ms=2600, raw_ckb="ئه‌مه‌ كوردي", output=orig_output)

    updated, removed_ms = tighten_clip(clip, threshold_ms=600, target_gap_ms=200)
    assert removed_ms > 0
    assert updated.transcript.raw_ckb == "ئه‌مه‌ كوردي"
    assert updated.transcript.norm_ckb == normalize_sorani("ئه‌مه‌ كوردي")
    assert updated.transcript.norm_ckb == "ئەمە کوردی"
    assert updated.output is not None
    assert updated.output.loudness == {"integrated_lufs": -14.0, "true_peak_db": -1.0}
    assert updated.output.title_variants_ckb == ("سەردێڕ ١", "سەردێڕ ٢")
    assert updated.output.cover_frame_ms == 420
    assert updated.output.silence_removed_ms > 100


def test_tighten_silence_keeps_protected_fillers_intact() -> None:
    words = (
        Word("ئەمە", 0, 400, 0.99),
        Word("یانی", 500, 800, 0.99),  # filler token protected by interval
        Word("چیرۆکە", 900, 1400, 0.99),
        Word("تەواو.", 2600, 3100, 0.99),  # 1200 ms unprotected pause
    )
    protected = ((400, 900),)

    # 1. Protected filler with no other removable gap: total_removed_ms == 0, all words kept.
    plan0 = plan_silence_tightening(
        words[:3],
        clip_in_ms=0,
        clip_out_ms=1400,
        filler_tokens={"یانی"},
        protected_intervals=protected,
    )
    assert plan0.total_removed_ms == 0
    assert plan0.excised_word_count == 0
    kept0, removed0 = tighten_silence(
        words[:3], filler_tokens={"یانی"}, protected_intervals=protected
    )
    assert removed0 == 0
    assert [w.w for w in kept0] == ["ئەمە", "یانی", "چیرۆکە"]

    # 2. Protected filler alongside an unprotected pause: pause tightened, protected filler kept.
    kept1, removed1 = tighten_silence(
        words,
        threshold_ms=600,
        target_gap_ms=200,
        filler_tokens={"یانی"},
        protected_intervals=protected,
    )
    assert removed1 > 0
    assert [w.w for w in kept1] == ["ئەمە", "یانی", "چیرۆکە", "تەواو."]

    sent = Sentence(words=words, complete=True)
    s_kept, s_removed = tighten_sentences(
        (sent,),
        threshold_ms=600,
        target_gap_ms=200,
        filler_tokens={"یانی"},
        protected_intervals=protected,
    )
    assert s_removed == removed1
    assert [w.w for w in s_kept[0].words] == ["ئەمە", "یانی", "چیرۆکە", "تەواو."]


# --- #8: verify_caption_geometry MarginV/EndCard + speaker turn clip-scoping ---------------


def test_verify_caption_geometry_uses_parts7_margin_v_and_accepts_endcard() -> None:
    header = (
        "[Script Info]\nPlayResX: 1080\nPlayResY: 1920\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Kurdish,Noto Naskh Arabic,64,&H00FFFFFF,&H0000FFFF,&H00000000,&H80000000,"
        "0,0,0,0,100,100,0,0,1,3,0,2,40,40,180,1\n"
        "Style: EndCard,Noto Naskh Arabic,72,&H00FFFFFF,&H0000FFFF,&H00000000,&H80000000,"
        "1,0,0,0,100,100,0,0,1,3,0,5,40,40,0,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    # MarginV (parts[7]) = 10 -> unsafe (< 40), Effect (parts[8]) = ""
    unsafe_ass = header + "Dialogue: 0,0:00:00.00,0:00:01.00,Kurdish,,0,0,10,,سڵاو\n"
    with pytest.raises(CaptionVerificationError, match="vertical margin 10"):
        verify_caption_geometry(unsafe_ass)

    # MarginV (parts[7]) = 180 (safe), Effect (parts[8]) = "5", plus EndCard (an5, MarginV=0).
    safe_ass = (
        header
        + "Dialogue: 0,0:00:00.00,0:00:01.00,Kurdish,,0,0,180,5,سڵاو\n"
        + "Dialogue: 0,0:00:01.00,0:00:02.00,EndCard,,0,0,0,,فۆڵۆمان بکەن\n"
    )
    verify_caption_geometry(safe_ass)


def test_build_ass_and_clip_speaker_turns_filter_out_of_clip_turns() -> None:
    words = (Word("سڵاو", 10_200, 10_900, 0.99), Word("کوردستان.", 11_000, 12_000, 0.99))
    sent = Sentence(words=words, complete=True)
    speaker_meta = {
        "SPEAKER_BEFORE": SpeakerBio("پێشوو", "میوان"),
        "SPEAKER_IN": SpeakerBio("ناوەڕاست", "پێشکەشکار"),
        "SPEAKER_AFTER": SpeakerBio("داهاتوو", "شارەزا"),
    }
    turns = [
        (0, 9_500, "SPEAKER_BEFORE"),
        (10_500, 11_500, "SPEAKER_IN"),
        (16_000, 20_000, "SPEAKER_AFTER"),
    ]
    ass_text = build_ass(
        (sent,),
        clip_in_ms=10_000,
        clip_duration_ms=5_000,
        speaker_turns=turns,
        speaker_metadata=speaker_meta,
    )
    assert "ناوەڕاست" in ass_text
    assert "پێشوو" not in ass_text
    assert "داهاتوو" not in ass_text

    # _clip_speaker_turns with silence_plan and with assembly_spans
    diar = (
        Segment(0, 9_000, "SPEAKER_BEFORE"),
        Segment(9_500, 14_000, "SPEAKER_IN"),
        Segment(16_000, 20_000, "SPEAKER_AFTER"),
    )
    plan = SilencePlan(
        clip_in_ms=10_000,
        clip_out_ms=15_000,
        retained_intervals_ms=((0, 1_000), (2_000, 5_000)),
        removed_intervals_ms=((1_000, 2_000),),
        total_removed_ms=1_000,
        threshold_ms=600,
        target_gap_ms=200,
    )
    scoped = pipeline._clip_speaker_turns(
        diar,
        clip_in_ms=10_000,
        clip_out_ms=15_000,
        ass_clip_in_ms=10_000,
        silence_plan=plan,
    )
    assert scoped == [(10_000, 13_000, "SPEAKER_IN")]

    s_asm_a = Sentence((Word("ئەمە.", 10_000, 12_000, 0.99),), True)
    s_asm_b = Sentence((Word("دوا.", 17_000, 19_000, 0.99),), True)
    spans = (
        AssemblySpan(0, 10_000, 12_000, 2_000, (s_asm_a,), "body"),
        AssemblySpan(1, 17_000, 19_000, 2_000, (s_asm_b,), "body"),
    )
    scoped_asm = pipeline._clip_speaker_turns(
        diar,
        clip_in_ms=10_000,
        clip_out_ms=19_000,
        ass_clip_in_ms=0,
        assembly_spans=spans,
    )
    assert scoped_asm == [(0, 2_000, "SPEAKER_IN"), (2_000, 4_000, "SPEAKER_AFTER")]


# --- #9: studio_history newest-first truncation + web live job merge -----------------------


def _write_studio_job_dir(jobs_root: Path, job_id: str, created_at: float) -> None:
    jdir = jobs_root / job_id
    jdir.mkdir(parents=True, exist_ok=True)
    doc = web.JobInfo(
        job_id,
        f"{job_id}.mp4",
        "completed",
        "render",
        6,
        100,
        created_at,
        created_at,
        "done",
    ).to_dict()
    (jdir / "job.json").write_text(json.dumps(doc), encoding="utf-8")


def test_read_history_newest_first_truncation_and_web_merges_live_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs_root = tmp_path / "jobs"
    for ts, jid in (
        (1000.0, "job-1000-a"),
        (2000.0, "job-2000-b"),
        (3000.0, "job-3000-c"),
        (4000.0, "job-4000-d"),
    ):
        _write_studio_job_dir(jobs_root, jid, ts)

    hist = studio_history.read_history(jobs_root, max_entries=2)
    assert hist["available"] is True
    assert hist["truncated"] is True
    assert [row["job_id"] for row in hist["jobs"]] == ["job-4000-d", "job-3000-c"]

    # When disk history is truncated, /api/jobs and /api/history still merge in-memory live jobs.
    mgr = web.JobManager(jobs_dir=jobs_root, create_dir=True)
    live_job = web.JobInfo(
        "job-5000-live",
        "live.mp4",
        "running",
        "asr",
        2,
        40,
        5000.0,
        5000.0,
        "running",
    )
    with mgr._lock:
        mgr._jobs[live_job.job_id] = live_job
        mgr._live_jobs[live_job.job_id] = None

    monkeypatch.setattr(web, "JOB_MANAGER", mgr)
    monkeypatch.setattr(
        web,
        "read_history",
        lambda _root, **_kw: {
            "available": True,
            "truncated": True,
            "jobs": [
                {
                    "job_id": "job-4000-d",
                    "status": "completed",
                    "created_at": 4000.0,
                    "historical": True,
                }
            ],
            "diagnostics": [],
        },
    )

    st_jobs, jobs_body = _http_get("/api/jobs")
    assert st_jobs == 409
    assert jobs_body["truncated"] is True
    assert [j["job_id"] for j in jobs_body["jobs"]] == ["job-5000-live", "job-4000-d"]

    st_hist, hist_body = _http_get("/api/history")
    assert st_hist == 200
    assert hist_body["truncated"] is True
    assert [j["job_id"] for j in hist_body["jobs"]] == ["job-5000-live", "job-4000-d"]


# --- #10: remux_v8_clip_subtitles fail-stop on corrupt existing social.zip -----------------


def test_remux_v8_clip_subtitles_fails_stop_on_corrupt_social_zip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clip_id = "badzip-r01"
    mp4 = tmp_path / f"{clip_id}.v8.mp4"
    clean = tmp_path / f"{clip_id}.v8.clean.mp4"
    social = tmp_path / f"{clip_id}.v8.social.zip"
    words_json = tmp_path / f"{clip_id}.words.json"
    script_json = tmp_path / f"{clip_id}.director.json"

    mp4.write_bytes(b"ORIGINAL_LIVE_MP4")
    clean.write_bytes(b"CLEAN_BASE")
    social.write_bytes(b"CORRUPT_NOT_A_ZIP_ARCHIVE")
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
            ov.write_bytes(b"ov")
            ass = out_dir / f"{script.clip_id}.v8.ass"
            ass.write_bytes(b"ass")
            return SubtitleArtifact(engine=engine, ass_path=ass, overlay_path=ov, chunk_count=1)

    monkeypatch.setattr(
        compiler,
        "composite_subtitle_overlay_onto_clean_base",
        lambda _c, _ov, out_mp4, **_kw: (out_mp4.write_bytes(b"STAGED_MP4"), out_mp4)[1],
    )
    monkeypatch.setattr(
        "hawedit.v8.delivery_pack.extract_v8_cover_png",
        lambda _mp4, dst, **_kw: (dst.write_bytes(b"\x89PNG\r\n\x1a\nCOVER"), dst)[1],
    )

    with pytest.raises(V8CompileError, match="social handoff zip"):
        compiler.remux_v8_clip_subtitles(
            mp4,
            [WordRepair(0, "مانگە", "مانگ", "fix")],
            enable_grill=False,
            subtitle_renderer=_FakeSub(),
        )
    assert social.read_bytes() == b"CORRUPT_NOT_A_ZIP_ARCHIVE"
    assert mp4.read_bytes() == b"ORIGINAL_LIVE_MP4"


# --- #11: credentials atomic temp + Windows post-open check + setup_panel git refusal ------


def test_credentials_atomic_temp_post_open_identity_and_setup_panel_refuses_tracked_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("GEMINI_API_KEY=old-secret\n", encoding="utf-8")

    # 1. Staging permission failure preserves original .env (never ftruncate(0)) & cleans temp.
    monkeypatch.setattr(
        credentials,
        "restrict_to_owner",
        lambda _p: (_ for _ in ()).throw(CredentialError("acl boom")),
    )
    with pytest.raises(CredentialError, match="acl boom"):
        credentials.write_credential(
            "GEMINI_API_KEY", "new-secret", env_file=env_file, check_ignored=False
        )
    assert "old-secret" in env_file.read_text(encoding="utf-8")
    assert not list(tmp_path.glob("*.tmp"))

    # 2. Windows post-open lstat identity mismatch is refused even when _O_NOFOLLOW == 0.
    monkeypatch.setattr(credentials, "restrict_to_owner", lambda _p: None)
    monkeypatch.setattr(credentials, "_O_NOFOLLOW", 0)
    real_lstat = os.lstat
    lstat_calls = 0

    def _raced_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal lstat_calls
        res = real_lstat(path, *args, **kwargs)
        if Path(path) == env_file:
            lstat_calls += 1
            if lstat_calls >= 2:
                return types.SimpleNamespace(
                    st_mode=res.st_mode,
                    st_dev=res.st_dev,
                    st_ino=res.st_ino + 99999,
                    st_nlink=res.st_nlink,
                    st_file_attributes=0,
                )
        return res

    monkeypatch.setattr(os, "lstat", _raced_lstat)
    with pytest.raises(CredentialError, match="identity changed"):
        credentials.write_credential(
            "GEMINI_API_KEY", "raced-secret", env_file=env_file, check_ignored=False
        )
    assert "old-secret" in env_file.read_text(encoding="utf-8")

    # 3. setup_panel.save enforces check_ignored=True and refuses a git-tracked file.
    monkeypatch.setattr(os, "lstat", real_lstat)
    tracked_readme = ROOT / "README.md"
    before_bytes = tracked_readme.read_bytes()
    gemini_slot = setup_panel.slots()[0]
    ok_transport = lambda _u, _h: (200, '{"models":[]}')  # noqa: E731
    with pytest.raises(CredentialError, match="not ignored by git"):
        setup_panel.save(
            gemini_slot,
            "AIzaSyFakeValidTestKey123",
            env_file=tracked_readme,
            transport=ok_transport,
        )
    assert tracked_readme.read_bytes() == before_bytes


# --- #12: TranscriptStore atomic provenance, _copy_file_atomic, proposals, learning --------


def test_transcript_store_atomic_provenance_rollback_on_raw_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = TranscriptStore(tmp_path / "tx_store")
    raw = RawTranscript(
        media_id="atomic-tx-01",
        text_ckb="سڵاو",
        media_sha256="b" * 64,
        asr=AsrProvenance(canonical="omniASR_LLM_7B_v2", aligner="ctc_viterbi"),
        words=(Word("سڵاو", 0, 500, 0.99),),
    )
    real_link = os.link

    def _fail_on_raw_link(src: Any, dst: Any) -> None:
        if Path(dst).name.endswith(".transcript.raw.json"):
            raise FileExistsError("simulated raw collision")
        real_link(src, dst)

    monkeypatch.setattr(os, "link", _fail_on_raw_link)
    with pytest.raises(RawTranscriptImmutable):
        store.write_raw(raw, audio_sha256="c" * 64, producer="omni-v2")
    assert not store.raw_path("atomic-tx-01").exists()
    assert not store._audio_provenance_path("atomic-tx-01").exists()
    assert not store._digest_path("atomic-tx-01").exists()

    # Normal write publishes provenance + digest + raw cleanly and passes reuse.
    monkeypatch.setattr(os, "link", real_link)
    store.write_raw(raw, audio_sha256="c" * 64, producer="omni-v2")
    assert store._audio_provenance_path("atomic-tx-01").is_file()
    reused = store.reusable_raw("atomic-tx-01", "c" * 64, "omni-v2", "b" * 64)
    assert reused is not None and reused.media_id == "atomic-tx-01"


def test_transcript_store_reusable_raw_preserves_untouched_dir_and_locks_when_lock_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "orphan_store"
    store = TranscriptStore(store_root)
    (store_root / "orphan-01.transcript.raw.sha256").write_text("0" * 64, encoding="ascii")
    before_names = sorted(p.name for p in store_root.iterdir())

    acquired: list[Path] = []
    real_lock = transcripts._exclusive_file_lock

    def _spy_lock(lock_path: Path) -> Any:
        acquired.append(lock_path)
        return real_lock(lock_path)

    monkeypatch.setattr(transcripts, "_exclusive_file_lock", _spy_lock)

    # 1. Refusing an orphaned .sha256 without a lock file must NOT create any .lock file.
    with pytest.raises(RawTranscriptImmutable, match="admission"):
        store.reusable_raw(
            "orphan-01",
            "a" * 64,
            "omni-v2",
            "b" * 64,
            admission_policy="policy-v1",
        )
    assert sorted(p.name for p in store_root.iterdir()) == before_names
    assert acquired == []

    # 2. Checking an absent media_id also leaves the directory completely untouched.
    assert store.reusable_raw("absent-01", "a" * 64, "omni-v2", "b" * 64) is None
    assert sorted(p.name for p in store_root.iterdir()) == before_names
    assert acquired == []

    # 3. If a concurrent writer creates the lock + publishes mid-read, reusable_raw retries locked.
    raw = RawTranscript(
        media_id="raced-01",
        text_ckb="سڵاو",
        media_sha256="b" * 64,
        asr=AsrProvenance(canonical="omniASR_LLM_7B_v2", aligner="ctc_viterbi"),
        words=(Word("سڵاو", 0, 500, 0.99),),
    )
    real_locked_read = store._reusable_raw_locked
    raced_once = False

    def _simulate_concurrent_write(*args: Any, **kwargs: Any) -> RawTranscript | None:
        nonlocal raced_once
        if not raced_once:
            raced_once = True
            store.write_raw(
                raw,
                audio_sha256="c" * 64,
                producer="omni-v2",
                admission_policy="policy-v1",
            )
            raise RawTranscriptImmutable("simulated mid-publish orphan observation")
        return real_locked_read(*args, **kwargs)

    monkeypatch.setattr(store, "_reusable_raw_locked", _simulate_concurrent_write)
    recovered = store.reusable_raw(
        "raced-01",
        "c" * 64,
        "omni-v2",
        "b" * 64,
        admission_policy="policy-v1",
    )
    assert recovered is not None and recovered.media_id == "raced-01"
    expected_lock = store_root / ".raced-01.transcript.raw.lock"
    assert acquired.count(expected_lock) == 2  # once by write_raw, once by reusable_raw retry

    # 4. Subsequent reusable_raw once lock exists acquires the lock directly.
    acquired.clear()
    monkeypatch.setattr(store, "_reusable_raw_locked", real_locked_read)
    cached = store.reusable_raw(
        "raced-01",
        "c" * 64,
        "omni-v2",
        "b" * 64,
        admission_policy="policy-v1",
    )
    assert cached is not None and cached.media_id == "raced-01"
    assert acquired == [expected_lock]


def test_copy_file_atomic_concurrent_threads_leave_clean_destination(tmp_path: Path) -> None:
    dst = tmp_path / "shared_delivery.mp4"
    sources: list[tuple[Path, bytes]] = []
    for i in range(8):
        p = tmp_path / f"src_{i}.bin"
        data = f"payload-{i}-".encode() * 256
        p.write_bytes(data)
        sources.append((p, data))

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(pipeline._copy_file_atomic, src, dst) for src, _ in sources]
        for fut in futs:
            fut.result()

    assert dst.read_bytes() in {data for _, data in sources}
    assert not list(tmp_path.glob("*.tmp"))


def test_proposals_no_phantom_approved_on_collision_and_concurrent_learning_sequences(
    tmp_path: Path,
) -> None:
    work_dir = tmp_path / "prop_work"
    work_dir.mkdir()
    words = (Word("ڕۆژنامەوانی", 0, 800, 0.95), Word("کوردی.", 800, 1_700, 0.94))
    clip = _make_clip(
        words,
        in_ms=0,
        out_ms=4_300,
        raw_ckb="ڕۆژنامەوانی کوردی.",
        output=Output(
            title_ckb="t",
            description_ckb="d",
            crop_target="9:16",
            caption_style="line",
            durations=(30,),
        ),
    )
    report = {
        "media_id": "audit-media",
        "source": "x.mp4",
        "work_dir": str(work_dir),
        "complete": True,
        "skipped": [],
        "boundary": {
            "anchor_in_ms": 100,
            "anchor_out_ms": 4_100,
            "final_in_ms": 0,
            "final_out_ms": 4_300,
            "in_extended_by": "vad_onset",
            "out_extended_by": "tail",
            "sentence_complete": True,
            "confidence": None,
        },
        "candidates": [],
        "rejected": [],
        "clip": clip.to_dict(),
        "render": None,
        "delivery": None,
        "selected_sentences": [
            {
                "complete": True,
                "words": [
                    {"w": w.w, "start_ms": w.start_ms, "end_ms": w.end_ms, "conf": w.conf}
                    for w in words
                ],
            }
        ],
    }
    (work_dir / "report.json").write_text(json.dumps(report), encoding="utf-8")

    b_prop = propose_boundary_revision(work_dir, final_in_ms=50, final_out_ms=4_250)
    assert b_prop.valid
    commit_boundary_revision(
        work_dir,
        b_prop,
        revision_id="rev-b-1",
        approved_by="hawa",
        reason_code=ReasonCode.PREFERENCE,
        confirm=lambda _msg: True,
    )
    with pytest.raises(RevisionRejected, match="already exists"):
        commit_boundary_revision(
            work_dir,
            b_prop,
            revision_id="rev-b-1",
            approved_by="hawa",
            reason_code=ReasonCode.PREFERENCE,
            confirm=lambda _msg: True,
        )

    c_prop = propose_caption_revision(work_dir, caption_style="viral_popup")
    assert c_prop.valid
    commit_caption_revision(
        work_dir,
        c_prop,
        revision_id="rev-c-1",
        approved_by="hawa",
        reason_code=ReasonCode.PREFERENCE,
        confirm=lambda _msg: True,
    )
    with pytest.raises(RevisionRejected, match="already exists"):
        commit_caption_revision(
            work_dir,
            c_prop,
            revision_id="rev-c-1",
            approved_by="hawa",
            reason_code=ReasonCode.PREFERENCE,
            confirm=lambda _msg: True,
        )
    deltas = read_decision_deltas(work_dir / "decisions.jsonl")
    assert len(deltas) == 2
    assert [d.kind for d in deltas] == ["boundary", "caption"]

    # Concurrent record_decision_delta calls produce strictly unique contiguous sequences 1..8.
    conc_dir = tmp_path / "conc_learning"
    conc_dir.mkdir()

    def _record_one(idx: int) -> int:
        delta = record_decision_delta(
            conc_dir,
            f"media-{idx}",
            "boundary",
            DecisionOutcome.APPROVED,
            {"idx": idx},
            reason_code=ReasonCode.PREFERENCE,
            approved_by="hawa",
        )
        return delta.sequence

    with ThreadPoolExecutor(max_workers=8) as pool:
        seqs = list(pool.map(_record_one, range(8)))
    assert sorted(seqs) == list(range(1, 9))
    disk_deltas = read_decision_deltas(conc_dir / "decisions.jsonl")
    assert [d.sequence for d in disk_deltas] == list(range(1, 9))


# --- #13: LocalOmniDirector fail-stop modality + compiler._effective_local_modality --------


def test_local_omni_director_fail_stops_by_default_and_compiler_uses_effective_modality(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    words = (Word("سڵاو", 0, 500, 0.99), Word("جیهان.", 600, 1200, 0.99))
    wav_path = _write_16k_mono_pcm16_wav(tmp_path / "clip.wav", [500] * 16_000)

    calls: list[str] = []
    valid_script = DirectorScript(clip_id="omni-r01", hook_title_ckb="سڵاو جیهان")
    ok_resp = json.dumps({"choices": [{"message": {"content": valid_script.to_json()}}]})

    def _reject_audio_tx(url: str, body: bytes | None, _headers: Any) -> tuple[int, str]:
        calls.append(url)
        if body is not None and b"input_audio" in body:
            return 400, '{"error":{"message":"input_audio is not supported by this model"}}'
        return 200, ok_resp

    # 1. Default allow_modality_fallback=False fails stop immediately without silent downgrade.
    src_mp4 = tmp_path / "ep.mp4"
    src_mp4.write_bytes(b"mp4")
    proxy_mp4 = tmp_path / "proxy.mp4"
    proxy_mp4.write_bytes(b"mp4")
    monkeypatch.setattr(director, "_extract_omni_media", lambda *_a, **_kw: ([], b"RIFF-audio"))

    strict_dir = LocalOmniDirector(
        base_url="http://127.0.0.1:8000/v1",
        model_id="qwen-omni",
        modality="omni",
        transport=_reject_audio_tx,
    )
    with pytest.raises(DirectorUnavailable, match="strict fail-stop"):
        strict_dir.direct_clip(
            source_mp4=src_mp4,
            clip_in_ms=0,
            clip_out_ms=2000,
            clip_id="omni-r01",
            words=words,
            video_proxy=proxy_mp4,
            audio_wav=wav_path,
        )
    assert len(calls) == 1
    assert strict_dir.last_diagnostics["modality_rejections"][0]["rejected_modality"] == "omni"

    # 2. Explicit allow_modality_fallback=True downgrades to text and records last_modality_used.
    calls.clear()
    fb_dir = LocalOmniDirector(
        base_url="http://127.0.0.1:8000/v1",
        model_id="qwen-omni",
        modality="omni",
        allow_modality_fallback=True,
        transport=_reject_audio_tx,
    )
    script = fb_dir.direct_clip(
        source_mp4=src_mp4,
        clip_in_ms=0,
        clip_out_ms=2000,
        clip_id="omni-r01",
        words=words,
        video_proxy=proxy_mp4,
        audio_wav=wav_path,
    )
    assert script.clip_id == "omni-r01"
    assert fb_dir.last_modality_used == "text"
    assert len(calls) == 2

    # 3. compiler._effective_local_modality forwards director's actual last_modality_used ("text")
    #    to editorial polish & B-roll verification instead of stale active_cfg.local_modality.
    seen_polish_modality: list[str | None] = []
    seen_broll_local_vision: list[bool] = []

    class _DowngradedDir:
        modality = "omni"
        last_modality_used = "text"

        def direct_clip(self, **kwargs: Any) -> DirectorScript:
            return DirectorScript(clip_id=str(kwargs["clip_id"]), hook_title_ckb="سڵاو جیهان")

    def _spy_polish(*_a: Any, **kwargs: Any) -> Any:
        seen_polish_modality.append(kwargs.get("local_modality"))
        return types.SimpleNamespace(
            hook_title_ckb="سڵاو جیهان",
            word_repairs=(),
            visual_interrupts=(),
            visual_cues=(),
        )

    def _spy_broll(*_a: Any, **kwargs: Any) -> Any:
        seen_broll_local_vision.append(bool(kwargs.get("verify_with_local_vision")))
        raise RuntimeError("stop-after-broll-check")

    prep = compiler._PreparedTimeline(
        source_width=1920,
        source_height=1080,
        source_fps=25.0,
        effective_duration_ms=10_000,
        effective_words=words,
        raw_shot_cuts_ms=(),
        effective_shot_cuts_ms=(),
        effective_jump_cuts_ms=(),
        silence_plan=None,
        assembly_spans=None,
        clip_wav_path=wav_path,
        proxy_mp4_path=proxy_mp4,
        director_proxy_mp4=None,
    )
    monkeypatch.setattr(compiler, "_prepare_real_timeline", lambda **_kw: prep)
    monkeypatch.setattr(compiler, "create_director_brain", lambda *_a, **_kw: _DowngradedDir())
    monkeypatch.setattr(
        "hawedit.v8.editorial_polish.polish_clip_editorial_ckb",
        _spy_polish,
    )
    monkeypatch.setattr(compiler, "resolve_visual_cues_to_broll", _spy_broll)
    monkeypatch.setattr(compiler, "analyze_shot_visual_profiles", lambda *_a, **_kw: ())
    monkeypatch.setattr(compiler, "apply_visual_groundings_to_profiles", lambda p, _g: p)
    monkeypatch.setattr(compiler, "choreograph_cut_covers", lambda *_a, **_kw: ())
    monkeypatch.setattr(compiler, "protect_visual_gestures_in_cuts", lambda a, _g: a)
    monkeypatch.setattr(compiler, "_probe_video_dims", lambda *_a, **_kw: (1920, 1080))
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_kw: types.SimpleNamespace(
            protected_regions=(),
            reaction_spans=(),
            to_dict=lambda: {"protected_regions": [], "reaction_spans": [], "backends_used": []},
        ),
    )

    class _DummySub:
        def render_subtitles(self, **_kw: Any) -> SubtitleArtifact:
            raise AssertionError("not reached")

    class _DummyTracker:
        last_proxy_dims: tuple[int, int] | None = (1920, 1080)
        last_detections: tuple[Any, ...] = ()
        last_scores: tuple[Any, ...] = ()

        def compute_locked_crops(self, **_kw: Any) -> tuple[Any, ...]:
            return ()

    with pytest.raises(RuntimeError, match="stop-after-broll-check"):
        compiler.compile_v8_clip(
            clip_id="eff-mod-r01",
            words=words,
            out_dir=tmp_path / "eff_out",
            source_mp4=src_mp4,
            clip_in_ms=0,
            clip_out_ms=10_000,
            subtitle_renderer=_DummySub(),
            speaker_tracker=_DummyTracker(),  # type: ignore[arg-type]
            semantic_visual_cues=(VisualCue(0, 2000, "broll_pip", "city skyline"),),
            semantic_word_idx_to_ms={0: 4_000},
            config=V8CompileConfig(
                director_backend="local-omni",
                local_modality="omni",
                enable_broll=True,
                enable_audio_proofread=False,
                enable_grill=False,
                enable_asd=False,
                enable_local_vlm=False,
            ),
        )
    assert seen_polish_modality == ["text"]
    assert seen_broll_local_vision == [False]


# --- #14: delivery cuts, audio stream duration, caption band routing, render ASS check -----


def test_delivery_measure_and_render_invariants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 14a. build_effective_source_cuts ignores ASS dialogue cue boundaries.
    ass_path = tmp_path / "cues.ass"
    ass_path.write_text(
        "[V4+ Styles]\n"
        "Style: KurdishTop,Noto Naskh Arabic,64,&H00FFFFFF,&H0000FFFF,&H00000000,&H80000000,"
        "0,0,0,0,100,100,0,0,1,3,0,8,40,40,80,1\n"
        "Style: EndCard,Noto Naskh Arabic,72,&H00FFFFFF,&H0000FFFF,&H00000000,&H80000000,"
        "1,0,0,0,100,100,0,0,1,3,0,5,40,40,0,1\n"
        "Style: Kurdish,Noto Naskh Arabic,64,&H00FFFFFF,&H0000FFFF,&H00000000,&H80000000,"
        "0,0,0,0,100,100,0,0,1,3,0,2,40,40,180,1\n"
        "[Events]\n"
        "Dialogue: 0,0:00:00.20,0:00:01.00,KurdishTop,,0,0,0,,سەرەوە\n"
        "Dialogue: 0,0:00:01.20,0:00:02.00,EndCard,,0,0,0,,ناوەڕاست\n"
        "Dialogue: 0,0:00:02.20,0:00:03.00,Kurdish,,0,0,0,,خوارەوە\n",
        encoding="utf-8",
    )
    cuts = build_effective_source_cuts(
        1_000,
        (5_000,),
        edit_plan_cuts=(400,),
        silence_cuts=(900,),
        ass_path=ass_path,
    )
    assert cuts == (1_400, 1_900, 5_000)

    # 14b. probe_audio_dynamics reports actual audio stream duration, not container duration.
    ebur_stderr = (
        "  Integrated loudness:\n    I:         -16.0 LUFS\n"
        "  Loudness range:\n    LRA:         4.2 LU\n"
        "  True peak:\n    Peak:       -1.5 dBFS\n"
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: subprocess.CompletedProcess([], 0, stdout="", stderr=ebur_stderr),
    )
    audio_m = probe_audio_dynamics(
        tmp_path / "fake.mp4",
        tmp_path / "ffmpeg",
        audio_info={
            "codec_name": "aac",
            "sample_rate": "48000",
            "channels": 2,
            "duration": "3.111",
        },
        total_duration_ms=5_000,
    )
    assert audio_m.duration_ms == 3_111

    # 14c. probe_caption_ink routes top/center/bottom bands from ASS alignment/style.
    parsed = _parse_ass_dialogue_cues_with_bands(ass_path)
    assert [band for _, _, band in parsed] == ["top", "center", "bottom"]

    seen_bands: list[tuple[int, int]] = []

    class _FakeCap:
        def __init__(self, _path: str) -> None:
            pass

        def isOpened(self) -> bool:
            return True

        def get(self, prop: int) -> float:
            return 1920.0 if prop == cv2.CAP_PROP_FRAME_HEIGHT else 25.0

        def set(self, _prop: int, _val: float) -> bool:
            return True

        def read(self) -> tuple[bool, np.ndarray[Any, Any]]:
            return True, np.zeros((1920, 1080, 3), dtype=np.uint8)

        def release(self) -> None:
            pass

    def _spy_ink(_f: Any, top: int, bot: int, **_kw: Any) -> tuple[bool, float]:
        seen_bands.append((top, bot))
        return True, 5.0

    monkeypatch.setattr(cv2, "VideoCapture", _FakeCap)
    monkeypatch.setattr(measure, "detect_caption_ink_in_band", _spy_ink)
    cap_m = probe_caption_ink(tmp_path / "fake.mp4", ass_path=ass_path)
    assert cap_m.events_count == 3
    assert seen_bands == [(38, 768), (576, 1344), (1248, 1824)]

    # 14d. render_clip checks ASS timestamps against tightened effective_duration_ms.
    overrun_ass = tmp_path / "overrun.ass"
    overrun_ass.write_text(
        "[Script Info]\nPlayResX: 1080\nPlayResY: 1920\n"
        "[Events]\n"
        "Dialogue: 0,0:00:07.50,0:00:08.50,Kurdish,,0,0,0,,درەنگە\n",
        encoding="utf-8",
    )
    clip = _make_clip((Word("درەنگە", 0, 500, 0.99),), in_ms=0, out_ms=10_000)
    clip = Clip(
        clip_id=clip.clip_id,
        media_id=clip.media_id,
        media_sha256=clip.media_sha256,
        in_ms=clip.in_ms,
        out_ms=clip.out_ms,
        discovery_path=clip.discovery_path,
        boundary=clip.boundary,
        transcript=clip.transcript,
        editorial=Editorial(
            hook_score=0.9,
            self_contained=True,
            meaning_fidelity=0.95,
            misleading_edit_risk=0.01,
            cultural_landing=0.9,
            narrative_role="payoff",
            judge=KURDISH_EDITORIAL_JUDGE,
        ),
        output=Output(
            title_ckb="سەردێڕ",
            description_ckb="وەسف",
            crop_target="9:16",
            caption_style="line",
            durations=(30,),
        ),
        provenance=Provenance(
            git_commit="a" * 40,
            revisions_digest="b" * 64,
            judge_prompt_sha256="c" * 64,
            judge_response_id="resp-1",
            thresholds={"min_hook_score": 0.7},
            vad_scene={"threshold": 0.5},
            crop_constants={"width": 1080},
            ffmpeg={"version": "8.1"},
        ),
    )
    plan = SilencePlan(
        clip_in_ms=0,
        clip_out_ms=10_000,
        retained_intervals_ms=((0, 2_000), (6_000, 10_000)),
        removed_intervals_ms=((2_000, 6_000),),
        total_removed_ms=4_000,
        threshold_ms=600,
        target_gap_ms=200,
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd,
            0,
            stdout=(
                "ffmpeg version 8.1\n"
                "configuration: --enable-libass --enable-libharfbuzz --enable-libfribidi\n"
            ),
            stderr="",
        ),
    )
    monkeypatch.setattr(render, "linked_libraries", lambda _p: ())
    monkeypatch.setattr(render, "assert_rtl_stack", lambda *_a: None)
    monkeypatch.setattr(render, "encoder_available", lambda *_a: True)
    with pytest.raises(CaptionsOutsideClip):
        render.render_clip(
            clip,
            tmp_path / "src.mp4",
            overrun_ass,
            ROOT / "assets" / "fonts",
            tmp_path / "out.mp4",
            1920,
            1080,
            encoder=Encoder.X264,
            silence_plan=plan,
            for_review=True,
            ffmpeg=tmp_path / "ffmpeg",
        )


def test_private_cache_replay_uses_container_duration_when_audio_exceeds_video(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = ROOT / "tests" / "fixtures" / "kurdish-speech-3cuts.mp4"
    fixture_sha = hashlib.sha256(fixture.read_bytes()).hexdigest()
    words = (
        Word("ڕۆژنامەوانی", 100, 800, 0.95),
        Word("کوردی", 850, 1_650, 0.94),
        Word("گرنگە.", 1_650, 2_300, 0.93),
    )
    transcript = RawTranscript(
        media_id="cache-dur",
        text_ckb="ڕۆژنامەوانی کوردی گرنگە.",
        media_sha256=fixture_sha,
        asr=AsrProvenance(canonical="omniASR_LLM_7B_v2", aligner="ctc_viterbi"),
        words=words,
    )
    verdict = JudgeVerdict(
        candidate_id="cand-1",
        hook_score=0.88,
        self_contained=True,
        payoff_at_ms=2_100,
        meaning_fidelity=0.95,
        misleading_edit_risk=0.02,
        cultural_landing=0.85,
        narrative_role="payoff",
        title_ckb="ڕۆژنامەوانی کوردی",
        description_ckb="بابەتێکی گرنگ دەربارەی ڕۆژنامەوانی کوردی.",
        hashtags_ckb=("#کوردی",),
        judge=KURDISH_EDITORIAL_JUDGE,
        clip_in_ms=100,
        clip_out_ms=2_300,
    )

    for case_idx, (video_ms, audio_ms, expected_ms) in enumerate(
        [(3_840, 3_867, 3_867), (4_020, 3_950, 4_020)]
    ):
        work_dir = tmp_path / f"work_{case_idx}"
        cand_dir = work_dir / "review" / "cache-dur-s0-0"
        cand_dir.mkdir(parents=True)

        def _fake_inspect(
            _candidate_dir: Path,
            *,
            clip: Clip,
            ffmpeg: Path | None = None,
            _v_ms: int = video_ms,
            _a_ms: int = audio_ms,
        ) -> Any:
            del ffmpeg
            measurement = measure.ClipMeasurement(
                schema=1,
                file=measure.FileSummary(path="clip.mp4", sha256="a" * 64, size_bytes=1024),
                video=measure.VideoMeasurement(
                    width=1080,
                    height=1920,
                    fps=25.0,
                    fps_ratio="25/1",
                    duration_ms=_v_ms,
                    frames_count=96,
                    bitrate_kbps=1200.0,
                    codec="h264",
                    pix_fmt="yuv420p",
                    color_space="bt709",
                    color_transfer="bt709",
                    color_primaries="bt709",
                ),
                audio=measure.AudioMeasurement(
                    codec="aac",
                    sample_rate=48_000,
                    channels=2,
                    duration_ms=_a_ms,
                    integrated_lufs=-14.0,
                    true_peak_db=-1.0,
                    lra_lu=4.0,
                    silences=[],
                    total_silence_ms=0,
                    silence_share=0.0,
                ),
                scenes={"cuts_ms": []},
                faces=measure.FaceTrackMeasurement(
                    sample_interval_ms=200,
                    samples_count=1,
                    face_detected_frames_count=1,
                    face_detected_share=1.0,
                    median_face_height_share=0.25,
                    median_y_center_share=0.35,
                ),
                captions=measure.CaptionMeasurement(
                    events_count=1,
                    ink_energy_detected_share=1.0,
                    median_contrast_ratio=10.0,
                ),
                vmaf=None,
                tool_metadata={"ffmpeg_version": "ffmpeg test"},
            )
            edit_plan = types.SimpleNamespace(
                time_mapping=types.SimpleNamespace(output_duration_ms=3_840)
            )
            return types.SimpleNamespace(clip=clip, edit_plan=edit_plan, measurement=measurement)

        monkeypatch.setattr(pipeline, "inspect_existing_review_candidate", _fake_inspect)
        run = pipeline.run_pipeline(
            fixture,
            work_dir,
            media_id="cache-dur",
            transcript=transcript,
            select_sentences=(0,),
            verdict=verdict,
        )
        assert isinstance(run.render, render.RenderResult), run.render
        assert run.render.measured_duration_ms == expected_ms


# --- #15: studio_artifacts semaphore release, UploadStore fallback/wedge, doctor TTL -------


def test_open_preview_releases_snapshot_semaphore_before_yield(tmp_path: Path) -> None:
    fixture_mp4 = ROOT / "tests" / "fixtures" / "kurdish-speech-3cuts.mp4"
    measurement = measure_clip(fixture_mp4).to_dict()
    jobs_root = tmp_path / "jobs"
    clip_dir = jobs_root / "job-sem" / "review" / "clip-1"
    clip_dir.mkdir(parents=True)
    shutil.copy2(fixture_mp4, clip_dir / "clip-1.mp4")
    (clip_dir / "clip-1.measured.json").write_text(json.dumps(measurement), encoding="utf-8")
    (jobs_root / "job-sem" / "report.json").write_text(
        json.dumps(
            {
                "episode_manifest": {
                    "clips": [{"clip_id": "clip-1", "delivery_dir": "review/clip-1"}]
                }
            }
        ),
        encoding="utf-8",
    )

    with studio_artifacts.open_preview(jobs_root, "job-sem", "clip-1") as snap:
        assert snap.size > 0
        # Semaphore must ALREADY be released while the caller holds the yielded snapshot!
        assert studio_artifacts._SNAPSHOTS.acquire(blocking=False)
        studio_artifacts._SNAPSHOTS.release()


def test_upload_store_pruned_ready_source_fallback_and_no_receiving_quota_wedge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = UploadStore(tmp_path / "uploads", max_bytes=10 * 1024 * 1024, reserve_bytes=0)
    monkeypatch.setattr(
        studio_uploads,
        "_probe",
        lambda _p: {"width": 1080, "height": 1920, "duration_ms": 5000},
    )

    payload = b"\x00\x00\x00\x18ftypmp42" + b"video-bytes" * 64
    ticket = store.begin("clip.mp4", len(payload))
    sid = str(ticket["upload_id"])
    res = store.receive(sid, io.BytesIO(payload), content_length=len(payload))
    assert res["source_id"] == sid

    # Backdate expires_at so the ready ticket is expired, then prune it.
    ticket_path = store.root / "tickets" / f"{sid}.json"
    ticket_doc = json.loads(ticket_path.read_text(encoding="utf-8"))
    ticket_doc["expires_at"] = time.time() - 60.0
    ticket_path.write_text(json.dumps(ticket_doc), encoding="utf-8")
    removed = store.prune_expired_tickets(max_age_s=0)
    assert removed == 1
    assert not ticket_path.exists()
    desc = store.describe(sid)
    assert desc["source_id"] == sid
    assert store.source(sid).is_file()
    path, digest, verified = store.source_for_job(sid)
    assert path.is_file() and digest == hashlib.sha256(payload).hexdigest() and verified is True

    # Non-active crashed "receiving" ticket must NOT wedge quota for 24h.
    crashed_id = "c" * 32
    crashed_ticket = {
        "upload_id": crashed_id,
        "state": "receiving",
        "filename": "crashed.mp4",
        "suffix": ".mp4",
        "size": 9 * 1024 * 1024,
        "created_at": time.time(),
        "expires_at": time.time() + 86_400,
    }
    crashed_path = store.root / "tickets" / f"{crashed_id}.json"
    crashed_path.write_text(json.dumps(crashed_ticket), encoding="utf-8")
    crashed_path.chmod(0o600)
    assert store._reserved() == 0


def test_v8_doctor_endpoint_uses_30s_ttl_cache_and_refresh_bypass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hawedit.v8.doctor as doctor_mod

    calls = 0

    def _fake_doctor() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"ok": True, "call": calls}

    monkeypatch.setattr(doctor_mod, "run_v8_doctor", _fake_doctor)
    web.clear_v8_doctor_cache()
    try:
        st1, body1 = _http_get("/api/v8/doctor")
        st2, body2 = _http_get("/api/v8/doctor")
        assert st1 == 200 and st2 == 200
        assert calls == 1
        assert body1["call"] == 1 and body2["call"] == 1

        st3, body3 = _http_get("/api/v8/doctor?refresh=1")
        assert st3 == 200
        assert calls == 2
        assert body3["call"] == 2
    finally:
        web.clear_v8_doctor_cache()


# --- #16: blind_review cross-drive, hyperframes fonts.ready & Y scale, youtube bounds ------


def test_blind_review_cross_drive_fallback_uses_file_uri(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vid = tmp_path / "sample.mp4"
    vid.write_bytes(b"mp4-bytes")
    out_html = tmp_path / "review.html"

    def _cross_drive_relpath(_p: Any, _start: Any = None) -> str:
        raise ValueError("path is on mount 'D:', start on mount 'C:'")

    monkeypatch.setattr(os.path, "relpath", _cross_drive_relpath)
    blind_review.write_blind_review([vid], out_html)
    html = out_html.read_text(encoding="utf-8")
    assert vid.resolve().as_uri() in html


def test_hyperframes_fonts_ready_invalidation_and_scaled_y_floors() -> None:
    tmpl = hyperframes_subs._HYPERFRAMES_OVERLAY_TEMPLATE
    assert "document.fonts.ready.then" in tmpl
    assert "lastChunkIdx = -1;" in tmpl
    assert "renderAtMs(lastRenderedMs);" in tmpl
    assert "const yScale = DATA.height / 1920.0;" in tmpl

    y_720p = hyperframes_subs._compute_face_safe_card_y(
        face_envelope=(200, 600),
        card_height_px=120,
        y_center_px=880,
        canvas_height=1280,
        preferred_zone="top",
        default_y=80,
    )
    assert 0 <= y_720p <= 1280 - 120
    y_low_720p = hyperframes_subs._compute_face_safe_card_y(
        face_envelope=(10, 900),
        card_height_px=120,
        y_center_px=880,
        canvas_height=1280,
        preferred_zone="top",
        default_y=80,
    )
    assert 0 <= y_low_720p <= 1280 - 120


def test_youtube_max_filesize_and_disk_space_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = tmp_path / "yt_lib"
    lib.mkdir()
    fake_ffmpeg = tmp_path / "ffmpeg"
    fake_ffmpeg.write_text("", encoding="utf-8")
    monkeypatch.setattr(captions, "find_ffmpeg", lambda: fake_ffmpeg)
    monkeypatch.setattr(
        shutil, "which", lambda name: "/usr/bin/yt-dlp" if name == "yt-dlp" else None
    )

    # 1. Insufficient disk space fails stop before invoking yt-dlp.
    DiskUsage = shutil.disk_usage(lib).__class__
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: DiskUsage(10_000, 9_500, 500))
    with pytest.raises(ValueError, match="Insufficient free disk space"):
        youtube.resolve_youtube_source("https://www.youtube.com/watch?v=dQw4w9WgXcQ", lib)

    # 2. Sufficient disk space passes --max-filesize from HAWEDIT_YOUTUBE_MAX_BYTES to yt-dlp.
    monkeypatch.setenv(youtube.YOUTUBE_MAX_BYTES_ENV, "123456789")
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _p: DiskUsage(10 * 1024**3, 1 * 1024**3, 9 * 1024**3),
    )
    seen_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(list(cmd))
        bundle_dir = Path(kw["cwd"])
        (bundle_dir / "dQw4w9WgXcQ.mp4").write_bytes(b"mp4")
        (bundle_dir / "dQw4w9WgXcQ.info.json").write_text(
            json.dumps({"id": "dQw4w9WgXcQ", "ext": "mp4", "extractor_key": "Youtube"}),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    resolved = youtube.resolve_youtube_source("https://www.youtube.com/watch?v=dQw4w9WgXcQ", lib)
    assert resolved.is_file()
    assert len(seen_cmds) == 1
    cmd = seen_cmds[0]
    idx = cmd.index("--max-filesize")
    assert cmd[idx + 1] == "123456789"


# --- #17: verify.sh no eval + early GATE_DEPTH refusal + atomic_fs.sha256_bound_file -------


def test_verify_sh_has_no_eval_and_refuses_nested_gate_before_lint() -> None:
    verify_script = ROOT / "scripts" / "verify.sh"
    text = verify_script.read_text(encoding="utf-8")
    assert "eval " not in text

    res = subprocess.run(
        [str(_bash()), str(verify_script)],
        cwd=ROOT,
        env={**os.environ, "HAWEDIT_GATE_DEPTH": "1"},
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    assert res.returncode == 4
    assert "REFUSED: nested gate invocation" in res.stderr
    assert "==> lint" not in res.stdout


def test_sha256_bound_file_streams_and_refuses_hardlinks(tmp_path: Path) -> None:
    target = tmp_path / "payload.bin"
    data = b"hawedit-streaming-digest-payload-" * 50
    target.write_bytes(data)

    expected = hashlib.sha256(data).hexdigest()
    assert atomic_fs.sha256_bound_file(target, "artifact", chunk_size=37) == expected

    alias = tmp_path / "hardlink.bin"
    os.link(target, alias)
    with pytest.raises(OSError, match="hardlink"):
        atomic_fs.sha256_bound_file(target, "artifact")


# --- #18: story_editor slice WAV/TTL cache, captions cheap guards, assembly wide gaps ------


def test_story_editor_uses_slice_wav_and_ttl_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _write_16k_mono_pcm16_wav(tmp_path / "ep.wav", [1000] * 32_000)
    words = (Word("سڵاو", 200, 600, 0.99), Word("کوردستان", 700, 1200, 0.99))

    monkeypatch.setattr(
        story_editor,
        "_load_pcm16_mono",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must use _load_pcm16_mono_slice")),
    )
    formatted = story_editor._format_indexed_episode_transcript(words, audio_wav=wav_path)
    assert "سڵاو" in formatted

    # TTL cache test on _resolve_local_model
    monkeypatch.delenv("HAWEDIT_OMNI_MODEL", raising=False)
    monkeypatch.delenv("HAWEDIT_LOCAL_MODEL", raising=False)
    story_editor._LOCAL_MODEL_CACHE.clear()
    now_box = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now_box[0])
    tx_calls = 0

    def _models_tx(_url: str, _body: Any, _hdrs: Any) -> tuple[int, str]:
        nonlocal tx_calls
        tx_calls += 1
        return 200, json.dumps({"data": [{"id": f"model-{tx_calls}"}]})

    try:
        m1 = story_editor._resolve_local_model(
            "http://127.0.0.1:9999/v1", None, _models_tx, use_cache=True
        )
        m2 = story_editor._resolve_local_model(
            "http://127.0.0.1:9999/v1", None, _models_tx, use_cache=True
        )
        assert m1 == "model-1" and m2 == "model-1" and tx_calls == 1
        now_box[0] += 61.0
        m3 = story_editor._resolve_local_model(
            "http://127.0.0.1:9999/v1", None, _models_tx, use_cache=True
        )
        assert m3 == "model-2" and tx_calls == 2
    finally:
        story_editor._LOCAL_MODEL_CACHE.clear()


def test_chunk_caption_events_evaluates_cheap_guards_before_ffmpeg_measurement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    words = (Word("یەک", 0, 300, 0.99), Word("دوو", 350, 700, 0.99), Word("سێ", 750, 1100, 0.99))
    monkeypatch.setattr(
        captions,
        "measure_rendered_caption_width",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not invoke measurement")),
    )
    chunks = chunk_caption_events(words, max_words=1, max_width_px=900)
    assert [len(c) for c in chunks] == [1, 1, 1]


def test_assembly_unique_ass_and_per_span_seek_for_wide_gaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _span(idx: int, start_ms: int, end_ms: int) -> AssemblySpan:
        s = Sentence((Word("سڵاو.", start_ms, end_ms, 0.99),), True)
        return AssemblySpan(idx, start_ms, end_ms, end_ms - start_ms, (s,), "body")

    near = (_span(0, 1_000, 3_000), _span(1, 5_000, 8_000))
    wide = (_span(0, 1_000, 3_000), _span(1, 200_000, 205_000))
    reordered = (_span(0, 20_000, 23_000), _span(1, 5_000, 8_000))
    assert not _needs_per_span_inputs(near)
    assert _needs_per_span_inputs(wide)
    assert _needs_per_span_inputs(reordered)

    src = tmp_path / "episode.mp4"
    src.write_bytes(b"mp4")
    args, offsets = _per_span_input_args(wide, src)
    assert args.count("-i") == 2
    assert offsets == (0, 199_000)
    flt = assembled_splice_filter(wide, input_offsets_ms=offsets)
    assert "[0:v]trim=start=1.000:end=3.000" in flt
    assert "[1:v]trim=start=1.000:end=6.000" in flt

    # Verify render_assembled_reel emits unique per-call .ass filenames (not assembled.ass).
    words = (Word("سڵاو", 0, 500, 0.99), Word("جیهان.", 600, 1200, 0.99))
    reel = AssembledReel(
        spans=wide,
        assembled_sentences=(Sentence(words, True),),
        total_duration_ms=7_000,
        raw_text="سڵاو جیهان.",
        norm_text="سڵاو جیهان.",
    )
    work_dir = tmp_path / "asm_work"
    monkeypatch.setattr(assembly, "find_ffmpeg", lambda: tmp_path / "ffmpeg")
    monkeypatch.setattr(assembly, "linked_libraries", lambda _p: ())
    monkeypatch.setattr(assembly, "assert_rtl_stack", lambda *_a: None)
    monkeypatch.setattr(assembly, "_assert_fonts_dir_provenance", lambda _p: None)
    monkeypatch.setattr(captions, "measure_rendered_caption_width", lambda *_a, **_kw: 100.0)
    seen_ffmpeg_cmds: list[list[str]] = []

    def _fake_asm_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if "-buildconf" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="configuration: --enable-libass --enable-libharfbuzz --enable-libfribidi\n",
                stderr="",
            )
        seen_ffmpeg_cmds.append(list(cmd))
        raise RuntimeError("stop-before-ffmpeg")

    monkeypatch.setattr(subprocess, "run", _fake_asm_run)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="stop-before-ffmpeg"):
            render_assembled_reel(
                reel,
                src,
                tmp_path / "clip_out.mp4",
                work_dir=work_dir,
                source_width=1920,
                source_height=1080,
                caption_style=CaptionStyle.LINE,
                fonts_dir=ROOT / "assets" / "fonts",
            )
    ass_files = sorted(work_dir.glob("clip_out.*.ass"))
    assert len(ass_files) == 2
    assert not (work_dir / "assembled.ass").exists()
    assert len(seen_ffmpeg_cmds) == 2
    assert seen_ffmpeg_cmds[0].count("-i") == 2


# --- #20: broll PNG MIME & no cand-0 poisoning, episode._safe_media_id, measure bbox -------


def test_broll_preserves_png_mime_and_does_not_poison_cache_with_rejected_candidate_0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    png_bytes = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 5000)
    jpg_bytes = b"\xff\xd8\xff\xe0" + (b"\x00" * 5000)
    assert broll._sniff_image_ext(png_bytes) == ".png"
    assert broll._sniff_image_mime(png_bytes, tmp_path / "misnamed.jpg") == "image/png"

    wm_json = json.dumps(
        {
            "query": {
                "pages": {
                    "1": {
                        "title": "File:Bad0.jpg",
                        "imageinfo": [
                            {
                                "url": "https://upload.wikimedia.org/bad0.jpg",
                                "mime": "image/jpeg",
                                "width": 1200,
                                "height": 800,
                                "extmetadata": {"LicenseShortName": {"value": "CC0"}},
                            }
                        ],
                    },
                    "2": {
                        "title": "File:Good1.png",
                        "imageinfo": [
                            {
                                "url": "https://upload.wikimedia.org/good1.png",
                                "mime": "image/png",
                                "width": 1200,
                                "height": 800,
                                "extmetadata": {"LicenseShortName": {"value": "CC0"}},
                            }
                        ],
                    },
                }
            }
        }
    ).encode("utf-8")

    def _wm_tx(url: str, _body: Any, _hdrs: Any) -> tuple[int, bytes]:
        if "api.php" in url:
            return 200, wm_json
        if "bad0.jpg" in url:
            return 200, jpg_bytes
        if "good1.png" in url:
            return 200, png_bytes
        raise AssertionError(f"unexpected url {url}")

    # Candidate 0 fails VLM check; candidate 1 (PNG) passes.
    monkeypatch.setattr(
        broll,
        "verify_broll_relevance_local",
        lambda path, *_a, **_kw: (path.suffix == ".png", 0.9 if path.suffix == ".png" else 0.1),
    )
    cache_dir = tmp_path / "broll_cache"
    cue = VisualCue(
        anchor_word_idx=0,
        duration_ms=2000,
        layout="broll_pip",
        query_en="kurdish mountain sunset",
    )
    broll_items, _stat_interrupts = broll.resolve_visual_cues_to_broll(
        (cue,),
        {0: 4_000},
        duration_ms=12_000,
        cache_dir=cache_dir,
        enable_web_stock=True,
        enable_ai_images=False,
        verify_with_gemini=False,
        verify_with_local_vision=True,
        transport=_wm_tx,
    )
    assert len(broll_items) == 1
    winner_path = broll_items[0].path
    assert winner_path.suffix == ".png"
    assert winner_path.read_bytes() == png_bytes
    assert not list(cache_dir.glob("*_cand_*"))
    assert not winner_path.with_suffix(".jpg").exists()


def test_episode_safe_media_id_hardening_and_measure_bbox_ink_detection() -> None:
    long_ckb = "پۆدکاستی_کوردستان_" * 12
    for raw in ("CON", "ep..29", ".leading", "   ...   ", long_ckb):
        safe = episode._safe_media_id(raw)
        assert validate_media_id(safe) == safe
        assert len(safe.encode("utf-8")) <= 180
        assert ".." not in safe
        assert safe.split(".", 1)[0].upper() != "CON"
    assert episode._safe_media_id("...") != episode._safe_media_id("   ")

    # Bright outlined glyph components on mid-gray background -> detected via bbox slicing.
    # For frame height=240 (scale_y=0.125), glyph height must fit in [4, 20].
    frame = np.full((240, 360, 3), 110, dtype=np.uint8)
    for x in range(40, 280, 28):
        frame[173:191, x - 2 : x + 14] = (15, 15, 15)  # dark stroke outline
        frame[175:189, x : x + 12] = (245, 245, 245)  # bright glyph fill (h=14, w=12)
    has_ink, contrast = detect_caption_ink_in_band(frame, 150, 230)
    assert has_ink is True
    assert contrast is not None and contrast > 1.0

    # Dark glyph components on bright background (mean_gray > 165).
    bright_frame = np.full((240, 360, 3), 235, dtype=np.uint8)
    for x in range(40, 280, 28):
        bright_frame[175:189, x : x + 12] = (20, 20, 20)
    has_dark_ink, dark_contrast = detect_caption_ink_in_band(bright_frame, 150, 230)
    assert has_dark_ink is True
    assert dark_contrast is not None and dark_contrast > 1.0


# --- Footnotes #1-#10 ----------------------------------------------------------------------


def test_footnote_condenser_governance_thought_strict_bool_beats_and_non_overlapping_arcs() -> None:
    s0 = Sentence((Word("یەکەم", 0, 500, 0.99), Word("کوردی.", 500, 1000, 0.99)), True)
    s1 = Sentence((Word("دووەم", 2000, 2500, 0.99), Word("کوردی.", 2500, 3000, 0.99)), True)

    # 1a. Governance blocks confidential upload without ZDR before calling transport.
    blocked_eval = GeminiStoryEvaluator(
        api_key="fake-key",
        governance=Governance(confidential=True, zero_data_retention=False),
        transport=lambda _req: (_ for _ in ()).throw(AssertionError("transport must not run")),
    )
    with pytest.raises(GeminiUnavailable, match="zero-data-retention"):
        blocked_eval.evaluate_story((s0, s1), target_duration_ms=2000)

    # 1b. Skips thought=True part and parses next JSON part.
    valid_payload = json.dumps(
        {
            "headline_kurdish": "سەردێڕ",
            "summary_kurdish": "کورتە",
            "virality_score": 0.85,
            "core_topic": "چیرۆک",
            "sentences": [
                {
                    "index": 0,
                    "narrative_role": "hook",
                    "importance_score": 0.9,
                    "keep": True,
                    "reason": "opening",
                },
                {
                    "index": 1,
                    "narrative_role": "payoff",
                    "importance_score": 0.9,
                    "keep": False,
                    "reason": "trim",
                },
            ],
        }
    )
    thought_resp = json.dumps(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"thought": True, "text": "internal chain of thought"},
                            {"text": valid_payload},
                        ]
                    }
                }
            ]
        }
    ).encode("utf-8")
    thought_eval = GeminiStoryEvaluator(api_key="fake-key", transport=lambda _r: thought_resp)
    ev_res = thought_eval.evaluate_story((s0, s1), target_duration_ms=2000)
    assert [e.keep for e in ev_res.sentence_evaluations] == [True, False]

    # 1c. Rejects non-bool string "false" for keep.
    bad_keep_payload = json.loads(valid_payload)
    bad_keep_payload["sentences"][1]["keep"] = "false"
    bad_resp = json.dumps(
        {"candidates": [{"content": {"parts": [{"text": json.dumps(bad_keep_payload)}]}}]}
    ).encode("utf-8")
    with pytest.raises(StoryCondensationError, match="must be a JSON boolean"):
        GeminiStoryEvaluator(api_key="fake-key", transport=lambda _r: bad_resp).evaluate_story(
            (s0, s1), target_duration_ms=2000
        )

    # 1d. Long-story heuristic assigns each StoryBeat its own span's sentence indices.
    long_sents = tuple(
        Sentence(
            (
                Word(f"ڕستەی{i}", i * 5_000, i * 5_000 + 2_000, 0.99),
                Word("گرنگە!", i * 5_000 + 2_000, i * 5_000 + 4_000, 0.99),
            ),
            True,
        )
        for i in range(12)
    )
    plan = condense_story(
        long_sents, target_duration_ms=30_000, min_duration_ms=15_000, max_duration_ms=45_000
    )
    assert len(plan.beats) >= 2
    beat_index_sets = [set(b.sentence_indices) for b in plan.beats]
    for i in range(len(beat_index_sets)):
        for j in range(i + 1, len(beat_index_sets)):
            assert beat_index_sets[i].isdisjoint(beat_index_sets[j])

    # 1e. condense_multiple_arcs filters overlapping candidate plans.
    ep_sents = tuple(
        Sentence(
            (
                Word(f"بەسەرهات{i}", i * 6_000, i * 6_000 + 2_500, 0.99),
                Word("گرنگە!", i * 6_000 + 2_500, i * 6_000 + 5_000, 0.99),
            ),
            True,
        )
        for i in range(30)
    )
    arcs = condense_multiple_arcs(
        ep_sents,
        max_clips=3,
        target_duration_ms=30_000,
        min_duration_ms=15_000,
        max_duration_ms=45_000,
    )
    assert len(arcs) >= 2
    for i, a in enumerate(arcs):
        a_env = (a.retained_spans[0][0], a.retained_spans[-1][1])
        for b in arcs[i + 1 :]:
            assert set(a.retained_sentence_indices).isdisjoint(set(b.retained_sentence_indices))
            b_env = (b.retained_spans[0][0], b.retained_spans[-1][1])
            assert not (a_env[0] < b_env[1] and b_env[0] < a_env[1])


def test_footnote_judge_accepts_pass_verdict_and_is_approved() -> None:
    qc_pass = QcRecord(
        reviewer="hawa",
        reviewed_at="2026-12-01T12:00:00Z",
        mp4_sha256="a" * 64,
        seconds_watched=30.0,
        verdict="pass",
        notes="looks good",
    )
    judge.assert_model_agreement_cannot_bypass_human_qc((), qc_pass)

    qc_legacy = types.SimpleNamespace(verdict="approve")
    judge.assert_model_agreement_cannot_bypass_human_qc((), qc_legacy)

    qc_reject = QcRecord(
        reviewer="hawa",
        reviewed_at="2026-12-01T12:00:00Z",
        mp4_sha256="a" * 64,
        seconds_watched=30.0,
        verdict="reject",
        notes="bad",
    )
    with pytest.raises(ValueError, match="non-approved verdict"):
        judge.assert_model_agreement_cannot_bypass_human_qc((), qc_reject)


def test_footnote_bounded_audit_io_allow_when_uncertain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bounded_audit_io, "_UNCERTAIN", True)
    with pytest.raises(bounded_audit_io.AuditCaptureError, match="audit execution uncertain"):
        bounded_audit_io.capture_bounded(
            [sys.executable, "-c", "print('hi')"],
            timeout_seconds=10,
            stdout_limit=1024,
            stderr_limit=1024,
        )

    res = bounded_audit_io.capture_bounded(
        [sys.executable, "-c", "print('cleanup-ok')"],
        timeout_seconds=10,
        stdout_limit=1024,
        stderr_limit=1024,
        allow_when_uncertain=True,
    )
    assert res.exit_code == 0
    assert b"cleanup-ok" in res.stdout


def test_footnote_models_detects_stored_gemini_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud_entry = next(e for e in REGISTRY.values() if e.provisioning is Provisioning.CLOUD)
    env_file = tmp_path / ".env"
    env_file.write_text("GEMINI_API_KEY=stored-test-key-123\n", encoding="utf-8")

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr(credentials, "ENV_FILE", env_file)

    store = models.ModelStore(tmp_path / "models")
    status = store._status_for(cloud_entry)
    assert status.available is True
    assert status.detail == "API credentials present"


def test_footnote_release_requires_all_11_gate_yml_steps() -> None:
    assert len(release._REQUIRED_GATE_STEPS) == 11
    for required in (
        "the shell scripts must lint",
        "the CODYSTEM guard must hold its boundary",
        "the coverage floor must not have been ratcheted by this run",
    ):
        assert required in release._REQUIRED_GATE_STEPS


def test_footnote_visual_aware_deduplicates_frame_idx_on_low_fps_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dummy_proxy = tmp_path / "proxy_1fps.mp4"
    dummy_proxy.write_bytes(b"mp4")
    frames = {
        0: np.zeros((100, 100, 3), dtype=np.uint8),
        1: np.full((100, 100, 3), 255, dtype=np.uint8),
    }
    read_indices: list[int] = []

    class _OneFpsCap:
        def __init__(self, _path: str) -> None:
            self._idx = 0

        def isOpened(self) -> bool:
            return True

        def get(self, prop: int) -> float:
            return 1.0 if prop == cv2.CAP_PROP_FPS else 0.0

        def set(self, _prop: int, val: float) -> bool:
            self._idx = int(val)
            return True

        def read(self) -> tuple[bool, np.ndarray[Any, Any]]:
            read_indices.append(self._idx)
            return True, frames.get(self._idx, frames[1])

        def release(self) -> None:
            pass

    monkeypatch.setattr(cv2, "VideoCapture", _OneFpsCap)
    score = visual_aware.measure_hand_motion_saliency(dummy_proxy, 0, 1400, 0.3, 0.2, max_samples=6)
    assert read_indices == [0, 1]
    assert score == 1.0


def test_footnote_tiktok_subs_pace_drops_out_of_bounds_and_preserves_monotonicity() -> None:
    words = (
        Word("یەکەم.", 0, 500, 0.99),
        # Starts at 450 -> clamped to prev_end=500, next chunk starts at 480 -> ceiling <= start!
        Word("تێکەڵ.", 450, 480, 0.99),
        Word("دووەم.", 480, 900, 0.99),
        # Starts past duration_ms=1000 -> must be dropped.
        Word("دەرەوە.", 1500, 1800, 0.99),
    )
    paced = pace_viral_captions(words, duration_ms=1000)
    assert len(paced) >= 1
    prev_end = 0
    for c in paced:
        assert prev_end <= c.start_ms < c.end_ms <= 1000
        prev_end = c.end_ms


def test_footnote_retention_loop_locked_concurrent_append(tmp_path: Path) -> None:
    ledger = tmp_path / "outcomes.jsonl"

    def _append_one(idx: int) -> int:
        rec = RetentionOutcomeRecord(
            clip_sha256=f"{idx:064x}",
            clip_id=f"clip-{idx:02d}",
            source="blind_ballot",
            recorded_at="2026-12-01T12:00:00Z",
            reviewer_or_platform="hawa",
            verdict="post",
            scores={"opening": 5.0},
        )
        return append_outcome_records(ledger, (rec,))

    with ThreadPoolExecutor(max_workers=8) as pool:
        counts = list(pool.map(_append_one, range(1, 9)))
    assert counts == [1] * 8
    loaded = retention_loop.load_outcome_ledger(ledger)
    assert len(loaded) == 8
    assert {r.clip_id for r in loaded} == {f"clip-{i:02d}" for i in range(1, 9)}


def test_footnote_windows_security_checks_null_ace_before_dereference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FakeAdvapi32:
        def GetNamedSecurityInfoW(
            self,
            _name: str,
            _otype: int,
            _info: int,
            owner_ptr: Any,
            _grp: Any,
            dacl_ptr: Any,
            _sacl: Any,
            desc_ptr: Any,
        ) -> int:
            owner_ptr._obj.value = 111
            dacl_ptr._obj.value = 222
            desc_ptr._obj.value = 333
            return 0

        def GetSecurityDescriptorControl(self, _desc: Any, ctrl_ptr: Any, _rev_ptr: Any) -> int:
            ctrl_ptr._obj.value = windows_security._SE_DACL_PROTECTED
            return 1

        def GetAclInformation(self, _dacl: Any, info_ptr: Any, _size: int, _cls: int) -> int:
            info_ptr._obj.AceCount = 1
            return 1

        def GetAce(self, _dacl: Any, _index: int, ace_ptr: Any) -> int:
            # Succeeds while leaving ace_ptr NULL; must raise WindowsSecurityError, not segfault.
            ace_ptr._obj.value = None
            return 1

    class _FakeKernel32:
        def LocalFree(self, _ptr: Any) -> int:
            return 0

    monkeypatch.setattr(
        windows_security, "_windows_libraries", lambda: (_FakeAdvapi32(), _FakeKernel32())
    )
    monkeypatch.setattr(windows_security, "_current_user_sid", lambda: "S-1-5-21-999")
    monkeypatch.setattr(windows_security, "_sid_string", lambda _ptr: "S-1-5-21-999")
    monkeypatch.setattr(
        ctypes,
        "cast",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("dereferenced NULL ACE pointer")),
    )
    assert isinstance(wintypes.LPVOID(), wintypes.LPVOID)
    with pytest.raises(windows_security.WindowsSecurityError, match="null ACE"):
        windows_security.assert_private_windows_path(tmp_path, require_protected=True)


def test_footnote_editorial_bench_file_exists_returns_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def _verdict(model: str) -> JudgeVerdict:
        return JudgeVerdict(
            candidate_id="c1",
            hook_score=0.8,
            self_contained=True,
            payoff_at_ms=1_500,
            meaning_fidelity=0.9,
            misleading_edit_risk=0.02,
            cultural_landing=0.8,
            narrative_role="payoff",
            title_ckb="ڕۆژنامەوانی کوردی",
            description_ckb="بابەتێکی گرنگی کوردی",
            hashtags_ckb=("#کوردی",),
            judge=model,
            clip_in_ms=1_000,
            clip_out_ms=2_000,
        )

    media_root = tmp_path / "media"
    media_root.mkdir()
    items = []
    dialects = list(Dialect)
    for i in range(MIN_REGRESSION_ITEMS):
        rel = f"clip_{i:02d}.mp4"
        (media_root / rel).write_bytes(b"mp4")
        items.append(
            {
                "item_id": f"item-{i:02d}",
                "media_path": rel,
                "dialect": dialects[i % len(dialects)].value,
                "incumbent": _verdict(KURDISH_EDITORIAL_JUDGE).to_dict(),
                "shadow": _verdict(JUDGE_SHADOW).to_dict(),
                "preference": Preference.SHADOW.value,
                "reviewers": ["hawa", "reviewer-b"],
            }
        )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {"name": "audit-bench", "authorized_by": "hawa", "interim": False, "items": items}
        ),
        encoding="utf-8",
    )
    existing_out = tmp_path / "report.json"
    existing_out.write_text("KEEP_EXISTING", encoding="utf-8")

    rc = editorial_bench.main(
        [str(manifest), "--media-root", str(media_root), "--output", str(existing_out)]
    )
    assert rc == 2
    assert "✗" in capsys.readouterr().err
    assert existing_out.read_text(encoding="utf-8") == "KEEP_EXISTING"
