"""V22 Master Video Maker (D-401) verification tests across all 5 research pillars."""

from __future__ import annotations

import array
import json
import math
import threading
import time
import wave
from pathlib import Path
from typing import Any

import pytest

from hawedit.audio_signals import detect_laughter_and_reaction_spans
from hawedit.ingest import SpeechSegment
from hawedit.silence import plan_silence_tightening
from hawedit.sound_design import write_cinema_sfx_wav
from hawedit.transcripts import Word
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
    LockedCropWindow,
    SubtitleArtifact,
    V8CompileConfig,
    V8CompileError,
    parse_word_fix_specs,
    remux_v8_clip_subtitles,
)
from hawedit.v8.delivery_pack import ClientDeliveryPack, write_client_review_html
from hawedit.v8.editorial_polish import EditorialPolishError, polish_clip_editorial_ckb
from hawedit.v8.episode import V8EpisodeConfig, V8EpisodeError
from hawedit.v8.omni_http_asr import (
    OmniHttpAsrError,
    parse_asr_endpoint_spec,
    transcribe_episode_via_omni_http,
)
from hawedit.v8.retention_loop import (
    CALIBRATION_MAX_MULT,
    CALIBRATION_MIN_MULT,
    CALIBRATION_WEIGHT_KEYS,
    RetentionCalibrationProfile,
    RetentionLoopError,
    fit_bounded_calibration_profile,
    ingest_blind_ballots,
    ingest_platform_metrics,
)
from hawedit.v8.schema import DirectorScript, WordRepair
from hawedit.v8.story_editor import (
    MultiCutStoryRecipe,
    VisualCue,
    WordSpan,
    compile_story_to_assembly_spans,
    format_episode_transcript_dom,
)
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

    b_items, _ = resolve_visual_cues_to_broll(
        cues,
        word_map,
        duration_ms=35_000,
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
    # Only kitchen_bread clears 0.80, and server_rack is stopped by max_broll_items=1.
    assert len(b_items) == 1
    assert b_items[0].path == img2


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
