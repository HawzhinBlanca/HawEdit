"""Regression tests for all 20 Round-5 Ponytail audit fixes (D-408)."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import types
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from hawedit import (
    _acceptance_common,
    asr,
    atomic_fs,
    captions,
    gemini,
    native_process,
    omni_assets,
    path_a,
    pipeline,
    promotion,
    proposals,
    reframe,
    release_approval,
    render,
    render_critic,
    resolve,
    screener,
    studio_attempts,
    studio_billing,
    studio_runtime,
    studio_ui,
    visual_pipeline,
    web,
)
from hawedit.assembly import AssemblySpan
from hawedit.boundary import Boundary
from hawedit.clip import Clip, ClipTranscript, DiscoveryPath
from hawedit.discovery import MergedCandidate
from hawedit.events import RunEvent, RunState
from hawedit.gemini import GeminiUnavailable, Governance
from hawedit.judge import JudgeDecision, JudgeVerdict
from hawedit.sentences import Sentence
from hawedit.shot_plan import ProtectedContentRegion, ProtectedRegionKind
from hawedit.studio_private import StudioStorageError
from hawedit.studio_submissions import SubmissionStore
from hawedit.transcripts import AsrProvenance, NormalizedTranscript, Word
from hawedit.v8 import _card_wire, _llm_http, asd, compiler, delivery_pack, director, story_editor
from hawedit.v8.compiler import SubtitleArtifact
from hawedit.v8.schema import DirectorScript, VisualInterrupt

# ---------------------------------------------------------------------------
# #1 — Screener confidentiality, model_id validation, Jev SSRF, BilledCall
# ---------------------------------------------------------------------------


def test_r5_01_screener_governance_validation_and_billing() -> None:
    confidential = Governance(confidential=True)
    with pytest.raises(GeminiUnavailable, match="confidential"):
        screener.GeminiFlashScreener(api_key="k", governance=confidential)
    with pytest.raises(GeminiUnavailable, match="confidential"):
        screener.JevScreener(api_key="k", governance=confidential)
    with pytest.raises(ValueError, match="Invalid Gemini screener model_id"):
        screener.GeminiFlashScreener(api_key="k", model_id="../evil/path")
    with pytest.raises(ValueError, match="https://api.typesafe.ai"):
        screener.JevScreener(api_key="k", api_url="http://169.254.169.254/latest/meta-data")
    with pytest.raises(ValueError, match="https://api.typesafe.ai"):
        screener.JevScreener(api_key="k", api_url="https://evil.example/v1/systemone")
    with pytest.raises(ValueError, match="https://api.typesafe.ai"):
        screener.JevScreener(api_key="k", api_url="https://api.typesafe.ai:8443/v1/systemone")

    def _fake_transport(_req: urllib.request.Request) -> bytes:
        body = {
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "candidates": [
                                            {
                                                "candidate_id": "cand-1",
                                                "hook_score": 0.9,
                                                "payoff_score": 0.85,
                                                "is_self_contained": True,
                                                "misleading_risk": 0.05,
                                            }
                                        ]
                                    }
                                )
                            }
                        ]
                    },
                }
            ],
            "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 120},
        }
        return json.dumps(body).encode("utf-8")

    sc = screener.GeminiFlashScreener(
        api_key="test-key",
        model_id="gemini-2.5-flash",
        governance=Governance(confidential=False),
        transport=_fake_transport,
    )
    cand = MergedCandidate(
        candidate_id="cand-1",
        media_id="m1",
        in_ms=0,
        out_ms=35_000,
        discovery_path=DiscoveryPath.VERBAL,
        sources=("path_a",),
    )
    res = sc.screen([(cand, "سڵاو هاوڕێیان")], top_k=1)
    assert len(res) == 1
    assert sc.last_billed_call is not None
    assert sc.last_billed_call.tokens == 500
    assert sc.last_billed_call.stage == "screener"


def test_r5_01_cli_screener_refuses_confidential(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    video = tmp_path / "source.mp4"
    video.write_bytes(b"fake")
    rc = pipeline.main(
        [
            str(video),
            "--work-dir",
            str(tmp_path / "work"),
            "--auto-select",
            "--omni-asr",
            "--vertex-project",
            "demo-proj",
            "--confidential",
            "--zdr-confirmed-by",
            "qa@example.com",
            "--screener",
            "gemini-flash",
        ]
    )
    assert rc != 0
    assert "confidential" in capsys.readouterr().err.lower()

    # run_pipeline refuses confidential discover + screener BEFORE Stage 0 ingest probes `video`.
    conf_disc = path_a.PathADiscovery(api_key="k", k=1, governance=Governance(confidential=True))
    with pytest.raises(GeminiUnavailable, match="confidential"):
        pipeline.run_pipeline(
            video,
            tmp_path / "work2",
            discover=conf_disc.discover,
            screener="gemini-flash",
        )
    # screener="none" (CLI default) MUST NOT fail confidential governance check; it proceeds past
    # the guard and returns a PipelineRun (Stage 0 skips/fails on fake bytes, not GeminiUnavailable)
    res_none = pipeline.run_pipeline(
        video,
        tmp_path / "work3",
        discover=conf_disc.discover,
        screener="none",
    )
    assert isinstance(res_none, pipeline.PipelineRun)


# ---------------------------------------------------------------------------
# #2 — Release workflow per-attempt artifact names + gh run rerun command
# ---------------------------------------------------------------------------


def test_r5_02_release_workflow_attempt_suffix_and_rerun_command() -> None:
    workflow_text = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "release.yml"
    ).read_text(encoding="utf-8")
    build_name = (
        "hawedit-release-build-${{ github.event.workflow_run.head_sha }}-${{ github.run_attempt }}"
    )
    rel_name = "hawedit-release-${{ github.event.workflow_run.head_sha }}-${{ github.run_attempt }}"
    assert workflow_text.count(build_name) == 3
    assert workflow_text.count(rel_name) == 2

    cmds = release_approval._commands("a" * 40, "0.1.0", "v0.1.0", 987654)
    assert any("git push origin refs/tags/v0.1.0" in c for c in cmds)
    assert any("gh run rerun 987654" in c for c in cmds)


# ---------------------------------------------------------------------------
# #3 — Non-monotonic / wide-gap multi-span per-span inputs & clustered WAV
# ---------------------------------------------------------------------------


def test_r5_03_per_span_inputs_used_for_non_monotonic_and_wide_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "long_pod.mp4"
    source.write_bytes(b"mp4")
    # Non-monotonic (span 2 precedes span 1) AND wide gap (> 120s).
    s0 = Sentence(words=(Word("سڵاو", 2_400_000, 2_412_000, 0.95),), complete=True)
    s1 = Sentence(words=(Word("جیهان", 30_000, 45_000, 0.95),), complete=True)
    spans = (
        AssemblySpan(
            span_index=0,
            source_in_ms=2_400_000,
            source_out_ms=2_412_000,
            duration_ms=12_000,
            sentences=(s0,),
            role="cold_open",
        ),
        AssemblySpan(
            span_index=1,
            source_in_ms=30_000,
            source_out_ms=45_000,
            duration_ms=15_000,
            sentences=(s1,),
            role="body",
        ),
    )
    captured_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        captured_cmds.append(cmd)
        stderr = (
            b'{"input_i": "-18.0", "input_tp": "-2.0", "input_lra": "6.0", '
            b'"input_thresh": "-28.0", "target_offset": "0.0"}'
        )
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=stderr)

    monkeypatch.setattr(subprocess, "run", _fake_run)
    stats = render.measure_audio_loudness(
        source,
        in_ms=0,
        duration_ms=27_000,
        binary=Path("ffmpeg"),
        assembly_spans=spans,
    )
    assert stats.input_i == -18.0
    assert len(captured_cmds) == 1
    cmd = captured_cmds[0]
    assert cmd.count("-i") == 2
    assert cmd.count("-ss") == 2

    # Same per-span path in v8.asd.detect_exact_assembled_cuts_ms.
    asd_cmds: list[list[str]] = []

    def _fake_asd_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        asd_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_asd_run)
    cuts = asd.detect_exact_assembled_cuts_ms(
        source,
        [(2_400_000, 2_412_000), (30_000, 45_000)],
        ffmpeg=Path("ffmpeg"),
    )
    assert cuts == ()
    assert len(asd_cmds) == 1
    assert asd_cmds[0].count("-i") == 2


# ---------------------------------------------------------------------------
# #4 — Stage 6 multi-span avoidance remap
# ---------------------------------------------------------------------------


def test_r5_04_caption_avoidance_remaps_multi_span_assembly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "pod.mp4"
    source.write_bytes(b"mp4")
    s0 = Sentence(words=(Word("سڵاو", 100_000, 110_000, 0.95),), complete=True)
    s1 = Sentence(words=(Word("جیهان", 200_000, 215_000, 0.95),), complete=True)
    spans = (
        AssemblySpan(
            span_index=0,
            source_in_ms=100_000,
            source_out_ms=110_000,
            duration_ms=10_000,
            sentences=(s0,),
            role="cold_open",
        ),
        AssemblySpan(
            span_index=1,
            source_in_ms=200_000,
            source_out_ms=215_000,
            duration_ms=15_000,
            sentences=(s1,),
            role="body",
        ),
    )
    seen_ranges: list[tuple[int, int]] = []

    def _fake_detect(
        _source: Path,
        start_ms: int,
        end_ms: int,
        **_kwargs: Any,
    ) -> list[ProtectedContentRegion]:
        seen_ranges.append((start_ms, end_ms))
        return [
            ProtectedContentRegion(
                region_id=f"r-{start_ms}",
                kind=ProtectedRegionKind.SOURCE_ON_SCREEN_TEXT,
                box=(0.0, 0.60, 1.0, 0.95),
                start_ms=start_ms + 1_000,
                end_ms=start_ms + 3_000,
            )
        ]

    monkeypatch.setattr(pipeline, "detect_protected_visual_regions", _fake_detect)
    clip = Clip(
        clip_id="c1",
        media_id="m1",
        media_sha256="a" * 64,
        in_ms=0,
        out_ms=25_000,
        discovery_path=DiscoveryPath.VERBAL,
        boundary=Boundary(
            anchor_in_ms=0,
            anchor_out_ms=25_000,
            final_in_ms=0,
            final_out_ms=25_000,
            in_extended_by=None,
            out_extended_by=None,
            sentence_complete=True,
        ),
        transcript=ClipTranscript(
            raw_ckb="",
            norm_ckb="",
            en_aux=None,
            words=(),
            asr=AsrProvenance(canonical="omniASR_LLM_7B_v2"),
        ),
    )
    intervals = pipeline._resolve_caption_avoidance_intervals(
        source,
        clip,
        (
            Sentence(words=(Word("سڵاو", 1_000, 3_000, 0.95),), complete=True),
            Sentence(words=(Word("جیهان", 11_000, 13_000, 0.95),), complete=True),
        ),
        silence_plan=None,
        source_dimensions=(1920, 1080),
        focus_points=(),
        per_shot_boxes=(),
        face_center_y=None,
        face_height=None,
        max_words_per_event=None,
        ffmpeg=None,
        assembly_spans=spans,
    )
    assert seen_ranges == [(100_000, 110_000), (200_000, 215_000)]
    assert intervals
    assert any(0 <= s < e <= 10_000 for s, e, _y1, _y2 in intervals)
    assert any(10_000 <= s < e <= 25_000 for s, e, _y1, _y2 in intervals)

    # Verify _excited_caption_intervals_ms returns source-clock intervals (so multi-span remap
    # must NOT double-add sp.source_in_ms).
    from hawedit.audio_signals import SentenceAudioMetrics

    s_excited = Sentence(words=(Word("گرنگ", 102_000, 105_000, 0.95),), complete=True)
    metrics = (
        SentenceAudioMetrics(
            sentence_index=0,
            rms_db=-10.0,
            rms_z=2.5,
            peak_burst_count=3,
            speech_rate_wps=3.0,
            pause_before_ms=200,
            excitement_score=0.95,
            tags=("excited",),
        ),
    )
    sp_raw = pipeline._excited_caption_intervals_ms(
        (s_excited,),
        metrics,
        clip_in_ms=100_000,
        clip_out_ms=110_000,
        silence_plan=None,
        selected_sentences=(s_excited,),
        audio_path=None,
        payoff_at_ms=None,
    )
    assert sp_raw == ((102_000, 105_000),)


# ---------------------------------------------------------------------------
# #5 — Studio UI Pro Preset + /api/repurpose semantic-multicut + offline guard
# ---------------------------------------------------------------------------


def test_r5_05_offline_semantic_multicut_rejected_and_pro_preset_guarded() -> None:
    token = "client_token_1234567890"
    source_id = "a" * 32
    with pytest.raises(ValueError, match="semantic-multicut"):
        web._parse_v8_repurpose_payload(
            {
                "schema": 1,
                "source_id": source_id,
                "client_token": token,
                "director": "offline",
                "story_mode": "semantic-multicut",
            }
        )

    _sid, _tok, opts = web._parse_v8_repurpose_payload(
        {
            "schema": 1,
            "source_id": source_id,
            "client_token": token,
            "director": "gemini",
            "cloud_consent_token": token,
            "story_mode": "semantic-multicut",
        }
    )
    assert opts["story_mode"] == "semantic-multicut"

    html = studio_ui.DASHBOARD_HTML
    assert "else if ($('optDirector').value === 'gemini')" in html
    assert "$('optStoryMode').value = 'auto';" in html


# ---------------------------------------------------------------------------
# #6 — POSIX exclusive_file_lock honors timeout_s via LOCK_NB retry loop
# ---------------------------------------------------------------------------


def test_r5_06_posix_exclusive_file_lock_retries_and_times_out(tmp_path: Path) -> None:
    lock_path = tmp_path / "test.lock"
    calls: list[int] = []

    class _FakeFcntl:
        LOCK_EX = 2
        LOCK_SH = 1
        LOCK_NB = 4
        LOCK_UN = 8

        def flock(self, _fd: int, op: int) -> None:
            calls.append(op)
            if op & self.LOCK_NB:
                raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")

    fake_fcntl = _FakeFcntl()
    with (
        pytest.raises(TimeoutError, match="timed out"),
        atomic_fs.exclusive_file_lock(
            lock_path,
            label="test lock",
            error_cls=TimeoutError,
            timeout_s=0.02,
            retry_s=0.005,
            windows_host=False,
            import_module=lambda name: fake_fcntl if name == "fcntl" else __import__(name),
            sleep=lambda _dt: None,
        ),
    ):
        pass

    assert calls and all(op == (_FakeFcntl.LOCK_EX | _FakeFcntl.LOCK_NB) for op in calls)


# ---------------------------------------------------------------------------
# #7 — NativeJob._retain_members tolerates short-lived child exit
# ---------------------------------------------------------------------------


def test_r5_07_native_job_tolerates_exited_child_without_poisoning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if os.name != "nt":
        pytest.skip("Windows Job Object specific")
    job = native_process.NativeJob.__new__(native_process.NativeJob)
    job._pid = 111
    job._job = 1234
    job._observed = {}

    class _FakeKernel:
        def OpenProcess(self, _access: int, _inherit: bool, _pid: int) -> int:
            return 0

    job._k = _FakeKernel()
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 87)

    member_calls = iter([(999999,), ()])
    monkeypatch.setattr(job, "members", lambda: next(member_calls))

    job._retain_members()
    assert 999999 not in job._observed


# ---------------------------------------------------------------------------
# #8 — Web TOCTOU filter drops concurrent newly-submitted jobs
# ---------------------------------------------------------------------------


def test_r5_08_web_status_rechecks_live_jobs_after_read_history() -> None:
    web_src = Path(web.__file__).read_text(encoding="utf-8")
    assert web_src.count("persisting_job_ids()") >= 3
    assert "live_after" in web_src or "post_live" in web_src or "refreshed_live" in web_src


# ---------------------------------------------------------------------------
# #9 — OwnedStudioRuntime.close() cleans queues on startup rollback
# ---------------------------------------------------------------------------


def test_r5_09_owned_studio_runtime_close_cleans_queues_when_instance_none() -> None:
    rt = studio_runtime.OwnedStudioRuntime.__new__(studio_runtime.OwnedStudioRuntime)
    rt._state = "starting"
    rt._owner_thread = threading.get_ident()
    rt._activation = threading.Event()
    rt._owned_engine = None
    rt._instance = None
    rt._lease = None
    queue_obj = object()
    rt._queues = {"q-startup": queue_obj}
    rt._functions = {}
    rt._baseline_functions = {}

    class _FakeRegistry:
        def __init__(self) -> None:
            self.queue_info_map: dict[str, Any] = {"q-startup": queue_obj, "other": object()}
            self.workflow_info_map: dict[str, Any] = {}
            self.function_type_map: dict[str, Any] = {}
            self.dbos: Any = None

    reg = _FakeRegistry()
    rt._registry = reg
    rt.close()
    assert rt._state == "closed"
    assert "q-startup" not in reg.queue_info_map
    assert "other" in reg.queue_info_map
    assert not rt._queues


# ---------------------------------------------------------------------------
# #10 — Gemini extract_response_text rejects non-STOP / thoughts + strict Judge
# ---------------------------------------------------------------------------


def test_r5_10_gemini_extract_response_text_and_judge_strict_types() -> None:
    truncated = json.dumps(
        {
            "candidates": [
                {
                    "finishReason": "MAX_TOKENS",
                    "content": {"parts": [{"text": '{"score": 8'}]},
                }
            ]
        }
    )
    with pytest.raises(ValueError, match="finishReason"):
        gemini.extract_response_text(truncated)

    thought_only = json.dumps(
        {
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {"parts": [{"thought": True, "text": "thinking..."}]},
                }
            ]
        }
    )
    with pytest.raises(ValueError, match="no non-thought text"):
        gemini.extract_response_text(thought_only)

    multi_part = json.dumps(
        {
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {
                        "parts": [
                            {"thought": True, "text": "internal"},
                            {"text": '{"a": '},
                            {"text": "1}"},
                        ]
                    },
                }
            ]
        }
    )
    assert gemini.extract_response_text(multi_part) == '{"a": 1}'

    valid: dict[str, Any] = {
        "candidate_id": "cand-1",
        "hook_score": 0.85,
        "self_contained": True,
        "payoff_at_ms": 15_000,
        "meaning_fidelity": 0.9,
        "misleading_edit_risk": 0.05,
        "cultural_landing": 0.85,
        "narrative_role": "payoff",
        "title_ckb": "ناونیشانی باش",
        "description_ckb": "وەسفی تەواوی ڤیدیۆکە.",
        "hashtags_ckb": ["#کوردی", "#پۆدکاست"],
        "judge": "gemini-4-carbon",
        "clip_in_ms": 0,
        "clip_out_ms": 20_000,
        "hook_type": "question",
        "payoff_strength": 0.8,
        "ends_on_a_beat": True,
        "reason_ckb": "باشە",
    }
    assert JudgeVerdict.from_dict(valid).reason_ckb == "باشە"

    for field, bad_val in (
        ("payoff_strength", True),
        ("reason_ckb", ["not", "a", "string"]),
        ("reason_ckb", 123),
        ("hook_type", ["question"]),
    ):
        bad = {**valid, field: bad_val}
        with pytest.raises(ValueError):
            JudgeVerdict.from_dict(bad)


# ---------------------------------------------------------------------------
# #11 — PathADiscovery validates min_votes <= k, early-stops, atomic cache
# ---------------------------------------------------------------------------


def test_r5_11_path_a_min_votes_validation_and_early_stop(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="min_votes"):
        path_a.PathADiscovery(api_key="k", k=2, min_votes=3)
    with pytest.raises(ValueError, match="min_votes"):
        path_a.PathADiscovery(api_key="k", k=3, min_votes=0)

    single = path_a.PathADiscovery(api_key="k", k=1)
    assert single.min_votes == 1

    gen_calls = 0

    def _always_unusable(
        url: str, _payload: bytes | None, _headers: Mapping[str, str]
    ) -> tuple[int, str]:
        nonlocal gen_calls
        if "countTokens" in url:
            return 200, '{"totalTokens": 50}'
        gen_calls += 1
        return 200, json.dumps(
            {
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {"parts": [{"text": "not-json"}]},
                    }
                ]
            }
        )

    disc = path_a.PathADiscovery(
        api_key="k",
        k=4,
        min_votes=3,
        max_attempts=1,
        sleep=lambda _s: None,
        transport=_always_unusable,
        cache_dir=tmp_path / "cache",
    )
    words = (Word("سڵاو", 0, 500, 0.95), Word("جیهان", 500, 30_000, 0.95))
    sentences = [Sentence(words=words, complete=True)]
    transcript = NormalizedTranscript(
        media_id="m1",
        text_ckb="سڵاو جیهان",
        source_sha256="a" * 64,
        words=words,
    )
    with pytest.raises(gemini.JudgeUnusable):
        disc.discover(transcript, sentences=sentences)
    assert gen_calls == 2


# ---------------------------------------------------------------------------
# #12 — ASR OOM halving splits short grouped segments with >= 2 sub_segments
# ---------------------------------------------------------------------------


def test_r5_12_asr_oom_halves_splits_short_grouped_segments(tmp_path: Path) -> None:
    import wave

    wav_path = tmp_path / "grouped.wav"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16_000)
        # 10.5 seconds of 16 kHz mono PCM16 (<= 20_000 ms!).
        wf.writeframes(b"\x00\x01" * (16_000 * 11))

    grouped = asr._PreparedSpeechSegment(
        path=wav_path,
        start_ms=0,
        end_ms=10_500,
        sub_segments=((0, 5_000), (5_500, 10_500)),
    )
    halves = asr._cut_pcm_oom_halves(grouped)
    assert len(halves) == 2
    assert halves[0].end_ms == 5_000
    assert halves[1].start_ms == 5_500


# ---------------------------------------------------------------------------
# #13 — YuNet face box clamping + isdecimal() on superscripts
# ---------------------------------------------------------------------------


def test_r5_13_yunet_clamping_and_isdecimal_superscripts() -> None:
    class _FakeYuNet:
        def setInputSize(self, _size: tuple[int, int]) -> None:
            pass

        def detect(self, _frame: Any) -> tuple[int, list[list[float]]]:
            return 1, [[-20.0, -10.0, 100.0, 80.0, 0.9], [2000.0, 2000.0, 50.0, 50.0, 0.9]]

    boxes = reframe._detect_yunet_faces(
        _FakeYuNet(), frame=object(), width=640, height=360, strict=True
    )
    assert boxes == [(0, 0, 80, 70)]

    se_src = Path(story_editor.__file__).read_text(encoding="utf-8")
    dir_src = Path(director.__file__).read_text(encoding="utf-8")
    assert ".isdecimal()" in se_src
    assert ".isdecimal()" in dir_src
    assert ".isdigit()" not in dir_src
    assert "²".isdigit() and not "²".isdecimal()


# ---------------------------------------------------------------------------
# #14 — OTIO markers in source_range, Resolve clip_in_frame, post.txt card wire
# ---------------------------------------------------------------------------


def test_r5_14_otio_marker_origin_resolve_sibling_and_card_wire_post(tmp_path: Path) -> None:
    assert (
        _card_wire.format_card_for_post("LIST: خاڵەکان | یەکەم ;; دووەم")
        == "خاڵەکان — یەکەم • دووەم"
    )
    assert _card_wire.format_card_for_post("VS: بەراورد | کۆن ;; نوێ") == "بەراورد — کۆن • نوێ"
    assert _card_wire.format_card_for_post("50% | زیادبوون") == "50% — زیادبوون"
    assert _card_wire.format_card_cue_label("LIST: سێ هەنگاو | أ ;; ب") == "✓ سێ هەنگاو"
    assert _card_wire.format_card_cue_label("VS: أ و ب | أ ;; ب") == "VS · أ و ب"

    script = DirectorScript(
        clip_id="r5-otio",
        hook_title_ckb="سەردێڕ",
        visual_interrupts=(
            VisualInterrupt(
                start_ms=2_000,
                end_ms=4_000,
                text_ckb="LIST: سەرەکی | یەکەم ;; دووەم",
                position="top",
            ),
        ),
    )
    v8_res = compiler.V8CompileResult(
        clip_id="r5-otio",
        output_mp4=tmp_path / "out.mp4",
        script=script,
        script_path=tmp_path / "script.json",
        repaired_words=(),
        camera_filter="",
        camera_jump_cuts_ms=(),
        subtitles=SubtitleArtifact(engine="libass", ass_path=tmp_path / "subs.ass"),
        locked_crops=(),
        critique=None,
        critique_revisions=0,
        director_backend="offline",
        sub_engine="libass",
    )
    otio_doc = delivery_pack.build_v8_otio_timeline(
        v8_res,
        source_mp4=tmp_path / "src.mp4",
        clip_in_ms=60_000,
        clip_out_ms=70_000,
        fps=25.0,
        media_id="m1",
        hook_title_ckb="سەردێڕ",
        duration_ms=10_000,
    )
    video_clip = otio_doc["tracks"]["children"][0]["children"][0]
    markers = video_clip["markers"]
    assert any(m["marked_range"]["start_time"]["value"] == 1550 for m in markers)
    assert all("LIST:" not in m["name"] and ";;" not in m["name"] for m in markers)

    (tmp_path / "00_unrelated.json").write_text("{}", encoding="utf-8")
    edl = tmp_path / "my_clip.edl"
    edl.write_text("", encoding="utf-8")
    sibling = tmp_path / "my_clip.json"
    sibling.write_text("{}", encoding="utf-8")
    assert resolve._find_bundle_file(edl, "json") == sibling.resolve()


# ---------------------------------------------------------------------------
# #15 — omni_assets atomic noreplace + read-only 0o444 cleanup on failure
# ---------------------------------------------------------------------------


def test_r5_15_omni_assets_cleans_readonly_staging_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging = tmp_path / ".tmp-asset"
    staging.mkdir()
    ro_file = staging / "weights.bin"
    ro_file.write_bytes(b"1234")
    os.chmod(ro_file, stat.S_IREAD)
    atomic_fs.rmtree_readonly_safe(staging)
    assert not staging.exists()

    payload = b"1234"
    asset = omni_assets.OmniAsset(
        name="test weights",
        url="https://example.invalid/weights.bin",
        filename="weights.bin",
        size=len(payload),
        sha256=hashlib.sha256(payload).hexdigest(),
    )
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()

    class _FakeResponse:
        status = 200
        headers: Mapping[str, str] = {"Content-Length": str(len(payload))}

        def __init__(self) -> None:
            self._sent = False

        def __enter__(self) -> _FakeResponse:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def geturl(self) -> str:
            return asset.url

        def read(self, _size: int = -1) -> bytes:
            if self._sent:
                return b""
            self._sent = True
            return payload

    staged_dirs: list[Path] = []
    rmtree_calls: list[Path] = []
    real_rmtree = atomic_fs.rmtree_readonly_safe

    def _fail_publish(src: Path, _dst: Path) -> None:
        staged_dirs.append(src)
        staged_file = src / asset.filename
        assert staged_file.is_file()
        assert not (os.stat(staged_file).st_mode & stat.S_IWRITE)
        raise FileExistsError("simulated concurrent publish race")

    def _spy_rmtree(path: Path, *, ignore_errors: bool = False) -> None:
        rmtree_calls.append(path)
        real_rmtree(path, ignore_errors=ignore_errors)

    monkeypatch.setattr(omni_assets, "rename_directory_noreplace", _fail_publish)
    monkeypatch.setattr(atomic_fs, "rmtree_readonly_safe", _spy_rmtree)

    with pytest.raises(omni_assets.OmniAssetError):
        omni_assets._download_one(
            asset,
            cache_dir,
            opener=lambda _req, _timeout: _FakeResponse(),
            progress=False,
        )

    assert len(staged_dirs) == 1
    assert rmtree_calls == staged_dirs
    assert not staged_dirs[0].exists()
    assert list(cache_dir.iterdir()) == []

    omni_src = Path(omni_assets.__file__).read_text(encoding="utf-8")
    assert "rename_directory_noreplace" in omni_src
    assert "rmtree_readonly_safe" in omni_src
    atomic_src = Path(atomic_fs.__file__).read_text(encoding="utf-8")
    assert "stat.S_IWRITE | stat.S_IREAD" in atomic_src


# ---------------------------------------------------------------------------
# #16 — render_critic releases VideoCapture on error + proposals catches RenderError
# ---------------------------------------------------------------------------


def test_r5_16_render_critic_releases_capture_and_proposals_shared_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    released = False

    class _BoomCapture:
        def __init__(self, _path: str) -> None:
            pass

        def isOpened(self) -> bool:
            return True

        def get(self, _prop: int) -> float:
            raise RuntimeError("boom inside capture")

        def release(self) -> None:
            nonlocal released
            released = True

    fake_cv2 = types.ModuleType("cv2")
    fake_cv2.VideoCapture = _BoomCapture  # type: ignore[attr-defined]
    fake_cv2.CAP_PROP_FRAME_COUNT = 7  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "cv2", fake_cv2)

    video = tmp_path / "clip.mp4"
    video.write_bytes(b"mp4")
    seq = render_critic.RenderedSequenceContext(
        render_path=video,
        duration_ms=5_000,
        source_video_path=video,
        has_source_context=True,
    )
    ok, _note = render_critic._observe_source_context(seq)
    assert not ok
    assert released

    prop_src = Path(proposals.__file__).read_text(encoding="utf-8")
    assert "def _render_approved_revision(" in prop_src
    assert "RenderError" in prop_src


# ---------------------------------------------------------------------------
# #17 — asr.adapter_fingerprint caches > 1 MiB bundle & invalidates on change
# ---------------------------------------------------------------------------


def test_r5_17_asr_adapter_fingerprint_caches_large_bundle_and_detects_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = tmp_path / "lora"
    adapter.mkdir()
    (adapter / "adapter_config.json").write_text('{"r": 8}', encoding="utf-8")
    (adapter / "tokenizer.model").write_bytes(b"tok-bytes")
    weights = adapter / "adapter_model.safetensors"
    weights.write_bytes(b"\x01" * 1_100_000)

    asr._ADAPTER_FINGERPRINTS.clear()
    fp1 = asr.adapter_fingerprint(adapter)

    # Confirm second call hits the stat-keyed cache without opening the bundle again.
    def _forbid_bundle(_path: Path) -> Any:
        raise AssertionError("cache miss on unchanged >1 MiB adapter")

    monkeypatch.setattr(asr, "_open_adapter_bundle", _forbid_bundle)
    fp2 = asr.adapter_fingerprint(adapter)
    assert fp2 == fp1

    # Undo monkeypatch, mutate weights -> stat key changes -> fresh digest!
    monkeypatch.undo()
    weights.write_bytes(b"\x02" * 1_100_005)
    fp3 = asr.adapter_fingerprint(adapter)
    assert fp3 != fp1


# ---------------------------------------------------------------------------
# #18 — captions ffmpeg forwarding, single escape, prewarm_caption_widths, lock
# ---------------------------------------------------------------------------


def test_r5_18_captions_single_escape_prewarm_and_hyperframes_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # When measure_rendered_caption_width is monkeypatched, prewarm_caption_widths skips FFmpeg,
    # and wrap_caption_lines forwards the explicit ffmpeg path cleanly.
    seen_ffmpeg: list[Path | None] = []

    def _fake_measure(text: str, *, ffmpeg: Path | None = None, **_kwargs: Any) -> int:
        seen_ffmpeg.append(ffmpeg)
        return len(text) * 20

    def _forbid_ffmpeg(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("prewarm_caption_widths must not spawn FFmpeg when patched")

    monkeypatch.setattr(captions, "measure_rendered_caption_width", _fake_measure)
    monkeypatch.setattr(subprocess, "run", _forbid_ffmpeg)
    custom_ff = Path("/custom/ffmpeg")
    captions.prewarm_caption_widths(
        ["سڵاو", "کوردستان"], font_name="Vazirmatn", font_size=64, ffmpeg=custom_ff
    )
    captions.wrap_caption_lines(
        (Word("سڵاو", 0, 500, 0.95), Word("کوردستان", 500, 1_000, 0.95)),
        max_width_px=900,
        ffmpeg=custom_ff,
    )
    assert seen_ffmpeg == [custom_ff]

    cap_src = Path(captions.__file__).read_text(encoding="utf-8")
    assert "def prewarm_caption_widths(" in cap_src
    hf_src = (Path(captions.__file__).parent / "v8" / "hyperframes_subs.py").read_text(
        encoding="utf-8"
    )
    assert "hawedit-hyperframes.lock" in hf_src


# ---------------------------------------------------------------------------
# #19 — promotion.py locked tail-healing + AttemptStore fast untampered append
# ---------------------------------------------------------------------------


def test_r5_19_promotion_heals_torn_tail_and_attempt_store_catches_tamper(tmp_path: Path) -> None:
    ledger = tmp_path / "promotions.jsonl"
    ledger.write_text('{"schema": 1, "broken": ', encoding="utf-8")

    decision = JudgeDecision(
        incumbent="gemini-3-flash",
        challenger="gemini-4-carbon",
        switch=True,
        reasons=("all gates green",),
    )
    promotion.promote_judge(
        decision,
        approved_by="qa@example.com",
        ledger_path=ledger,
        confirm=lambda _prompt: True,
    )
    lines = [line for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["approved_by"] == "qa@example.com"

    import io

    from hawedit.studio_generation import GenerationRequest, ProducerSelection, prepare_generation
    from hawedit.studio_uploads import UploadStore
    from studio_test_storage import create_private_test_root

    private_root = create_private_test_root(tmp_path)
    media = Path(__file__).parent / "fixtures" / "kurdish-speech-3cuts.mp4"
    uploads = UploadStore(private_root / "uploads")
    raw_media = media.read_bytes()
    ticket = uploads.begin("episode.mp4", len(raw_media))
    src_obj = uploads.receive(ticket["upload_id"], io.BytesIO(raw_media), len(raw_media))
    req = GenerationRequest.from_payload(
        {
            "schema": 1,
            "source_id": src_obj["source_id"],
            "client_token": "r5-attempt-token-1234",
            "options": {},
        }
    )
    prepared = prepare_generation(
        req, uploads, private_root / "unused", ProducerSelection("gemini")
    )
    subs = SubmissionStore(private_root / "submissions.sqlite")
    job = subs.reserve(prepared, "b" * 64, "hawedit.studio.producer")
    store = studio_attempts.AttemptStore(private_root / "attempts.sqlite", subs)
    store.begin(job.job_id, "run-1")
    store.append(
        job.job_id,
        RunEvent(run_id="run-1", sequence=1, at_ms=100, stage="ingest", state=RunState.STARTED),
    )
    store.append(
        job.job_id,
        RunEvent(run_id="run-1", sequence=2, at_ms=200, stage="asr", state=RunState.STARTED),
    )

    with sqlite3.connect(private_root / "attempts.sqlite") as conn:
        conn.execute("UPDATE events SET event_json = '{corrupt' WHERE sequence = 1")
        conn.commit()
    with pytest.raises(StudioStorageError):
        store.append(
            job.job_id,
            RunEvent(run_id="run-1", sequence=3, at_ms=300, stage="render", state=RunState.STARTED),
        )

    # Tampering SQL attempts.state to 'failed' while record_json remains 'running' must still
    # be caught by begin() when starting a second job.
    req2 = GenerationRequest.from_payload(
        {
            "schema": 1,
            "source_id": src_obj["source_id"],
            "client_token": "r5-attempt-token-5678",
            "options": {},
        }
    )
    prepared2 = prepare_generation(
        req2, uploads, private_root / "unused", ProducerSelection("gemini")
    )
    job2 = subs.reserve(prepared2, "c" * 64, "hawedit.studio.producer")
    with sqlite3.connect(private_root / "attempts.sqlite") as conn:
        conn.execute("UPDATE attempts SET state = 'failed' WHERE job_id = ?", (job.job_id,))
        conn.commit()
    with pytest.raises(StudioStorageError):
        store.begin(job2.job_id, "run-2")


# ---------------------------------------------------------------------------
# #20 — Safe lean cleanup & deduplication verified
# ---------------------------------------------------------------------------


def test_r5_20_safe_lean_cleanup_and_shared_helpers() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    assert not (repo_root / "scripts" / "studio_research").exists()
    assert not (repo_root / "src" / "hawedit" / "episode_package.py").exists()
    assert not hasattr(studio_billing.GuardedGeminiTransport, "_pool_used")
    # Linux stack kept untouched per user decision.
    assert (repo_root / "src" / "hawedit" / "linux_bootstrap.py").is_file()
    assert (repo_root / "src" / "hawedit" / "linux_control.py").is_file()
    assert callable(_card_wire.parse_card_wire)
    assert callable(_llm_http.make_bytes_http_transport)
    assert callable(_llm_http.make_text_http_transport)
    assert callable(_acceptance_common.verify_openssh_signature)
    vp_src = Path(visual_pipeline.__file__).read_text(encoding="utf-8")
    assert "from hawedit.atomic_fs import" in vp_src
