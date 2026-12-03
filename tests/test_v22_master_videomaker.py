"""V22 Master Video Maker (D-401) verification tests across all 5 research pillars."""

from __future__ import annotations

import array
import hashlib
import json
import math
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import wave
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from hawedit.assembly import AssemblySpan
from hawedit.audio_signals import ReactionAudioSpan, detect_laughter_and_reaction_spans
from hawedit.boundary import BoundaryInputs, fuse_boundary
from hawedit.captions import build_ass
from hawedit.clip import Clip, ClipTranscript, DiscoveryPath, Editorial, Output, Provenance, Qc
from hawedit.ingest import SpeechSegment
from hawedit.judge import KURDISH_EDITORIAL_JUDGE
from hawedit.render import Encoder, ProvenanceViolation, render_clip
from hawedit.sentences import Sentence
from hawedit.silence import plan_silence_tightening
from hawedit.sound_design import _load_pcm_wav_mono_float, write_cinema_sfx_wav
from hawedit.transcripts import AsrProvenance, Word
from hawedit.v8.__main__ import (
    build_calibrate_parser,
    build_episode_parser,
    build_remux_subs_parser,
)
from hawedit.v8.__main__ import (
    main as v8_main,
)
from hawedit.v8.asd import ActiveSpeakerScore, FaceDetectionFrame
from hawedit.v8.broll import resolve_visual_cues_to_broll
from hawedit.v8.compiler import (
    DefaultV8SubtitleRenderer,
    LockedCropWindow,
    ReelQualityError,
    SubtitleArtifact,
    V8CompileConfig,
    V8CompileError,
    _prepare_real_timeline,
    _PreparedTimeline,
    _remap_reaction_spans_to_assembly_spans,
    _safe_social_zip_member,
    compile_v8_clip,
    parse_word_fix_specs,
    remux_v8_clip_subtitles,
)
from hawedit.v8.delivery_pack import ClientDeliveryPack, write_client_review_html
from hawedit.v8.editorial_polish import EditorialPolishError, polish_clip_editorial_ckb
from hawedit.v8.episode import V8EpisodeConfig, V8EpisodeError, compile_v8_episode
from hawedit.v8.omni_http_asr import (
    OmniHttpAsrError,
    _parse_aligned_words,
    _parse_segment_words,
    _resolve_endpoint_pairs,
    parse_asr_endpoint_spec,
    transcribe_episode_via_omni_http,
)
from hawedit.v8.retention_loop import (
    CALIBRATION_MAX_MULT,
    CALIBRATION_MIN_MULT,
    CALIBRATION_WEIGHT_KEYS,
    RetentionCalibrationProfile,
    RetentionLoopError,
    extract_manifest_features,
    fit_bounded_calibration_profile,
    ingest_blind_ballots,
    ingest_platform_metrics,
)
from hawedit.v8.schema import DirectorScript, WordRepair
from hawedit.v8.story_editor import (
    MultiCutStoryRecipe,
    VisualCue,
    WordSpan,
    _split_span_on_pcm_silences,
    compile_story_to_assembly_spans,
    format_episode_transcript_dom,
)
from hawedit.v8.tiktok_subs import pace_viral_captions
from hawedit.v8.visual_aware import (
    MIN_LOCAL_VLM_FREE_VRAM_MIB,
    ShotVisualProfile,
    VisualAwareError,
    VisualGroundings,
    apply_visual_groundings_to_profiles,
    run_local_video_awareness,
    select_local_vlm_device,
)


def _write_pcm16_wav(path: Path, samples: list[float], sample_rate: int = 16_000) -> Path:
    pcm = array.array("h", (int(max(-1.0, min(1.0, s)) * 32767.0) for s in samples))
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())
    return path


# ---------------------------------------------------------------------------
# Pillar 1: Dual-GPU v12_c750 + CTC-1B Viterbi Forced Alignment
# ---------------------------------------------------------------------------


def test_parse_asr_endpoint_spec_and_pair_resolution() -> None:
    p1 = parse_asr_endpoint_spec("http://127.0.0.1:8000|http://127.0.0.1:8003")
    assert p1.asr_url == "http://127.0.0.1:8000"
    assert p1.align_url == "http://127.0.0.1:8003"

    p2 = parse_asr_endpoint_spec("http://127.0.0.1:8001/")
    assert p2.asr_url == "http://127.0.0.1:8001"
    assert p2.align_url is None

    with pytest.raises(OmniHttpAsrError, match="align_url"):
        parse_asr_endpoint_spec("http://127.0.0.1:8000|")

    with pytest.raises(V8EpisodeError, match="align_urls count"):
        V8EpisodeConfig(
            asr_urls=("http://127.0.0.1:8000", "http://127.0.0.1:8001"),
            align_urls=("http://127.0.0.1:8003",),
        )


def test_omni_http_ctc_1b_alignment_with_same_gpu_mutual_exclusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "ep.mp4"
    src.write_bytes(b"fake-mp4")
    wav_path = tmp_path / "stage0" / "audio.wav"
    _write_pcm16_wav(wav_path, [0.05] * (16_000 * 6), sample_rate=16_000)

    # Four 10s speech segments spread across 45s -> 4 distinct ASR+align windows across 2 GPU pairs.
    monkeypatch.setattr("hawedit.v8.omni_http_asr.find_ffmpeg", lambda: Path("ffmpeg"))
    monkeypatch.setattr(
        "hawedit.v8.omni_http_asr.extract_audio",
        lambda _src, dst, **_kw: _write_pcm16_wav(dst, [0.05] * (16_000 * 46), sample_rate=16_000),
    )
    monkeypatch.setattr(
        "hawedit.v8.omni_http_asr.detect_speech",
        lambda *_a, **_kw: [
            SpeechSegment(0, 8_000),
            SpeechSegment(12_000, 20_000),
            SpeechSegment(24_000, 32_000),
            SpeechSegment(36_000, 44_000),
        ],
    )

    # Track active requests per physical GPU pair (8000+8003 = GPU0, 8001+8002 = GPU1).
    gpu_by_port = {":8000": 0, ":8003": 0, ":8001": 1, ":8002": 1}
    active = {0: 0, 1: 0}
    max_active = {0: 0, 1: 0}
    guard = threading.Lock()
    align_calls = 0

    def fake_transport(url: str, body: bytes | None, _headers: Any) -> tuple[int, bytes]:
        nonlocal align_calls
        if url.endswith("/health"):
            return 200, b'{"status":"ok"}'
        gpu_id = next(g for port, g in gpu_by_port.items() if port in url)
        with guard:
            active[gpu_id] += 1
            max_active[gpu_id] = max(max_active[gpu_id], active[gpu_id])
        try:
            time.sleep(0.015)
            if url.endswith("/v1/audio/transcriptions"):
                return 200, json.dumps({"text": "سڵاو کوردستان"}).encode("utf-8")
            if url.endswith("/align"):
                with guard:
                    align_calls += 1
                assert body is not None and b'name="text"' in body
                return 200, json.dumps(
                    {
                        "words": [
                            {"word": "سڵاو", "start": 0.08, "end": 0.42},
                            {"word": "کوردستان", "start": 0.46, "end": 1.12},
                        ]
                    }
                ).encode("utf-8")
            raise AssertionError(f"unexpected URL {url}")
        finally:
            with guard:
                active[gpu_id] -= 1

    words, raw_json, _ = transcribe_episode_via_omni_http(
        src,
        tmp_path / "work",
        endpoints=(
            "http://127.0.0.1:8000|http://127.0.0.1:8003",
            "http://127.0.0.1:8001|http://127.0.0.1:8002",
        ),
        ffmpeg=Path("ffmpeg"),
        transport=fake_transport,
    )
    assert align_calls == 4
    assert max_active[0] == 1 and max_active[1] == 1
    assert len(words) == 8
    assert words[0].w == "سڵاو" and words[0].start_ms == 80 and words[0].end_ms == 420
    assert words[1].w == "کوردستان" and words[1].start_ms == 460 and words[1].end_ms == 1120
    doc = json.loads(raw_json.read_text(encoding="utf-8"))
    assert doc["asr"]["timing_source"] == "omni_http_ctc_1b_viterbi"


def test_omni_http_ctc_1b_token_mismatch_fails_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "ep.mp4"
    src.write_bytes(b"fake-mp4")
    monkeypatch.setattr("hawedit.v8.omni_http_asr.find_ffmpeg", lambda: Path("ffmpeg"))
    monkeypatch.setattr(
        "hawedit.v8.omni_http_asr.extract_audio",
        lambda _src, dst, **_kw: _write_pcm16_wav(dst, [0.05] * (16_000 * 2), sample_rate=16_000),
    )
    monkeypatch.setattr(
        "hawedit.v8.omni_http_asr.detect_speech", lambda *_a, **_kw: [SpeechSegment(0, 1_500)]
    )

    def bad_align_transport(url: str, _body: bytes | None, _headers: Any) -> tuple[int, bytes]:
        if url.endswith("/health"):
            return 200, b'{"status":"ok"}'
        if url.endswith("/v1/audio/transcriptions"):
            return 200, json.dumps({"text": "سڵاو کوردستان"}).encode("utf-8")
        # Return only 1 word for a 2-word transcript -> must strict fail-stop!
        return 200, json.dumps({"words": [{"word": "سڵاو", "start": 0.1, "end": 0.5}]}).encode()

    with pytest.raises(OmniHttpAsrError, match="token count mismatch"):
        transcribe_episode_via_omni_http(
            src,
            tmp_path / "work",
            endpoints=("http://127.0.0.1:8000|http://127.0.0.1:8003",),
            ffmpeg=Path("ffmpeg"),
            transport=bad_align_transport,
        )


# ---------------------------------------------------------------------------
# Pillar 2: Laughter/Reaction Detection, Pause Protection & Split-Screen
# ---------------------------------------------------------------------------


def test_detect_laughter_spans_separates_rhythmic_burst_from_steady_hum(tmp_path: Path) -> None:
    sr = 16_000
    dur_s = 5.0
    n = int(sr * dur_s)
    samples = [0.001] * n
    # Gap 1 (1.0s .. 2.0s): 6 Hz rhythmic laughter bursts (~-16 dBFS peaks, modulated envelope).
    for i in range(int(1.05 * sr), int(1.95 * sr)):
        t = (i - 1.05 * sr) / sr
        burst_env = max(0.0, math.sin(2.0 * math.pi * 6.0 * t)) ** 2
        carrier = 0.25 * math.sin(2.0 * math.pi * 420.0 * t)
        samples[i] = burst_env * carrier
    # Gap 2 (3.0s .. 4.0s): steady unmodulated 180 Hz room hum (must NOT trigger laughter).
    for i in range(int(3.05 * sr), int(3.95 * sr)):
        t = i / sr
        samples[i] = 0.12 * math.sin(2.0 * math.pi * 180.0 * t)

    wav = _write_pcm16_wav(tmp_path / "laugh.wav", samples, sample_rate=sr)
    words = (
        Word("پێکەنین", 100, 950, 0.99),
        Word("بەڕاستی", 2_050, 2_950, 0.99),
        Word("کۆتایی", 4_050, 4_900, 0.99),
    )
    spans = detect_laughter_and_reaction_spans(wav, words)
    assert len(spans) == 1
    assert spans[0].kind == "laughter"
    assert 950 <= spans[0].start_ms <= 1_100
    assert 1_900 <= spans[0].end_ms <= 2_050


def test_laughter_dom_tag_and_silence_pause_protection(tmp_path: Path) -> None:
    sr = 16_000
    n = sr * 6
    samples = [0.001] * n
    # Put voiced speech energy under the spoken words (0.10..1.15s and 2.10..3.65s).
    for seg_s, seg_e in ((0.10, 1.15), (2.10, 3.65)):
        for i in range(int(seg_s * sr), int(seg_e * sr)):
            samples[i] = 0.22 * math.sin(2.0 * math.pi * 220.0 * (i / sr))
    # Put clear rhythmic laughter at 1.2s .. 2.05s inside the 950 ms gap.
    for i in range(int(1.22 * sr), int(2.02 * sr)):
        t = (i - 1.22 * sr) / sr
        env = max(0.0, math.sin(2.0 * math.pi * 6.5 * t)) ** 2
        samples[i] = env * 0.28 * math.sin(2.0 * math.pi * 440.0 * t)
    wav = _write_pcm16_wav(tmp_path / "ep_laugh.wav", samples, sample_rate=sr)

    words = (
        Word("ئەم", 100, 450, 0.99),
        Word("نوکتەیە", 500, 1_150, 0.99),
        Word("زۆر", 2_100, 2_550, 0.99),
        Word("خۆش", 2_600, 3_100, 0.99),
        Word("بوو.", 3_150, 3_650, 0.99),
    )
    dom_text, blocks = format_episode_transcript_dom(words, audio_wav=wav)
    assert "[LAUGH]" in dom_text
    assert any(b.has_laugh for b in blocks)

    # Silence tightening MUST keep the laughter gap untouched when protected.
    reactions = detect_laughter_and_reaction_spans(wav, words)
    assert reactions
    plan = plan_silence_tightening(
        words,
        clip_in_ms=0,
        clip_out_ms=4_000,
        threshold_ms=420,
        target_gap_ms=140,
        protected_intervals=tuple((r.start_ms, r.end_ms) for r in reactions),
    )
    assert plan.total_removed_ms == 0

    # Story assembly compilation must also preserve laughter pauses <= 1100 ms.
    recipe = MultiCutStoryRecipe(
        story_id="laugh-arc",
        hook_title_ckb="ئەم نوکتەیە زۆر خۆش بوو",
        keep_spans=(WordSpan(0, 4, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="تاقیکردنەوەی پێکەنین",
        viral_score=8.5,
    )
    compiled = compile_story_to_assembly_spans(
        words, recipe, audio_wav=wav, source_duration_ms=6_000
    )
    gap_after = compiled.remapped_words[2].start_ms - compiled.remapped_words[1].end_ms
    assert gap_after >= 800


def test_acoustic_reaction_triggers_wide_2shot_banter_split() -> None:
    prof = ShotVisualProfile(
        start_ms=0,
        end_ms=5_000,
        shot_scale="wide_2shot",
        track_ids=(1, 2),
        dual_active_banter=False,
        hand_motion_energy=0.05,
        safe_overlay_zone="top_pip",
        split_crops=((100, 0, 600, 1080), (1100, 0, 600, 1080)),
    )
    groundings = VisualGroundings(
        sv6d_lines=(),
        gesture_intervals_ms=(),
        models_used=("acoustic_reaction",),
        reaction_intervals_ms=((1_200, 2_100, "laughter"),),
    )
    upgraded = apply_visual_groundings_to_profiles([prof], groundings)
    assert upgraded[0].dual_active_banter is True
    # Ensure FaceDetectionFrame / ActiveSpeakerScore stay import-clean.
    assert FaceDetectionFrame is not None and ActiveSpeakerScore is not None


# ---------------------------------------------------------------------------
# Pillar 3: VRAM-Gated VLM, Custom WAV Music Stems, Strict Max-1 B-Roll
# ---------------------------------------------------------------------------


def test_select_local_vlm_device_picks_free_gpu_and_fails_stop_under_vram_floor(
    tmp_path: Path,
) -> None:
    assert select_local_vlm_device("auto", free_vram_by_gpu={0: 2_800, 1: 11_364}) == "cuda:1"
    with pytest.raises(VisualAwareError, match="Insufficient CUDA VRAM"):
        select_local_vlm_device(
            "auto",
            min_free_mib=MIN_LOCAL_VLM_FREE_VRAM_MIB,
            free_vram_by_gpu={0: 2_800, 1: 6_500},
        )
    with pytest.raises(VisualAwareError, match="Insufficient CUDA VRAM on 'cuda:0'"):
        select_local_vlm_device("cuda:0", free_vram_by_gpu={0: 4_000, 1: 12_000})

    # Verify strict=True raises while strict=False skips cleanly without launching worker.
    fake_mp4 = tmp_path / "proxy.mp4"
    fake_mp4.write_bytes(b"mp4")
    fake_dir = tmp_path / "tl"
    fake_dir.mkdir()
    (fake_dir / "config.json").write_text("{}", encoding="utf-8")
    fake_py = tmp_path / "python.exe"
    fake_py.write_bytes(b"exe")

    with pytest.raises(VisualAwareError, match="Insufficient CUDA VRAM"):
        run_local_video_awareness(
            fake_mp4,
            10_000,
            timelens2_dir=fake_dir,
            videochat3_dir=None,
            gpu_python=fake_py,
            device="auto",
            free_vram_by_gpu={0: 2_000, 1: 3_000},
            strict=True,
        )
    assert (
        run_local_video_awareness(
            fake_mp4,
            10_000,
            timelens2_dir=fake_dir,
            videochat3_dir=None,
            gpu_python=fake_py,
            device="auto",
            free_vram_by_gpu={0: 2_000, 1: 3_000},
            strict=False,
        )
        is None
    )


def test_write_cinema_sfx_wav_with_custom_music_stem_loops_and_ducks(tmp_path: Path) -> None:
    sr = 16_000
    # 1.0 s constant sine stem looped across 4.0 s output.
    stem = _write_pcm16_wav(
        tmp_path / "stem.wav",
        [0.4 * math.sin(2.0 * math.pi * 220.0 * (i / sr)) for i in range(sr)],
        sample_rate=sr,
    )
    out = write_cinema_sfx_wav(
        tmp_path / "bed.wav",
        duration_ms=4_000,
        sample_rate=sr,
        include_hook_thump=False,
        speech_intervals_ms=[(1_000, 2_400)],
        music_stem_path=stem,
    )
    with wave.open(str(out), "rb") as wf:
        assert wf.getframerate() == sr
        pcm = array.array("h")
        pcm.frombytes(wf.readframes(wf.getnframes()))
    # Speech window [1.3s..2.1s] must be substantially ducked vs unducked window [3.0s..3.4s].
    speech_slice = [s / 32768.0 for s in pcm[int(1.3 * sr) : int(2.1 * sr)]]
    open_slice = [s / 32768.0 for s in pcm[int(3.0 * sr) : int(3.4 * sr)]]
    rms_speech = math.sqrt(sum(x * x for x in speech_slice) / len(speech_slice))
    rms_open = math.sqrt(sum(x * x for x in open_slice) / len(open_slice))
    assert rms_open > 0.015
    assert rms_speech < rms_open * 0.55

    # Missing music stem must strict fail-stop.
    with pytest.raises(FileNotFoundError, match="Custom music stem WAV not found"):
        write_cinema_sfx_wav(
            tmp_path / "bad.wav", duration_ms=2_000, music_stem_path=tmp_path / "missing.wav"
        )


def test_resolve_visual_cues_enforces_max_broll_items_and_strict_vision_floor(
    tmp_path: Path,
) -> None:
    bdir = tmp_path / "broll"
    bdir.mkdir()
    img1 = bdir / "galaxy_cosmos.png"
    img2 = bdir / "kitchen_bread.png"
    img3 = bdir / "server_rack.png"
    for p in (img1, img2, img3):
        p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)

    cues = (
        VisualCue(5, 3_000, "broll_fullscreen", "galaxy cosmos"),
        VisualCue(12, 3_000, "broll_fullscreen", "kitchen bread"),
        VisualCue(20, 3_000, "broll_fullscreen", "server rack"),
    )
    word_map = {5: 5_000, 12: 14_000, 20: 24_000}

    # Vision mock: cue 1 scores 0.75 (below 0.80 floor -> rejected!), cues 2 & 3 score 0.88.
    scores_by_query = {"galaxy cosmos": 0.75, "kitchen bread": 0.88, "server rack": 0.91}

    def fake_tx(url: str, body: bytes | None, _headers: Any) -> tuple[int, bytes]:
        if url.endswith("/models"):
            return 200, json.dumps({"data": [{"id": "vl-model"}]}).encode()
        txt = (body or b"").decode("utf-8", errors="replace")
        sc = next((v for q, v in scores_by_query.items() if q in txt), 0.0)
        return 200, json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "relevant": True,
                                    "score": sc,
                                    "has_text_clutter": False,
                                    "reason": "test",
                                }
                            )
                        }
                    }
                ]
            }
        ).encode()

    broll_cache = tmp_path / "broll_cache"
    b_items, _ = resolve_visual_cues_to_broll(
        cues,
        word_map,
        duration_ms=35_000,
        cache_dir=broll_cache,
        broll_dir=bdir,
        enable_web_stock=False,
        enable_ai_images=False,
        verify_with_gemini=False,
        verify_with_local_vision=True,
        local_vision_url="http://127.0.0.1:1234/v1",
        local_vision_model="vl-model",
        min_local_vision_score=0.80,
        max_broll_items=1,
        transport=fake_tx,
    )
    # Only kitchen_bread clears 0.80, server_rack is stopped by max_broll_items=1,
    # and local-broll provenance is staged under cache_dir without mutating --broll-dir.
    assert len(b_items) == 1
    assert b_items[0].path.parent == broll_cache / "local"
    assert b_items[0].path.name.startswith("kitchen_bread_")
    assert b_items[0].path.read_bytes() == img2.read_bytes()
    assert not (bdir / "kitchen_bread.png.provenance.json").exists()


def test_pro_cli_broll_off_by_default_and_keep_clean_base_on() -> None:
    p = build_episode_parser()
    a_pro = p.parse_args(["ep.mp4", "--out-dir", "out", "--pro"])
    assert a_pro.keep_clean_base is None  # resolved to True under --pro
    a_no_clean = p.parse_args(["ep.mp4", "--out-dir", "out", "--pro", "--no-keep-clean-base"])
    assert a_no_clean.keep_clean_base is False


# ---------------------------------------------------------------------------
# Pillar 4: 15-Second remux-subs, Click-to-Fix HTML & Opt-In Audio Proofread
# ---------------------------------------------------------------------------


def test_parse_word_fix_specs_and_strict_parity_rejections(tmp_path: Path) -> None:
    fixes_file = tmp_path / "fixes.json"
    fixes_file.write_text(
        json.dumps(
            {
                "fixes": [
                    {"word_index": 2, "original": "مانگە", "repaired": "مانگ", "reason": "typo"}
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    repairs = parse_word_fix_specs(["5=گەشاوە"], corrections_json=fixes_file)
    assert [(r.word_index, r.repaired) for r in repairs] == [(2, "مانگ"), (5, "گەشاوە")]

    with pytest.raises(V8CompileError, match="single non-empty token"):
        parse_word_fix_specs(["2=دوو وشە"])
    with pytest.raises(V8CompileError, match="No word fixes"):
        parse_word_fix_specs([])


def test_remux_v8_clip_subtitles_updates_artifacts_and_enforces_fail_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clip_id = "demo-r01"
    mp4 = tmp_path / f"{clip_id}.v8.mp4"
    clean = tmp_path / f"{clip_id}.v8.clean.mp4"
    words_json = tmp_path / f"{clip_id}.words.json"
    script_json = tmp_path / f"{clip_id}.director.json"

    mp4.write_bytes(b"orig-mp4")
    script = DirectorScript(clip_id=clip_id, hook_title_ckb="ناونیشانی تاقیکردنەوە")
    script_json.write_text(script.to_json(indent=2), encoding="utf-8")
    words_json.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "clip_id": clip_id,
                "duration_ms": 4_000,
                "fps": 25.0,
                "width": 1080,
                "height": 1920,
                "sub_engine": "skia",
                "style_preset": "viral_gold",
                "words": [
                    {"idx": 0, "w": "سڵاو", "start_ms": 100, "end_ms": 500, "conf": 0.99},
                    {"idx": 1, "w": "مانگە", "start_ms": 600, "end_ms": 1_200, "conf": 0.95},
                    {"idx": 2, "w": "جوانە", "start_ms": 1_300, "end_ms": 2_000, "conf": 0.98},
                ],
                "locked_crops": [
                    {
                        "start_ms": 0,
                        "end_ms": 4_000,
                        "focus_x_px": 540,
                        "face_center_y_px": 400,
                        "face_height_px": 300,
                        "active_track_id": 1,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # Missing clean base must strict fail-stop.
    with pytest.raises(V8CompileError, match="Clean subtitle-free base missing"):
        remux_v8_clip_subtitles(mp4, [WordRepair(1, "مانگە", "مانگ", "fix")])

    clean.write_bytes(b"clean-base-bytes")

    # Original token mismatch must strict fail-stop.
    with pytest.raises(V8CompileError, match="Original token mismatch"):
        remux_v8_clip_subtitles(mp4, [WordRepair(1, "هەڵە", "مانگ", "fix")])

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
            assert words[1].w == "مانگ"
            ov = out_dir / f"{script.clip_id}.v8.overlay.mov"
            ov.write_bytes(b"fake-overlay")
            ass = out_dir / f"{script.clip_id}.v8.ass"
            ass.write_text("[Script Info]\n", encoding="utf-8")
            return SubtitleArtifact(engine=engine, ass_path=ass, overlay_path=ov, chunk_count=1)

    monkeypatch.setattr(
        "hawedit.v8.compiler.composite_subtitle_overlay_onto_clean_base",
        lambda _c, _ov, out, **_kw: (out.write_bytes(b"remuxed-mp4"), out)[1],
    )
    monkeypatch.setattr(
        "hawedit.v8.delivery_pack.extract_v8_cover_png",
        lambda _m, out_png, **_kw: (out_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16), out_png)[
            1
        ],
    )

    res = remux_v8_clip_subtitles(
        mp4,
        [WordRepair(1, "مانگە", "مانگ", "human_fix")],
        enable_grill=False,
        subtitle_renderer=_FakeSub(),
    )
    assert res.mp4_path.read_bytes() == b"remuxed-mp4"
    assert "مانگ" in res.srt_path.read_text(encoding="utf-8")
    assert "مانگە" not in res.srt_path.read_text(encoding="utf-8")
    updated_words = json.loads(words_json.read_text(encoding="utf-8"))["words"]
    assert updated_words[1]["w"] == "مانگ"
    assert res.social_zip_path is not None and res.social_zip_path.is_file()
    assert build_remux_subs_parser().parse_args([str(mp4), "--fix", "1=مانگ"]).fix == ["1=مانگ"]


def test_client_review_html_renders_offline_kurdish_word_editor(tmp_path: Path) -> None:
    clip_id = "ep-r01"
    mp4 = tmp_path / f"{clip_id}.v8.mp4"
    srt = tmp_path / f"{clip_id}.v8.srt"
    edl = tmp_path / f"{clip_id}.v8.edl"
    otio = tmp_path / f"{clip_id}.v8.otio"
    cover = tmp_path / f"{clip_id}.v8.cover.png"
    dj = tmp_path / f"{clip_id}.director.json"
    wj = tmp_path / f"{clip_id}.words.json"
    for p in (mp4, srt, edl, otio, cover):
        p.write_bytes(b"x")
    dj.write_text("{}", encoding="utf-8")
    wj.write_text(
        json.dumps(
            {
                "clip_id": clip_id,
                "words": [
                    {"idx": 0, "w": "سڵاو", "start_ms": 0, "end_ms": 400},
                    {"idx": 1, "w": "کوردستان", "start_ms": 450, "end_ms": 950},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    pack = ClientDeliveryPack(
        clip_id=clip_id,
        mp4_path=mp4,
        srt_path=srt,
        edl_path=edl,
        otio_path=otio,
        cover_png_path=cover,
        director_json_path=dj,
        grill_json_path=None,
        ass_path=None,
        overlay_cleaned=True,
        overlay_bytes_reclaimed=0,
        duration_ms=30_000,
        face_share=0.95,
        hook_title_ckb="سڵاو کوردستان",
        grill_passed=True,
        grill_summary="ok",
    )
    html_path = write_client_review_html([pack], tmp_path / "client-review.html")
    html_text = html_path.read_text(encoding="utf-8")
    assert "Inspect / Fix Kurdish Words (2 words" in html_text
    assert 'class="word-chip"' in html_text
    assert "Download Fixes JSON" in html_text
    assert "Copy remux-subs Command" in html_text
    assert "https://cdn" not in html_text


def test_audio_proofread_refuses_text_only_backend_and_attaches_wav_on_omni(
    tmp_path: Path,
) -> None:
    with pytest.raises(V8CompileError, match="--audio-proofread requires an audio-capable backend"):
        V8CompileConfig(
            director_backend="local-omni",
            local_modality="text",
            enable_audio_proofread=True,
        )
    with pytest.raises(V8EpisodeError, match="--audio-proofread requires an audio-capable backend"):
        V8EpisodeConfig(
            director="local-omni",
            local_modality="text",
            enable_audio_proofread=True,
        )

    wav = _write_pcm16_wav(tmp_path / "clip.wav", [0.05] * 1_600, sample_rate=16_000)
    words = (Word("سڵاو", 0, 500, 0.99), Word("جیهان", 600, 1_100, 0.99))

    with pytest.raises(EditorialPolishError, match="audio-capable backend"):
        polish_clip_editorial_ckb(
            words,
            duration_ms=1_500,
            backend="local-omni",
            local_modality="text",
            audio_wav=wav,
        )

    captured_body: list[dict[str, Any]] = []

    def fake_omni_tx(_url: str, body: bytes | None, _headers: Any) -> tuple[int, bytes]:
        assert body is not None
        captured_body.append(json.loads(body.decode("utf-8")))
        return 200, json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "hook_title_ckb": "سڵاو جیهان ئەمڕۆ",
                                    "word_repairs": [],
                                }
                            )
                        }
                    }
                ]
            }
        ).encode("utf-8")

    polish_clip_editorial_ckb(
        words,
        duration_ms=1_500,
        backend="local-omni",
        model_id="qwen-omni",
        local_modality="omni",
        include_cards=False,
        include_visual_cues=False,
        audio_wav=wav,
        transport=fake_omni_tx,
    )
    assert captured_body
    user_content = captured_body[0]["messages"][1]["content"]
    assert isinstance(user_content, list)
    assert any(part.get("type") == "input_audio" for part in user_content)


# ---------------------------------------------------------------------------
# Pillar 5: Blind-Ballot & Platform Retention Calibration Loop
# ---------------------------------------------------------------------------


def test_retention_loop_refuses_under_ten_samples_and_fits_bounded_weights(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "outcomes.jsonl"
    shas = [f"{i:064x}" for i in range(1, 13)]
    feats = {
        sha: {
            "hook_clarity": 0.95 if i % 2 == 0 else 0.15,
            "acoustic_arc": 0.80 if i % 2 == 0 else 0.30,
            "closure_clean": 0.50,
            "laughter_payoff": 0.20 if i % 2 == 0 else 0.85,
            "visual_motion": 0.60,
        }
        for i, sha in enumerate(shas, start=1)
    }

    # Write 9 distinct blind ballot reviews -> fitting MUST refuse (< 10 required).
    ballot_9 = tmp_path / "ballot9.json"
    ballot_9.write_text(
        json.dumps(
            {
                "schema": 2,
                "reviewer": "rev-1",
                "reviewed_at": "2026-11-30T12:00:00Z",
                "reviews": [
                    {
                        "sha256": sha,
                        "scores": {
                            "opening": 5 if i % 2 == 0 else 2,
                            "payoff": 5 if i % 2 == 0 else 2,
                            "meaning": 5,
                            "caption_accuracy": 5,
                            "framing": 5,
                            "caption_pace": 5,
                        },
                        "verdict": "post" if i % 2 == 0 else "skip",
                        "notes": "",
                    }
                    for i, sha in enumerate(shas[:9], start=1)
                ],
            }
        ),
        encoding="utf-8",
    )
    recs = ingest_blind_ballots([ballot_9], ledger_path=ledger, feature_map=feats)
    assert len(recs) == 9
    with pytest.raises(RetentionLoopError, match="9 distinct clips < 10 required"):
        fit_bounded_calibration_profile(ledger)

    # Add 3 more distinct clips via platform metrics CSV -> 12 distinct SHAs -> fit succeeds!
    metrics_csv = tmp_path / "platform.csv"
    lines = ["clip_sha256,clip_id,platform,watch_pct_3s,avg_pct_viewed,shares_per_1k"]
    for i, sha in enumerate(shas[9:], start=10):
        w3 = 84 if i % 2 == 0 else 42
        avg = 76 if i % 2 == 0 else 31
        sh = 28 if i % 2 == 0 else 4
        lines.append(f"{sha},clip-{i},instagram,{w3},{avg},{sh}")
    metrics_csv.write_text("\n".join(lines) + "\n", encoding="utf-8")
    m_recs = ingest_platform_metrics([metrics_csv], ledger_path=ledger, feature_map=feats)
    assert len(m_recs) == 3

    profile = fit_bounded_calibration_profile(ledger)
    assert profile.sample_count == 12
    for key in CALIBRATION_WEIGHT_KEYS:
        val = profile.multipliers[key]
        assert CALIBRATION_MIN_MULT <= val <= CALIBRATION_MAX_MULT
    # Positive correlation on hook_clarity -> multiplier > 1.0; negative on laughter_payoff -> < 1.0
    assert profile.multipliers["hook_clarity"] > 1.05
    assert profile.multipliers["laughter_payoff"] < 0.95

    out_json = tmp_path / "calibration.json"
    profile.save(out_json)
    reloaded = RetentionCalibrationProfile.load(out_json)
    assert reloaded.multipliers == profile.multipliers

    # Tampering outside [0.85, 1.15] must strict fail-stop on load!
    tampered = tmp_path / "tampered.json"
    doc = profile.to_dict()
    doc["multipliers"]["hook_clarity"] = 1.50
    tampered.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(RetentionLoopError, match="outside bounded"):
        RetentionCalibrationProfile.load(tampered)

    # CLI calibrate subcommand smoke check.
    cli_out = tmp_path / "cli_cal.json"
    assert v8_main(["calibrate", "--ledger", str(ledger), "--out", str(cli_out)]) == 0
    assert cli_out.is_file()
    assert build_calibrate_parser().parse_args(["--ledger", str(ledger)]).min_samples == 10
    assert LockedCropWindow(0, 1000, 500, 400, 200).start_ms == 0


# ---------------------------------------------------------------------------
# V22 Code-Review Hardening Regressions (All 14 High/Medium Findings, D-401)
# ---------------------------------------------------------------------------


def _write_valid_calibration_profile(path: Path) -> Path:
    shas = [f"{i:064x}" for i in range(1, 11)]
    doc = {
        "schema_version": 1,
        "sample_count": 10,
        "multipliers": dict.fromkeys(CALIBRATION_WEIGHT_KEYS, 1.0),
        "source_clip_shas": shas,
        "generated_at": "2026-11-30T12:00:00Z",
    }
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def _make_renderable_clip_for_provenance() -> Clip:
    boundary = fuse_boundary(
        BoundaryInputs(anchor_in_ms=500, anchor_out_ms=2_500, sentence_complete=True)
    )
    return Clip(
        clip_id="v22-prov-1",
        media_id="demo-media",
        media_sha256="a" * 64,
        in_ms=boundary.final_in_ms,
        out_ms=boundary.final_out_ms,
        discovery_path=DiscoveryPath.VERBAL,
        boundary=boundary,
        transcript=ClipTranscript(
            raw_ckb="سڵاو کوردستان",
            norm_ckb="سڵاو کوردستان",
            en_aux=None,
            words=(),
            asr=AsrProvenance(canonical="omniASR_LLM_7B_v2"),
        ),
        editorial=Editorial(
            hook_score=0.8,
            self_contained=True,
            meaning_fidelity=0.9,
            misleading_edit_risk=0.05,
            cultural_landing=0.7,
            narrative_role="payoff",
            judge=KURDISH_EDITORIAL_JUDGE,
        ),
        output=Output(
            title_ckb="سڵاو کوردستان",
            description_ckb="سڵاو کوردستان",
            crop_target="9:16",
            caption_style="word_highlight",
            durations=(30,),
        ),
        qc=Qc(
            auto_pass=True,
            flags=(),
            human_reviewed=True,
            reviewed_by="Hawa",
            reviewed_at="2026-11-30T12:00:00Z",
            reviewed_sha256="0" * 64,
        ),
        provenance=Provenance.current(),
    )


def _make_review_pack(
    tmp_path: Path, clip_id: str, mp4_name: str | None = None
) -> ClientDeliveryPack:
    mp4 = tmp_path / (mp4_name or f"{clip_id}.v8.mp4")
    srt = tmp_path / f"{clip_id}.v8.srt"
    edl = tmp_path / f"{clip_id}.v8.edl"
    otio = tmp_path / f"{clip_id}.v8.otio"
    cover = tmp_path / f"{clip_id}.v8.cover.png"
    dj = tmp_path / f"{clip_id}.director.json"
    for p in (mp4, srt, edl, otio, cover):
        p.write_bytes(b"x")
    dj.write_text("{}", encoding="utf-8")
    return ClientDeliveryPack(
        clip_id=clip_id,
        mp4_path=mp4,
        srt_path=srt,
        edl_path=edl,
        otio_path=otio,
        cover_png_path=cover,
        director_json_path=dj,
        grill_json_path=None,
        ass_path=None,
        overlay_cleaned=True,
        overlay_bytes_reclaimed=0,
        duration_ms=30_000,
        face_share=0.95,
        hook_title_ckb="سڵاو کوردستان",
        grill_passed=True,
        grill_summary="ok",
    )


def test_remux_subs_atomic_staging_cleans_up_on_grill_failure_and_rejects_corrupt_words_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix #1: staged remux preserves published MP4 and unlinks temp artifacts on grill failure."""
    clip_id = "atomic-r01"
    mp4 = tmp_path / f"{clip_id}.v8.mp4"
    clean = tmp_path / f"{clip_id}.v8.clean.mp4"
    words_json = tmp_path / f"{clip_id}.words.json"
    script_json = tmp_path / f"{clip_id}.director.json"

    mp4.write_bytes(b"original-published-mp4")
    clean.write_bytes(b"clean-base-bytes")
    script_json.write_text(
        DirectorScript(clip_id=clip_id, hook_title_ckb="ناونیشانی تاقیکردنەوە").to_json(indent=2),
        encoding="utf-8",
    )
    words_json.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "clip_id": clip_id,
                "duration_ms": 2_000,
                "fps": 25.0,
                "width": 1080,
                "height": 1920,
                "sub_engine": "skia",
                "style_preset": "viral_gold",
                "words": [
                    {"idx": 0, "w": "سڵاو", "start_ms": 100, "end_ms": 500, "conf": 0.99},
                    {"idx": 1, "w": "مانگە", "start_ms": 600, "end_ms": 1_200, "conf": 0.95},
                ],
                "locked_crops": [],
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
            ov = out_dir / f"{script.clip_id}.v8.overlay.mov"
            ov.write_bytes(b"temporary-overlay-bytes")
            ass = out_dir / f"{script.clip_id}.v8.ass"
            ass.write_text("[Script Info]\n", encoding="utf-8")
            return SubtitleArtifact(engine=engine, ass_path=ass, overlay_path=ov, chunk_count=1)

    composite_targets: list[Path] = []

    def _fake_composite(_clean: Path, _ov: Path, out: Path, **_kw: Any) -> Path:
        composite_targets.append(out)
        out.write_bytes(b"new-staged-mp4-bytes")
        return out

    grill_targets: list[Path] = []

    def _failing_grill(video_path: Path, **_kw: Any) -> Any:
        grill_targets.append(video_path)
        raise ReelQualityError("simulated forensic grill defect")

    monkeypatch.setattr(
        "hawedit.v8.compiler.composite_subtitle_overlay_onto_clean_base", _fake_composite
    )
    monkeypatch.setattr("hawedit.v8.compiler.grill_rendered_v8_video", _failing_grill)

    with pytest.raises(ReelQualityError, match="simulated forensic grill defect"):
        remux_v8_clip_subtitles(
            mp4,
            [WordRepair(1, "مانگە", "مانگ", "fix")],
            enable_grill=True,
            subtitle_renderer=_FakeSub(),
        )

    assert len(composite_targets) == 1
    assert composite_targets[0] != mp4
    assert composite_targets[0].parent.parent == tmp_path
    assert composite_targets[0].parent.name.startswith(".rmx_")
    assert composite_targets[0].name == "s.mp4"
    assert grill_targets == composite_targets
    assert mp4.read_bytes() == b"original-published-mp4"
    assert not composite_targets[0].exists()
    assert not list(tmp_path.glob(".rmx_*"))
    assert not list(tmp_path.glob(f"{clip_id}.remux_stage*.mp4"))
    assert not (tmp_path / f"{clip_id}.v8.overlay.mov").exists()
    assert not (tmp_path / f"{clip_id}.grill.json").exists()
    assert json.loads(words_json.read_text(encoding="utf-8"))["words"][1]["w"] == "مانگە"

    # Corrupt non-dict .words.json must raise V8CompileError.
    words_json.write_text(json.dumps(["not", "a", "dict"]), encoding="utf-8")
    with pytest.raises(V8CompileError, match="must be a JSON object"):
        remux_v8_clip_subtitles(mp4, [WordRepair(0, "سڵاو", "مانگ", "fix")])

    # Malformed word record inside a dict .words.json must also raise V8CompileError.
    words_json.write_text(
        json.dumps({"words": [{"idx": 0, "w": 123, "start_ms": 0, "end_ms": 500}]}),
        encoding="utf-8",
    )
    with pytest.raises(V8CompileError, match="Malformed word record"):
        remux_v8_clip_subtitles(mp4, [WordRepair(0, "سڵاو", "مانگ", "fix")])


def test_extract_manifest_features_reads_real_episode_manifest_and_rubric_forms(
    tmp_path: Path,
) -> None:
    """Fix #2: extract_manifest_features parses delivery_pack.mp4_path, sha256, and rubrics."""
    clip1_mp4 = tmp_path / "clip1.v8.mp4"
    clip1_mp4.write_bytes(b"real-episode-clip-1-bytes")
    sha1 = hashlib.sha256(clip1_mp4.read_bytes()).hexdigest()
    sha2 = "b" * 64

    manifest = tmp_path / "episode.v8.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "clips": [
                    {
                        "clip_id": "ep-r01",
                        "delivery_pack": {"mp4_path": "clip1.v8.mp4"},
                        "research_metrics": {
                            "retention_rubric": [
                                ["hook_clarity", 0.91],
                                ["acoustic_arc", 0.77],
                                ["closure_clean", 0.82],
                                ["laughter_payoff", 0.34],
                                ["visual_motion", 0.68],
                            ]
                        },
                    },
                    {
                        "clip_id": "ep-r02",
                        "sha256": sha2,
                        "research_metrics": {
                            "retention_rubric": {
                                "hook_clarity": 0.42,
                                "acoustic_arc": 0.55,
                                "closure_clean": 0.61,
                                "laughter_payoff": 0.89,
                                "visual_motion": 0.23,
                            }
                        },
                        "features": {"visual_motion": 0.74},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    extracted = extract_manifest_features([manifest])
    assert set(extracted.keys()) == {sha1, sha2}
    assert set(extracted[sha1].keys()) == set(CALIBRATION_WEIGHT_KEYS)
    assert set(extracted[sha2].keys()) == set(CALIBRATION_WEIGHT_KEYS)

    expected_1 = {
        "hook_clarity": 0.91,
        "acoustic_arc": 0.77,
        "closure_clean": 0.82,
        "laughter_payoff": 0.34,
        "visual_motion": 0.68,
    }
    expected_2 = {
        "hook_clarity": 0.42,
        "acoustic_arc": 0.55,
        "closure_clean": 0.61,
        "laughter_payoff": 0.89,
        "visual_motion": 0.74,  # explicit features overrides rubric
    }
    for key in CALIBRATION_WEIGHT_KEYS:
        assert extracted[sha1][key] == pytest.approx(expected_1[key])
        assert extracted[sha2][key] == pytest.approx(expected_2[key])


def test_retention_loop_rejects_nan_inf_bool_and_malformed_numbers_fail_stop(
    tmp_path: Path,
) -> None:
    """Fix #3: NaN, inf, bool, and malformed strings fail-stop instead of clamping to 1.0."""
    sha = "a" * 64
    ledger = tmp_path / "outcomes.jsonl"

    # 1. extract_manifest_features must reject NaN/inf/bool/malformed strings.
    for idx, bad_val in enumerate(("NaN", "inf", "-inf", True, "not-a-number")):
        mp = tmp_path / f"bad_manifest_{idx}.json"
        mp.write_text(
            json.dumps(
                {
                    "clips": [
                        {
                            "sha256": sha,
                            "research_metrics": {"retention_rubric": {"hook_clarity": bad_val}},
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(RetentionLoopError):
            extract_manifest_features([mp])

    # 2. ingest_blind_ballots must reject NaN/inf/bool/malformed scores AND feature_map entries.
    for idx, bad_score in enumerate(("NaN", "inf", "-inf", True, "five")):
        bp = tmp_path / f"bad_ballot_{idx}.json"
        bp.write_text(
            json.dumps(
                {
                    "schema": 2,
                    "reviewer": "rev-1",
                    "reviews": [
                        {
                            "sha256": sha,
                            "verdict": "post",
                            "scores": {"opening": bad_score},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(RetentionLoopError):
            ingest_blind_ballots([bp], ledger_path=ledger)

    valid_ballot = tmp_path / "valid_ballot.json"
    valid_ballot.write_text(
        json.dumps(
            {
                "schema": 2,
                "reviewer": "rev-1",
                "reviews": [{"sha256": sha, "verdict": "post", "scores": {"opening": 4}}],
            }
        ),
        encoding="utf-8",
    )
    for bad_feat in (float("nan"), float("inf"), float("-inf"), True, "bad"):
        bad_fmap: Any = {sha: {"hook_clarity": bad_feat}}
        with pytest.raises(RetentionLoopError):
            ingest_blind_ballots([valid_ballot], ledger_path=ledger, feature_map=bad_fmap)

    # 3. ingest_platform_metrics must reject NaN/inf/bool/malformed metrics and features.
    for idx, bad_str in enumerate(("NaN", "inf", "-inf", "abc")):
        bad_csv = tmp_path / f"bad_metrics_{idx}.csv"
        bad_csv.write_text(
            f"clip_sha256,watch_pct_3s,hook_clarity\n{sha},{bad_str},0.5\n",
            encoding="utf-8",
        )
        with pytest.raises(RetentionLoopError):
            ingest_platform_metrics([bad_csv], ledger_path=ledger)

        bad_feat_csv = tmp_path / f"bad_feat_{idx}.csv"
        bad_feat_csv.write_text(
            f"clip_sha256,watch_pct_3s,hook_clarity\n{sha},75,{bad_str}\n",
            encoding="utf-8",
        )
        with pytest.raises(RetentionLoopError):
            ingest_platform_metrics([bad_feat_csv], ledger_path=ledger)

    bad_bool_json = tmp_path / "bad_bool_metrics.json"
    bad_bool_json.write_text(
        json.dumps([{"clip_sha256": sha, "watch_pct_3s": True}]),
        encoding="utf-8",
    )
    with pytest.raises(RetentionLoopError):
        ingest_platform_metrics([bad_bool_json], ledger_path=ledger)

    assert not ledger.exists()


def test_parse_word_fix_specs_rejects_null_repaired_and_non_string_fields(tmp_path: Path) -> None:
    """Fix #4: parse_word_fix_specs rejects null repaired/corrected and non-string fields."""
    bad_cases: list[dict[str, Any]] = [
        {"word_index": 0, "repaired": None},
        {"word_index": 0, "corrected": None},
        {"word_index": 0, "repaired": None, "corrected": "مانگ"},
        {"word_index": 0, "original": 123, "repaired": "مانگ"},
        {"word_index": 0, "repaired": "مانگ", "reason": ["bad"]},
    ]
    for idx, entry in enumerate(bad_cases):
        fp = tmp_path / f"bad_fix_{idx}.json"
        fp.write_text(json.dumps({"fixes": [entry]}, ensure_ascii=False), encoding="utf-8")
        with pytest.raises(V8CompileError):
            parse_word_fix_specs([], corrections_json=fp)

    # original: None / reason: None with valid repaired succeeds cleanly (never literal "None").
    ok_fp = tmp_path / "ok_null_optional.json"
    ok_fp.write_text(
        json.dumps(
            {"fixes": [{"word_index": 0, "original": None, "repaired": "مانگ", "reason": None}]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    parsed = parse_word_fix_specs([], corrections_json=ok_fp)
    assert len(parsed) == 1
    assert parsed[0].word_index == 0
    assert parsed[0].repaired == "مانگ"
    assert parsed[0].original == "مانگ"
    assert parsed[0].reason == "human_fix"


def test_client_review_html_shell_quotes_remux_subs_command(tmp_path: Path) -> None:
    """Fix #5 / Round-2 High #1: Copy remux-subs Command quotes safely on Windows & POSIX."""
    clip_id = "quote-r01"
    pack = _make_review_pack(tmp_path, clip_id, mp4_name="quote-r01 clip '1' $(id);a.v8.mp4")
    (tmp_path / f"{clip_id}.words.json").write_text(
        json.dumps(
            {
                "clip_id": clip_id,
                "words": [{"idx": 0, "w": "سڵاو", "start_ms": 0, "end_ms": 400}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    html_text = write_client_review_html([pack], tmp_path / "review.html").read_text(
        encoding="utf-8"
    )
    assert "function shellQuote(s)" in html_text
    assert "shellQuote(mp4)" in html_text
    assert 'shellQuote(f.word_index + "=" + f.repaired)' in html_text
    assert 'if (mp4.startsWith("-")) mp4 = "./" + mp4;' in html_text
    assert html_text.count(r"/[\x00-\x1f\x7f\u0085\u2028\u2029]/g") >= 3

    fn_match = re.search(r"function shellQuote\(s\)\s*\{.*?\n\s*\}", html_text, re.DOTALL)
    assert fn_match is not None
    shell_quote_js = fn_match.group(0)
    assert r"/[\x00-\x1f\x7f\u0085\u2028\u2029]/g" in shell_quote_js
    assert """replace(/'/g, "''")""" in shell_quote_js
    assert r"""replace(/'/g, "'\\''")""" in shell_quote_js

    copy_match = re.search(
        r"let mp4 = \(drawer\.getAttribute\(\"data-mp4\"\).*?const cmd = .*?;",
        html_text,
        re.DOTALL,
    )
    assert copy_match is not None
    copy_block_js = copy_match.group(0)

    node_bin = shutil.which("node")
    if node_bin is not None:
        raw_mp4 = "\x1b-foo'; calc; #\u2028\u2029\u0085\x7f\r\n\x00.v8.mp4"
        raw_fix_word = "سڵاو';calc\u2028\x1b"
        forbidden_ctrl = re.compile(r"[\x00-\x1f\x7f\u0085\u2028\u2029]")

        def _eval_cmd(platform: str) -> str:
            js_probe = (
                "Object.defineProperty(globalThis, 'navigator', {"
                f" value: {{ platform: {json.dumps(platform)}, userAgent: '' }},"
                " configurable: true });\n"
                + shell_quote_js
                + "\n"
                + f"const drawer = {{ getAttribute: () => {json.dumps(raw_mp4)} }};\n"
                + f"const fixes = [{{ word_index: 0, repaired: {json.dumps(raw_fix_word)} }}];\n"
                + copy_block_js
                + "\n"
                + "process.stdout.write(cmd);\n"
            )
            proc = subprocess.run(
                [node_bin, "-e", js_probe],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            return proc.stdout

        win_cmd = _eval_cmd("Win32")
        assert forbidden_ctrl.search(win_cmd) is None
        assert "'./-foo''; calc; #.v8.mp4'" in win_cmd
        assert "'0=سڵاو'';calc'" in win_cmd
        assert len(shlex.split(win_cmd, posix=True)) == 7

        ps_bin = shutil.which("powershell")
        if sys.platform == "win32" and ps_bin is not None:
            ps_script = (
                "$cmd = [Console]::In.ReadToEnd()\n"
                "$tokens = $null; $errors = $null\n"
                "$ast = [System.Management.Automation.Language.Parser]::ParseInput("
                "$cmd, [ref]$tokens, [ref]$errors)\n"
                'Write-Output "$($errors.Count):$($ast.EndBlock.Statements.Count)"\n'
            )
            ps_proc = subprocess.run(
                [ps_bin, "-NoProfile", "-NonInteractive", "-Command", ps_script],
                input=win_cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            assert ps_proc.stdout.strip() == "0:1"

        posix_cmd = _eval_cmd("Linux x86_64")
        assert forbidden_ctrl.search(posix_cmd) is None
        assert r"'./-foo'\''; calc; #.v8.mp4'" in posix_cmd
        assert shlex.split(posix_cmd, posix=True) == [
            "python",
            "-m",
            "hawedit.v8",
            "remux-subs",
            "./-foo'; calc; #.v8.mp4",
            "--fix",
            "0=سڵاو';calc",
        ]


def test_render_clip_enforces_provenance_for_cinema_music_stem_before_ffmpeg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix #6: render_clip enforces assert_asset_provenance(cinema_music_stem_path) pre-ffmpeg."""
    clip = _make_renderable_clip_for_provenance()
    source = tmp_path / "source.mp4"
    source.write_bytes(b"fake-source")
    ass_path = tmp_path / "captions.ass"
    ass_path.write_text("[Script Info]\n", encoding="utf-8")
    fonts_dir = tmp_path / "fonts"
    fonts_dir.mkdir()
    stem = _write_pcm16_wav(tmp_path / "orphan_stem.wav", [0.1] * 1_600, sample_rate=16_000)

    def _forbid_subprocess(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("ffmpeg/subprocess must not be invoked when provenance fails")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)

    # Missing .provenance.json sidecar must fail-stop with ProvenanceViolation before ffmpeg.
    with pytest.raises(ProvenanceViolation, match="lacks provenance sidecar"):
        render_clip(
            clip,
            source,
            ass_path,
            fonts_dir,
            tmp_path / "out.mp4",
            640,
            360,
            ffmpeg=tmp_path / "never-called-ffmpeg",
            cinema_music_stem_path=stem,
        )

    # Tampered SHA-256 in provenance sidecar must also fail-stop before ffmpeg.
    (tmp_path / "orphan_stem.wav.provenance.json").write_text(
        json.dumps({"origin": "unit-test", "sha256": "0" * 64}),
        encoding="utf-8",
    )
    with pytest.raises(ProvenanceViolation):
        render_clip(
            clip,
            source,
            ass_path,
            fonts_dir,
            tmp_path / "out.mp4",
            640,
            360,
            ffmpeg=tmp_path / "never-called-ffmpeg",
            cinema_music_stem_path=stem,
        )


def test_v8_episode_config_and_compile_validate_calibration_profile_eagerly(
    tmp_path: Path,
) -> None:
    """Fix #7: V8EpisodeConfig and compile_v8_episode eagerly validate calibration_profile."""
    valid_cal = _write_valid_calibration_profile(tmp_path / "cal_valid.json")
    corrupt_cal = tmp_path / "cal_corrupt.json"
    corrupt_cal.write_text("{not-valid-json", encoding="utf-8")

    # Missing file -> V8EpisodeError.
    with pytest.raises(V8EpisodeError, match="Invalid retention calibration profile"):
        V8EpisodeConfig(
            story_mode="semantic-multicut",
            director="local-omni",
            calibration_profile=tmp_path / "missing_cal.json",
        )

    # Corrupt file -> V8EpisodeError.
    with pytest.raises(V8EpisodeError, match="Invalid retention calibration profile"):
        V8EpisodeConfig(
            story_mode="semantic-multicut",
            director="local-omni",
            calibration_profile=corrupt_cal,
        )

    # Wrong story_mode -> V8EpisodeError.
    with pytest.raises(V8EpisodeError, match="story_mode='semantic-multicut'"):
        V8EpisodeConfig(
            story_mode="legacy",
            director="local-omni",
            calibration_profile=valid_cal,
        )

    # Wrong director -> V8EpisodeError.
    with pytest.raises(V8EpisodeError, match="director='local-omni'"):
        V8EpisodeConfig(
            story_mode="semantic-multicut",
            director="gemini",
            calibration_profile=valid_cal,
        )

    # Valid config combined with explicit sentence_ranges or story_recipes -> V8EpisodeError.
    ok_cfg = V8EpisodeConfig(
        story_mode="semantic-multicut",
        director="local-omni",
        calibration_profile=valid_cal,
    )
    with pytest.raises(V8EpisodeError, match="sentence_ranges"):
        compile_v8_episode(
            tmp_path / "ep.mp4",
            tmp_path / "out",
            config=ok_cfg,
            sentence_ranges=[[0, 1]],
        )

    recipe = MultiCutStoryRecipe(
        story_id="s1",
        hook_title_ckb="سڵاو کوردستان",
        keep_spans=(WordSpan(0, 1, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="تاقیکردنەوە",
        viral_score=8.0,
    )
    with pytest.raises(V8EpisodeError, match="story_recipes"):
        compile_v8_episode(
            tmp_path / "ep.mp4",
            tmp_path / "out",
            config=ok_cfg,
            story_recipes=[recipe],
        )


def test_remux_subs_restores_and_preserves_cold_open_and_hard_breaks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix #8: remux-subs restores cold_open_end_ms & hard_breaks_ms and splits SRT at seam."""
    clip_id = "seam-r01"
    mp4 = tmp_path / f"{clip_id}.v8.mp4"
    clean = tmp_path / f"{clip_id}.v8.clean.mp4"
    words_json = tmp_path / f"{clip_id}.words.json"
    script_json = tmp_path / f"{clip_id}.director.json"

    mp4.write_bytes(b"orig-mp4")
    clean.write_bytes(b"clean-base")
    script_json.write_text(
        DirectorScript(clip_id=clip_id, hook_title_ckb="سڵاو مانگ").to_json(indent=2),
        encoding="utf-8",
    )
    # Control: without hard_breaks_ms these 2 adjacent short words merge into 1 single cue.
    control_words = (Word("سڵاو", 100, 300, 0.99), Word("مانگ", 320, 520, 0.99))
    assert len(pace_viral_captions(control_words, duration_ms=1_500)) == 1

    words_json.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "clip_id": clip_id,
                "duration_ms": 1_500,
                "fps": 25.0,
                "width": 1080,
                "height": 1920,
                "sub_engine": "skia",
                "style_preset": "viral_gold",
                "cold_open_end_ms": 310,
                "hard_breaks_ms": [310],
                "words": [
                    {"idx": 0, "w": "سڵاو", "start_ms": 100, "end_ms": 300, "conf": 0.99},
                    {"idx": 1, "w": "مانگە", "start_ms": 320, "end_ms": 520, "conf": 0.96},
                ],
                "locked_crops": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    observed_state: dict[str, Any] = {}

    def _spy_render_subtitles(
        self: DefaultV8SubtitleRenderer,
        *,
        words: Any,
        script: DirectorScript,
        clip_duration_ms: int,
        out_dir: Path,
        engine: Any,
    ) -> SubtitleArtifact:
        observed_state["cold_open_end_ms"] = self._cold_open_end_ms
        observed_state["hard_breaks_ms"] = self._hard_breaks_ms
        ov = out_dir / f"{script.clip_id}.v8.overlay.mov"
        ov.write_bytes(b"ov")
        ass = out_dir / f"{script.clip_id}.v8.ass"
        ass.write_text("[Script Info]\n", encoding="utf-8")
        return SubtitleArtifact(engine=engine, ass_path=ass, overlay_path=ov, chunk_count=2)

    monkeypatch.setattr(DefaultV8SubtitleRenderer, "render_subtitles", _spy_render_subtitles)
    monkeypatch.setattr(
        "hawedit.v8.compiler.composite_subtitle_overlay_onto_clean_base",
        lambda _c, _ov, out, **_kw: (out.write_bytes(b"remuxed"), out)[1],
    )
    monkeypatch.setattr(
        "hawedit.v8.delivery_pack.extract_v8_cover_png",
        lambda _m, out_png, **_kw: (out_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16), out_png)[
            1
        ],
    )

    res = remux_v8_clip_subtitles(
        mp4,
        [WordRepair(1, "مانگە", "مانگ", "fix")],
        enable_grill=False,
    )
    assert observed_state["cold_open_end_ms"] == 310
    assert observed_state["hard_breaks_ms"] == (310,)

    srt_text = res.srt_path.read_text(encoding="utf-8")
    assert "سڵاو" in srt_text and "مانگ" in srt_text
    assert "سڵاو مانگ" not in srt_text  # hard break split the caption across the 310ms seam

    rewritten_meta = json.loads(words_json.read_text(encoding="utf-8"))
    assert rewritten_meta["cold_open_end_ms"] == 310
    assert rewritten_meta["hard_breaks_ms"] == [310]


def test_remux_subs_preserves_localized_social_zip_variants_and_blocks_zip_slip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix #9: .v8.social.zip keeps safe localized variants and blocks zip-slip paths."""
    assert _safe_social_zip_member("captions.ar.draft.srt") == PurePosixPath(
        "captions.ar.draft.srt"
    )
    assert _safe_social_zip_member("locales/ar/captions.srt") == PurePosixPath(
        "locales/ar/captions.srt"
    )
    for unsafe in (
        "../evil.txt",
        "sub/../evil.txt",
        "/abs/path",
        "a\\b",
        "C:evil.txt",
        "C:/evil.txt",
        ".",
        "dir/",
        "bad\x00name",
        "",
    ):
        assert _safe_social_zip_member(unsafe) is None

    clip_id = "zip-r01"
    clip_dir = tmp_path / "nested"
    clip_dir.mkdir()
    mp4 = clip_dir / f"{clip_id}.v8.mp4"
    clean = clip_dir / f"{clip_id}.v8.clean.mp4"
    words_json = clip_dir / f"{clip_id}.words.json"
    script_json = clip_dir / f"{clip_id}.director.json"
    social_zip = clip_dir / f"{clip_id}.v8.social.zip"

    mp4.write_bytes(b"orig-mp4")
    clean.write_bytes(b"clean-base")
    script_json.write_text(
        DirectorScript(clip_id=clip_id, hook_title_ckb="سڵاو").to_json(indent=2),
        encoding="utf-8",
    )
    words_json.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "clip_id": clip_id,
                "duration_ms": 1_500,
                "fps": 25.0,
                "width": 1080,
                "height": 1920,
                "sub_engine": "skia",
                "style_preset": "viral_gold",
                "words": [{"idx": 0, "w": "مانگە", "start_ms": 100, "end_ms": 500, "conf": 0.99}],
                "locked_crops": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with zipfile.ZipFile(social_zip, "w") as zf:
        zf.writestr("reel.mp4", b"old-reel")
        zf.writestr("captions.ckb.srt", "old-srt")
        zf.writestr("cover.png", b"old-cover")
        zf.writestr("post.txt", "Custom preserved post\n")
        zf.writestr("captions.ar.draft.srt", "1\n00:00:00,100 --> 00:00:00,500\nمرحبا\n")
        zf.writestr("../evil.txt", b"zip-slip-payload")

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
            ov = out_dir / f"{script.clip_id}.v8.overlay.mov"
            ov.write_bytes(b"ov")
            ass = out_dir / f"{script.clip_id}.v8.ass"
            ass.write_text("[Script Info]\n", encoding="utf-8")
            return SubtitleArtifact(engine=engine, ass_path=ass, overlay_path=ov, chunk_count=1)

    monkeypatch.setattr(
        "hawedit.v8.compiler.composite_subtitle_overlay_onto_clean_base",
        lambda _c, _ov, out, **_kw: (out.write_bytes(b"remuxed"), out)[1],
    )
    monkeypatch.setattr(
        "hawedit.v8.delivery_pack.extract_v8_cover_png",
        lambda _m, out_png, **_kw: (out_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16), out_png)[
            1
        ],
    )

    res = remux_v8_clip_subtitles(
        mp4,
        [WordRepair(0, "مانگە", "مانگ", "fix")],
        enable_grill=False,
        subtitle_renderer=_FakeSub(),
    )
    assert res.social_zip_path == social_zip
    with zipfile.ZipFile(social_zip, "r") as zf:
        names = set(zf.namelist())
        assert "captions.ar.draft.srt" in names
        assert zf.read("captions.ar.draft.srt").decode("utf-8").strip().endswith("مرحبا")
        assert "../evil.txt" not in names
    assert not (tmp_path / "evil.txt").exists()


def test_sound_design_stem_normalization_caps_sparse_impulse_peak_headroom(tmp_path: Path) -> None:
    """Fix #10: high-crest sparse impulse WAV stems stay <= 0.35 peak instead of clipping."""
    sr = 16_000
    samples = [0.0] * sr
    # 4 full-scale spikes out of 16,000 samples -> tiny RMS (~0.015), naive RMS gain > 3.3x!
    for i in (1_000, 1_001, 8_000, 8_001):
        samples[i] = 0.95
    stem = _write_pcm16_wav(tmp_path / "impulse_stem.wav", samples, sample_rate=sr)

    loaded = _load_pcm_wav_mono_float(stem, sr)
    peak_loaded = max(abs(x) for x in loaded)
    assert 0.34 <= peak_loaded <= 0.35 + 1e-3

    out_wav = write_cinema_sfx_wav(
        tmp_path / "impulse_bed.wav",
        duration_ms=3_000,
        sample_rate=sr,
        include_hook_thump=False,
        music_stem_path=stem,
    )
    with wave.open(str(out_wav), "rb") as wf:
        pcm = array.array("h")
        pcm.frombytes(wf.readframes(wf.getnframes()))
    peak_out = max(abs(s) / 32768.0 for s in pcm)
    assert 0.30 <= peak_out <= 0.35 + 2e-3


def test_select_local_vlm_device_rejects_negative_index_and_missing_telemetry() -> None:
    """Fix #11: select_local_vlm_device rejects negative GPU index and empty VRAM telemetry."""
    with pytest.raises(VisualAwareError, match="negative index"):
        select_local_vlm_device("cuda:-1", free_vram_by_gpu={0: 12_000})

    with pytest.raises(VisualAwareError, match="no GPU telemetry"):
        select_local_vlm_device(
            "cuda:0",
            min_free_mib=MIN_LOCAL_VLM_FREE_VRAM_MIB,
            free_vram_by_gpu={},
        )

    assert select_local_vlm_device("cuda:0", min_free_mib=0, free_vram_by_gpu={}) == "cuda:0"


def test_omni_http_parse_aligned_words_preserves_canonical_expected_tokens() -> None:
    """Fix #12: _parse_aligned_words keeps canonical expected_tokens verbatim as Word.w."""
    payload = {
        "words": [
            {"word": "سلاو", "start": 0.10, "end": 0.45, "confidence": 0.97},
            {"word": "MUTATED_ASCII_TOKEN", "start": 0.50, "end": 1.20, "confidence": 0.93},
        ]
    }
    parsed = _parse_aligned_words(
        payload,
        expected_tokens=["سڵاو،", "کوردستان!"],
        seg_start_ms=1_000,
        seg_end_ms=3_000,
    )
    assert [w.w for w in parsed] == ["سڵاو،", "کوردستان!"]
    assert [(w.start_ms, w.end_ms) for w in parsed] == [(1_100, 1_450), (1_500, 2_200)]


def test_split_span_on_pcm_silences_protects_laughter_intervals_while_splitting_unprotected() -> (
    None
):
    """Fix #13: protected laughter/reaction intervals are never split by PCM silence trimmer."""
    sr = 16_000
    total_samples = sr * 4
    samples = [
        int(10_000 * math.sin(2.0 * math.pi * 240.0 * (i / sr))) for i in range(total_samples)
    ]
    # Two identical 600ms zero-amplitude silence troughs: Gap A [1000..1600], Gap B [2400..3000].
    for i in range(int(1.0 * sr), int(1.6 * sr)):
        samples[i] = 0
    for i in range(int(2.4 * sr), int(3.0 * sr)):
        samples[i] = 0

    unprotected_spans = _split_span_on_pcm_silences(
        0, 4_000, samples, sr, max_silence_ms=380, protected_intervals_ms=()
    )
    assert len(unprotected_spans) == 3

    protected_spans = _split_span_on_pcm_silences(
        0, 4_000, samples, sr, max_silence_ms=380, protected_intervals_ms=[(1_100, 1_500)]
    )
    assert len(protected_spans) == 2
    # Gap A [1000..1600] stays intact inside span 0, while unprotected Gap B [2400..3000] splits.
    assert protected_spans[0][0] == 0
    assert protected_spans[0][1] >= 2_400
    assert protected_spans[1][0] >= 2_900
    assert protected_spans[1][1] == 4_000


def test_malformed_words_json_revoke_object_url_and_calibration_sha_uniqueness(
    tmp_path: Path,
) -> None:
    """Fix #14: resilient HTML .words.json + URL.revokeObjectURL + distinct calibration SHAs."""
    # Part A: non-dict .words.json must not crash HTML rendering, and blob URLs are revoked.
    clip_id = "badw-r01"
    pack = _make_review_pack(tmp_path, clip_id)
    words_json = tmp_path / f"{clip_id}.words.json"
    words_json.write_text(json.dumps(["not", "a", "dict"]), encoding="utf-8")

    html_out = write_client_review_html([pack], tmp_path / "review_nondict.html")
    html_text = html_out.read_text(encoding="utf-8")
    assert 'class="word-chip"' not in html_text
    assert "URL.revokeObjectURL" in html_text

    # Dict .words.json with mixed malformed word entries also renders safely without crashing.
    words_json.write_text(
        json.dumps(
            {
                "clip_id": clip_id,
                "words": [
                    "not-a-dict",
                    {"idx": True, "w": "bool-idx", "start_ms": 100},
                    {"idx": -1, "w": "neg-idx", "start_ms": 100},
                    {"idx": 0, "w": "سڵاو", "start_ms": "nan"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    html_mixed = write_client_review_html([pack], tmp_path / "review_mixed.html").read_text(
        encoding="utf-8"
    )
    assert 'data-idx="0"' in html_mixed
    assert 'data-seek="0.00"' in html_mixed
    assert "bool-idx" not in html_mixed
    assert "URL.revokeObjectURL" in html_mixed

    # Part B: empty and duplicate source_clip_shas give accurate distinct-SHA RetentionLoopError.
    mults = dict.fromkeys(CALIBRATION_WEIGHT_KEYS, 1.0)
    empty_shas_path = tmp_path / "cal_empty_shas.json"
    empty_shas_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "sample_count": 10,
                "multipliers": mults,
                "source_clip_shas": [],
                "generated_at": "2026-11-30T12:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RetentionLoopError) as exc_empty:
        RetentionCalibrationProfile.load(empty_shas_path)
    assert "distinct source_clip_shas" in str(exc_empty.value)
    assert "sample_count=10" in str(exc_empty.value)
    assert "must be a list" not in str(exc_empty.value)

    dup_shas_path = tmp_path / "cal_dup_shas.json"
    dup_shas_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "sample_count": 10,
                "multipliers": mults,
                "source_clip_shas": ["a" * 64] * 10,
                "generated_at": "2026-11-30T12:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RetentionLoopError, match="only 1 distinct source_clip_shas"):
        RetentionCalibrationProfile.load(dup_shas_path)

    case_dup_shas = [f"{i:064x}" for i in range(1, 10)] + [f"{1:064X}"]
    case_dup_path = tmp_path / "cal_case_dup_shas.json"
    case_dup_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "sample_count": 10,
                "multipliers": mults,
                "source_clip_shas": case_dup_shas,
                "generated_at": "2026-11-30T12:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RetentionLoopError, match="only 9 distinct source_clip_shas"):
        RetentionCalibrationProfile.load(case_dup_path)


# ---------------------------------------------------------------------------
# V22 Round-2 Adversarial Review Regressions (#11 / #15 / #16 / #17, D-401)
# ---------------------------------------------------------------------------


def test_remux_subs_stages_ass_and_overlay_and_rejects_libass_before_render(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round-2 Medium #2: reject libass pre-render; preserve .v8.ass/.overlay.mov on failure."""
    clip_id = "stage-r02"
    mp4 = tmp_path / f"{clip_id}.v8.mp4"
    clean = tmp_path / f"{clip_id}.v8.clean.mp4"
    ass_pub = tmp_path / f"{clip_id}.v8.ass"
    ov_pub = tmp_path / f"{clip_id}.v8.overlay.mov"
    words_json = tmp_path / f"{clip_id}.words.json"
    script_json = tmp_path / f"{clip_id}.director.json"

    mp4.write_bytes(b"orig-mp4-bytes")
    clean.write_bytes(b"clean-base-bytes")
    ass_pub.write_bytes(b"original-published-ass")
    ov_pub.write_bytes(b"original-published-overlay")
    script_json.write_text(
        DirectorScript(clip_id=clip_id, hook_title_ckb="سڵاو").to_json(indent=2),
        encoding="utf-8",
    )

    def _write_words_meta(sub_engine: str) -> None:
        words_json.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "clip_id": clip_id,
                    "duration_ms": 2_000,
                    "fps": 25.0,
                    "width": 1080,
                    "height": 1920,
                    "sub_engine": sub_engine,
                    "style_preset": "viral_gold",
                    "words": [
                        {"idx": 0, "w": "مانگە", "start_ms": 100, "end_ms": 500, "conf": 0.98},
                    ],
                    "locked_crops": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    # 1. sub_engine="libass" must fail BEFORE rendering or touching out_dir.
    _write_words_meta("libass")

    class _ForbidRenderSub:
        def render_subtitles(self, **_kw: Any) -> SubtitleArtifact:
            raise AssertionError("render_subtitles must not be called for sub_engine='libass'")

    with pytest.raises(V8CompileError, match="overlay-capable"):
        remux_v8_clip_subtitles(
            mp4,
            [WordRepair(0, "مانگە", "مانگ", "fix")],
            subtitle_renderer=_ForbidRenderSub(),
        )
    assert ass_pub.read_bytes() == b"original-published-ass"
    assert ov_pub.read_bytes() == b"original-published-overlay"

    # 2. On grill failure, pre-existing .v8.ass and .v8.overlay.mov bytes remain intact.
    _write_words_meta("skia")
    render_dirs: list[Path] = []

    class _StagedSub:
        def render_subtitles(
            self,
            *,
            words: Any,
            script: DirectorScript,
            clip_duration_ms: int,
            out_dir: Path,
            engine: Any,
        ) -> SubtitleArtifact:
            render_dirs.append(out_dir)
            ov = out_dir / f"{script.clip_id}.v8.overlay.mov"
            ov.write_bytes(b"new-staged-overlay")
            ass = out_dir / f"{script.clip_id}.v8.ass"
            ass.write_bytes(b"new-staged-ass")
            return SubtitleArtifact(engine=engine, ass_path=ass, overlay_path=ov, chunk_count=1)

    monkeypatch.setattr(
        "hawedit.v8.compiler.composite_subtitle_overlay_onto_clean_base",
        lambda _c, _ov, out, **_kw: (out.write_bytes(b"new-remuxed-mp4"), out)[1],
    )
    monkeypatch.setattr(
        "hawedit.v8.compiler.grill_rendered_v8_video",
        lambda *_a, **_kw: (_ for _ in ()).throw(ReelQualityError("grill fail")),
    )

    with pytest.raises(ReelQualityError, match="grill fail"):
        remux_v8_clip_subtitles(
            mp4,
            [WordRepair(0, "مانگە", "مانگ", "fix")],
            enable_grill=True,
            subtitle_renderer=_StagedSub(),
        )
    assert render_dirs and render_dirs[0] != tmp_path
    assert mp4.read_bytes() == b"orig-mp4-bytes"
    assert ass_pub.read_bytes() == b"original-published-ass"
    assert ov_pub.read_bytes() == b"original-published-overlay"
    assert not list(tmp_path.glob(".rmx_*"))
    assert not list(tmp_path.glob(f".{clip_id}_remux_sub_*"))

    # 3. On success, .v8.ass is atomically promoted alongside the new MP4.
    monkeypatch.setattr(
        "hawedit.v8.delivery_pack.extract_v8_cover_png",
        lambda _m, out_png, **_kw: (out_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16), out_png)[
            1
        ],
    )
    res = remux_v8_clip_subtitles(
        mp4,
        [WordRepair(0, "مانگە", "مانگ", "fix")],
        enable_grill=False,
        subtitle_renderer=_StagedSub(),
    )
    assert res.mp4_path.read_bytes() == b"new-remuxed-mp4"
    assert ass_pub.read_bytes() == b"new-staged-ass"


def test_remux_subs_validates_words_json_metadata_and_defaults_null_hook_y(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round-2 Medium #3: malformed .words.json metadata raises V8CompileError; null hook_y=140."""
    clip_id = "meta-r02"
    mp4 = tmp_path / f"{clip_id}.v8.mp4"
    clean = tmp_path / f"{clip_id}.v8.clean.mp4"
    words_json = tmp_path / f"{clip_id}.words.json"
    script_json = tmp_path / f"{clip_id}.director.json"

    mp4.write_bytes(b"orig-mp4")
    clean.write_bytes(b"clean-base")
    script_json.write_text(
        DirectorScript(clip_id=clip_id, hook_title_ckb="سڵاو").to_json(indent=2),
        encoding="utf-8",
    )

    def _base_meta(**overrides: Any) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "schema_version": 1,
            "clip_id": clip_id,
            "duration_ms": 2_000,
            "fps": 25.0,
            "width": 1080,
            "height": 1920,
            "sub_engine": "skia",
            "style_preset": "viral_gold",
            "words": [{"idx": 0, "w": "مانگە", "start_ms": 100, "end_ms": 500, "conf": 0.99}],
            "locked_crops": [],
        }
        doc.update(overrides)
        return doc

    bad_overrides: list[dict[str, Any]] = [
        {"fps": "nan"},
        {"fps": 0},
        {"duration_ms": 0},
        {"duration_ms": True},
        {"width": True},
        {"height": -10},
        {"source_width": "bad"},
        {"locked_crops": [{}]},
        {"split_screen_windows_ms": [[True, 1_000]]},
        {"hook_y_top_px": "inf"},
    ]
    for override in bad_overrides:
        words_json.write_text(
            json.dumps(_base_meta(**override), ensure_ascii=False), encoding="utf-8"
        )
        with pytest.raises(V8CompileError):
            remux_v8_clip_subtitles(
                mp4, [WordRepair(0, "مانگە", "مانگ", "fix")], enable_grill=False
            )

    # Valid JSON with hook_y_top_px: null must succeed and default to 140.0 on renderer.
    words_json.write_text(
        json.dumps(_base_meta(hook_y_top_px=None), ensure_ascii=False), encoding="utf-8"
    )
    seen_hook_y: list[float] = []

    def _spy_render(
        self: DefaultV8SubtitleRenderer,
        *,
        words: Any,
        script: DirectorScript,
        clip_duration_ms: int,
        out_dir: Path,
        engine: Any,
    ) -> SubtitleArtifact:
        seen_hook_y.append(self._hook_y_top_px)
        ov = out_dir / f"{script.clip_id}.v8.overlay.mov"
        ov.write_bytes(b"ov")
        ass = out_dir / f"{script.clip_id}.v8.ass"
        ass.write_text("[Script Info]\n", encoding="utf-8")
        return SubtitleArtifact(engine=engine, ass_path=ass, overlay_path=ov, chunk_count=1)

    monkeypatch.setattr(DefaultV8SubtitleRenderer, "render_subtitles", _spy_render)
    monkeypatch.setattr(
        "hawedit.v8.compiler.composite_subtitle_overlay_onto_clean_base",
        lambda _c, _ov, out, **_kw: (out.write_bytes(b"remuxed"), out)[1],
    )
    monkeypatch.setattr(
        "hawedit.v8.delivery_pack.extract_v8_cover_png",
        lambda _m, out_png, **_kw: (out_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16), out_png)[
            1
        ],
    )

    remux_v8_clip_subtitles(mp4, [WordRepair(0, "مانگە", "مانگ", "fix")], enable_grill=False)
    assert seen_hook_y == [140.0]


def test_render_clip_burn_subtitles_false_reports_honest_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round-2 Medium #4: render_clip(..., burn_subtitles=False) sets captions_burned_in=False."""
    clip = _make_renderable_clip_for_provenance()
    source = tmp_path / "source.mp4"
    source.write_bytes(b"fake-source")
    ass_path = tmp_path / "captions.ass"
    ass_path.write_text(
        build_ass((Sentence(words=(Word("سڵاو", 0, 800, 0.95),), complete=True),)),
        encoding="utf-8",
    )
    fonts_dir = tmp_path / "fonts"
    fonts_dir.mkdir()

    recorded_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if "-version" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="ffmpeg version 8.1.1-fake\n", stderr=""
            )
        if "-buildconf" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="--enable-libass\n", stderr="")
        recorded_cmds.append(list(cmd))
        Path(cmd[-1]).write_bytes(b"encoded-mp4-bytes")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr("hawedit.render.subprocess.run", _fake_run)
    monkeypatch.setattr("hawedit.render.assert_rtl_stack", lambda *_a, **_kw: None)
    monkeypatch.setattr("hawedit.render.linked_libraries", lambda *_a, **_kw: ())
    monkeypatch.setattr("hawedit.render.encoder_available", lambda *_a, **_kw: True)
    monkeypatch.setattr("hawedit.render.assert_ass_fonts_cover_kurdish", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        "hawedit.render.probe_duration_ms",
        lambda path, *_a, **_kw: 10_000 if path == source else (clip.out_ms - clip.in_ms),
    )
    monkeypatch.setattr("hawedit.render.frame_rate", lambda *_a, **_kw: 25.0)
    monkeypatch.setattr("hawedit.render.frame_duration_ms", lambda *_a, **_kw: 40.0)

    res_clean = render_clip(
        clip,
        source,
        ass_path,
        fonts_dir,
        tmp_path / "clean.mp4",
        640,
        360,
        encoder=Encoder.X264,
        ffmpeg=tmp_path / "fake-ffmpeg",
        burn_subtitles=False,
    )
    assert res_clean.captions_burned_in is False
    assert recorded_cmds and "ass=" not in " ".join(recorded_cmds[-1])

    res_burned = render_clip(
        clip,
        source,
        ass_path,
        fonts_dir,
        tmp_path / "burned.mp4",
        640,
        360,
        encoder=Encoder.X264,
        ffmpeg=tmp_path / "fake-ffmpeg",
        burn_subtitles=True,
    )
    assert res_burned.captions_burned_in is True
    assert "ass=" in " ".join(recorded_cmds[-1])


def test_non_semantic_reaction_span_remapping_and_spliced_audio_proofread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round-2 Medium #5: non-semantic reaction remapping and spliced audio proofread WAV."""
    # Part A1: assembly-span remapping (reordered cold-open + body) preserves kind & coordinates.
    s_co = Sentence(words=(Word("کۆتایی", 2_000, 2_500, 0.99),), complete=True)
    s_body = Sentence(words=(Word("سڵاو", 0, 500, 0.99),), complete=True)
    spans = (
        AssemblySpan(
            span_index=0,
            source_in_ms=2_000,
            source_out_ms=3_500,
            duration_ms=1_500,
            sentences=(s_co,),
            role="cold_open",
        ),
        AssemblySpan(
            span_index=1,
            source_in_ms=0,
            source_out_ms=1_500,
            duration_ms=1_500,
            sentences=(s_body,),
            role="body",
        ),
    )
    remapped = _remap_reaction_spans_to_assembly_spans(
        [(500, 1_200, "laughter"), (2_500, 3_200, "reaction_burst")],
        spans,
        clip_in_ms=0,
    )
    assert remapped == ((500, 1_200, "reaction_burst"), (2_000, 2_700, "laughter"))

    # Part A2: _prepare_real_timeline remaps raw reaction spans across silence tightening.
    src_mp4 = tmp_path / "ep.mp4"
    src_mp4.write_bytes(b"mp4")
    prep_work = tmp_path / "prep_work"
    prep_work.mkdir()
    clip_words = (
        Word("سڵاو", 100, 600, 0.99),
        Word("کوردستان", 2_000, 2_500, 0.99),
        Word("جوانە", 3_200, 3_700, 0.99),
    )
    monkeypatch.setattr("hawedit.v8.compiler._resolve_ffmpeg", lambda _f: Path("ffmpeg"))
    monkeypatch.setattr("hawedit.v8.compiler._probe_video_dims", lambda *_a, **_kw: (1280, 720))
    monkeypatch.setattr("hawedit.v8.compiler.frame_rate", lambda *_a, **_kw: 25.0)
    monkeypatch.setattr("hawedit.v8.compiler.probe_duration_ms", lambda *_a, **_kw: 10_000)
    monkeypatch.setattr(
        "hawedit.v8.compiler._extract_clip_wav",
        lambda _s, _i, _o, dst, **_kw: (dst.write_bytes(b"raw-wav"), dst)[1],
    )
    monkeypatch.setattr(
        "hawedit.v8.compiler._extract_clip_proxy",
        lambda _s, _i, _o, dst, **_kw: (dst.write_bytes(b"proxy"), dst)[1],
    )
    monkeypatch.setattr("hawedit.v8.compiler.tighten_ctc_word_onsets", lambda w, _wav: tuple(w))
    monkeypatch.setattr(
        "hawedit.v8.compiler._tighten_internal_word_silences", lambda w, _wav: tuple(w)
    )
    monkeypatch.setattr(
        "hawedit.v8.compiler.detect_laughter_and_reaction_spans",
        lambda _wav, _w: (
            ReactionAudioSpan(start_ms=2_550, end_ms=3_150, kind="laughter", score=2.1),
        ),
    )
    monkeypatch.setattr(
        "hawedit.v8.compiler.detect_voiced_hesitation_spans",
        lambda *_a, **_kw: (),
    )
    monkeypatch.setattr("hawedit.v8.compiler.detect_exact_shot_cuts_ms", lambda *_a, **_kw: ())
    monkeypatch.setattr(
        "hawedit.v8.compiler._build_spliced_director_proxy",
        lambda _s, *, out_mp4, **_kw: (out_mp4.write_bytes(b"spliced-proxy"), out_mp4)[1],
    )
    prepared_sil = _prepare_real_timeline(
        source_mp4=src_mp4,
        clip_in_ms=0,
        clip_out_ms=4_000,
        clip_words=clip_words,
        work_dir=prep_work,
        config=V8CompileConfig(
            director_backend="local-omni",
            local_modality="omni",
            silence_threshold_ms=420,
            silence_target_gap_ms=140,
            cold_open=False,
            condense=False,
            enable_audio_proofread=True,
            ffmpeg=Path("ffmpeg"),
        ),
        explicit_shot_cuts_ms=(),
        explicit_jump_cuts_ms=(),
    )
    assert prepared_sil.silence_plan is not None
    assert prepared_sil.silence_plan.total_removed_ms > 0
    assert prepared_sil.director_proxy_mp4 is not None
    assert prepared_sil.clip_wav_path.name == "clip_16k.wav"
    assert len(prepared_sil.effective_reaction_spans) == 1
    remapped_s, remapped_e, remapped_kind = prepared_sil.effective_reaction_spans[0]
    assert remapped_kind == "laughter"
    assert remapped_s == 2_550 - prepared_sil.silence_plan.total_removed_ms
    assert remapped_e == 3_150 - prepared_sil.silence_plan.total_removed_ms

    # Part B: compile_v8_clip non-semantic --audio-proofread extracts WAV from director_proxy_mp4
    # and reuses prepared.effective_reaction_spans without re-running raw laughter detection.
    raw_wav = tmp_path / "raw_clip_16k.wav"
    raw_wav.write_bytes(b"raw-unspliced-wav")
    track_proxy = tmp_path / "track_proxy.mp4"
    track_proxy.write_bytes(b"track-proxy")
    spliced_proxy = tmp_path / "director_spliced_proxy.mp4"
    spliced_proxy.write_bytes(b"spliced-proxy")

    fake_prepared = _PreparedTimeline(
        source_width=1280,
        source_height=720,
        source_fps=25.0,
        effective_duration_ms=2_800,
        effective_words=(Word("سڵاو", 100, 600, 0.99), Word("کوردستان", 800, 1_400, 0.99)),
        raw_shot_cuts_ms=(),
        effective_shot_cuts_ms=(),
        effective_jump_cuts_ms=(),
        silence_plan=prepared_sil.silence_plan,
        assembly_spans=None,
        clip_wav_path=raw_wav,
        proxy_mp4_path=track_proxy,
        director_proxy_mp4=spliced_proxy,
        effective_reaction_spans=((420, 960, "laughter"),),
    )

    monkeypatch.setattr("hawedit.v8.compiler._prepare_real_timeline", lambda **_kw: fake_prepared)
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_kw: type(
            "_StubSal",
            (),
            {
                "protected_regions": (),
                "reaction_spans": (),
                "to_dict": lambda self: {
                    "protected_regions": [],
                    "reaction_spans": [],
                    "backends_used": [],
                },
            },
        )(),
    )
    monkeypatch.setattr(
        "hawedit.v8.compiler.detect_laughter_and_reaction_spans",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            AssertionError("compile_v8_clip must not re-run laughter detection on raw clip_wav")
        ),
    )

    class _DummyDir:
        def direct_clip(self, **_kw: Any) -> DirectorScript:
            return DirectorScript(clip_id="m5-r01", hook_title_ckb="سڵاو کوردستان")

    monkeypatch.setattr("hawedit.v8.compiler.create_director_brain", lambda *_a, **_kw: _DummyDir())

    extracted_calls: list[tuple[Path, Path]] = []

    def _fake_extract_wav(media_path: Path, out_wav: Path, *, ffmpeg: Path) -> Path:
        extracted_calls.append((media_path, out_wav))
        out_wav.write_bytes(b"spliced-proofread-wav")
        return out_wav

    monkeypatch.setattr("hawedit.v8.compiler._extract_wav_from_media", _fake_extract_wav)

    polish_wavs: list[Path | None] = []

    def _spy_polish(*_args: Any, **kwargs: Any) -> Any:
        polish_wavs.append(kwargs.get("audio_wav"))
        raise EditorialPolishError("sentinel_stop_after_capture")

    monkeypatch.setattr("hawedit.v8.editorial_polish.polish_clip_editorial_ckb", _spy_polish)

    class _FakeTracker:
        def plan_locked_crops(self, **_kw: Any) -> tuple[LockedCropWindow, ...]:
            return (LockedCropWindow(0, 2_800, 640, 300, 240, 1),)

    out_dir = tmp_path / "compile_out"
    with pytest.raises(V8CompileError, match="sentinel_stop_after_capture"):
        compile_v8_clip(
            source_mp4=src_mp4,
            clip_id="m5-r01",
            clip_in_ms=0,
            clip_out_ms=4_000,
            words=clip_words,
            out_dir=out_dir,
            config=V8CompileConfig(
                director_backend="local-omni",
                local_modality="omni",
                enable_audio_proofread=True,
                enable_local_vlm=False,
                enable_grill=False,
                ffmpeg=Path("ffmpeg"),
            ),
            speaker_tracker=_FakeTracker(),
        )

    assert len(extracted_calls) == 1
    assert extracted_calls[0][0] == spliced_proxy
    assert extracted_calls[0][1].name == "proofread_effective_16k.wav"
    assert polish_wavs == [extracted_calls[0][1]]
    assert polish_wavs[0] != raw_wav
    visual_doc = json.loads((out_dir / "m5-r01.visual.json").read_text(encoding="utf-8"))
    assert visual_doc["reaction_intervals_ms"] == [
        {"start_ms": 420, "end_ms": 960, "label": "laughter"}
    ]


def test_round2_low_hardening_omni_asr_and_retention_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round-2 Low #2-#5: blank align URLs, null ASR text, direct SHA check, list manifest."""
    # Low #2: blank align_endpoints must fail-stop with OmniHttpAsrError.
    for bad_align in (("",), ("   ",), ("/",)):
        with pytest.raises(OmniHttpAsrError, match="blank"):
            _resolve_endpoint_pairs(("http://127.0.0.1:8000",), align_endpoints=bad_align)

    # Low #3: JSON {"text": null} or null word tokens never materialize literal "None".
    assert (
        _parse_segment_words(
            {"text": None, "words": [{"word": None, "start": 0.1, "end": 0.5}]}, 0, 1_000
        )
        == []
    )
    src = tmp_path / "ep_null.mp4"
    src.write_bytes(b"fake-mp4")
    monkeypatch.setattr("hawedit.v8.omni_http_asr.find_ffmpeg", lambda: Path("ffmpeg"))
    monkeypatch.setattr(
        "hawedit.v8.omni_http_asr.extract_audio",
        lambda _s, dst, **_kw: _write_pcm16_wav(dst, [0.05] * (16_000 * 2), sample_rate=16_000),
    )
    monkeypatch.setattr(
        "hawedit.v8.omni_http_asr.detect_speech", lambda *_a, **_kw: [SpeechSegment(0, 1_500)]
    )
    align_called = False

    def _null_text_transport(url: str, _body: bytes | None, _headers: Any) -> tuple[int, bytes]:
        nonlocal align_called
        if url.endswith("/align"):
            align_called = True
            return 200, json.dumps({"words": [{"word": "None", "start": 0.1, "end": 0.5}]}).encode()
        return 200, json.dumps({"text": None}).encode("utf-8")

    with pytest.raises(OmniHttpAsrError, match="zero words"):
        transcribe_episode_via_omni_http(
            src,
            tmp_path / "work_null",
            endpoints=("http://127.0.0.1:8000|http://127.0.0.1:8003",),
            ffmpeg=Path("ffmpeg"),
            transport=_null_text_transport,
        )
    assert align_called is False

    # Low #4: RetentionCalibrationProfile.__post_init__ rejects non-64-hex SHAs directly.
    with pytest.raises(RetentionLoopError, match="64-hex"):
        RetentionCalibrationProfile(
            sample_count=10,
            multipliers=dict.fromkeys(CALIBRATION_WEIGHT_KEYS, 1.0),
            source_clip_shas=tuple(f"not-a-sha-{i}" for i in range(10)),
            generated_at="2026-11-30T12:00:00Z",
        )

    # Low #5: non-mapping top-level manifest JSON ([]) raises RetentionLoopError.
    list_manifest = tmp_path / "list_manifest.json"
    list_manifest.write_text("[]", encoding="utf-8")
    with pytest.raises(RetentionLoopError, match="must be a JSON object"):
        extract_manifest_features([list_manifest])
