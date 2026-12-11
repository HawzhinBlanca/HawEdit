"""Regression suite for all 14 repro-proven media/timing bugs (Bug-Hunt Track 1)."""

from __future__ import annotations

import json
import math
import struct
import subprocess
import types
import wave
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from hawedit import reframe as reframe_mod
from hawedit import render as render_mod
from hawedit.assembly import AssemblySpan, assembled_splice_filter
from hawedit.audio_craft import (
    assemble_seamless_dialogue_wav,
    blend_audio_splice,
    wpe_dereverb_numpy,
)
from hawedit.boundary import Boundary
from hawedit.captions import build_ass, ffprobe_for, find_ffmpeg
from hawedit.clip import (
    Clip,
    ClipTranscript,
    DiscoveryPath,
    Editorial,
    Output,
    Provenance,
    Qc,
)
from hawedit.diarization import Segment
from hawedit.ingest import IngestError
from hawedit.reframe import (
    MotionSpeakerTracker,
    OpenCvFaceTracker,
    _load_yunet_detector,
    extract_blink_and_saccade_anchors,
    track_salient_non_face_roi,
)
from hawedit.render import (
    BRollItem,
    Encoder,
    Reframe,
    RenderError,
    _probe_video_stream_duration_ms,
    _top_pip_geometry,
    assert_encoded_span,
    blurred_fill_filter,
    build_broll_overlay_clause,
    render_clip,
)
from hawedit.sentences import Sentence
from hawedit.transcripts import AsrProvenance, Word
from hawedit.v8 import episode_proxy as proxy_mod
from hawedit.v8.asd import LockedShotCrop, snap_locked_crops_to_cuts
from hawedit.v8.color_harmony import (
    ColorHarmonyError,
    _cached_mask_matches,
    ensure_rounded_rect_alpha_mask_png,
    sample_video_rgb_keyframes,
)
from hawedit.v8.episode_proxy import (
    EpisodeProxyError,
    build_or_load_episode_proxy,
    clear_cuda_hwdecode_probe_cache,
    probe_cuda_hwdecode_supported,
    slice_proxy_spans_fast,
)
from hawedit.v8.visual_aware import (
    VisualAwareError,
    compute_two_person_split_crops,
    measure_hand_motion_saliency,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FONTS_DIR = REPO_ROOT / "assets" / "fonts"


def _require_ffmpeg() -> Path:
    ff = find_ffmpeg()
    if ff is None:
        pytest.skip("ffmpeg not available")
    return ff


def _make_video(
    ff: Path,
    dest: Path,
    *,
    width: int = 320,
    height: int = 180,
    fps_expr: str = "25",
    duration_s: float = 4.0,
    codec: str = "libx264",
    pix_fmt: str = "yuv420p",
    audio_duration_s: float | None = None,
) -> Path:
    a_dur = duration_s if audio_duration_s is None else audio_duration_s
    cmd = [
        str(ff),
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={width}x{height}:rate={fps_expr}:duration={duration_s}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:sample_rate=48000:duration={a_dur}",
        "-c:v",
        codec,
        "-pix_fmt",
        pix_fmt,
        "-c:a",
        "aac",
        "-ar",
        "48000",
        "-ac",
        "2",
    ]
    if codec == "libx264":
        cmd.extend(["-preset", "ultrafast", "-g", "25"])
    cmd.append(str(dest))
    subprocess.run(cmd, check=True)
    return dest


def _write_wav_i16(path: Path, arr_f64: np.ndarray[Any, Any], sr: int, channels: int) -> Path:
    pcm = np.clip(np.rint(arr_f64 * 32767.0), -32768, 32767).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return path


def _read_wav_f64(path: Path) -> tuple[np.ndarray[Any, Any], int, int]:
    with wave.open(str(path), "rb") as wf:
        sr = wf.getframerate()
        ch = wf.getnchannels()
        raw = wf.readframes(wf.getnframes())
    arr = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0
    if ch > 1:
        arr = arr.reshape(-1, ch)
    return arr, sr, ch


def _sample_clip(clip_id: str, in_ms: int, out_ms: int, duration_ms: int) -> Clip:
    return Clip(
        clip_id=clip_id,
        media_id="src",
        media_sha256="a" * 64,
        in_ms=in_ms,
        out_ms=out_ms,
        discovery_path=DiscoveryPath.VERBAL,
        boundary=Boundary(in_ms, out_ms, in_ms, out_ms, None, None, True, 0.95),
        transcript=ClipTranscript(
            raw_ckb="سڵاو کوردستان",
            norm_ckb="سڵاو کوردستان",
            en_aux=None,
            words=(
                Word("سڵاو", in_ms, in_ms + 1000, 0.99),
                Word("کوردستان", out_ms - 1200, out_ms, 0.99),
            ),
            asr=AsrProvenance(canonical="omniASR_LLM_7B_v2"),
        ),
        editorial=Editorial(
            hook_score=0.9,
            self_contained=True,
            meaning_fidelity=1.0,
            misleading_edit_risk=0.05,
            cultural_landing=0.9,
            narrative_role="payoff",
            judge="gemini-4-carbon",
        ),
        output=Output(
            title_ckb="تاقی",
            description_ckb="تاقی",
            crop_target="9:16",
            caption_style="word_highlight",
            durations=(duration_ms,),
        ),
        qc=Qc(auto_pass=True),
        provenance=Provenance(
            git_commit="fcdeed6",
            revisions_digest="0" * 64,
            judge_prompt_sha256="1" * 64,
            judge_response_id="resp-1",
            thresholds={"min_hook_score": 0.65},
            vad_scene={"scene_threshold": 0.3},
            crop_constants={"vertical_width": 1080},
            ffmpeg={"version": "8.1.1"},
        ),
    )


# ---------------------------------------------------------------------------
# Bug 1: Single combined tpad filter + video-stream duration guard
# ---------------------------------------------------------------------------


def test_bug01_dual_freeze_single_tpad_and_video_stream_duration_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spans = [
        AssemblySpan(
            0,
            500,
            1500,
            1000,
            (Sentence(words=(Word("سڵاو", 500, 1500, 0.99),), complete=True),),
            video_head_freeze_ms=200,
            video_tail_freeze_ms=200,
        ),
        AssemblySpan(
            1,
            2000,
            3200,
            1200,
            (Sentence(words=(Word("کوردستان", 2000, 3200, 0.99),), complete=True),),
            video_head_freeze_ms=200,
            video_tail_freeze_ms=200,
        ),
    ]
    flt = assembled_splice_filter(spans, fps=25.0)
    # Exactly one combined tpad per dual-freeze span (no chained tpad=...,tpad=...).
    assert flt.count("tpad=") == 2
    assert ",tpad=" in flt
    assert "start_mode=clone:start_duration=" in flt
    assert ":stop_mode=clone:stop_duration=" in flt
    assert "tpad=stop_mode=" not in flt

    # assert_encoded_span checks video_measured_ms independently of container measured_ms.
    assert_encoded_span(2200, 2200, 40, video_measured_ms=2200)
    with pytest.raises(RenderError, match="encoded video stream is 2040 ms, shorter than"):
        assert_encoded_span(2200, 2200, 40, video_measured_ms=2040)
    with pytest.raises(RenderError, match="encoded video stream is 2400 ms, longer than"):
        assert_encoded_span(2200, 2200, 40, video_measured_ms=2400)

    # _probe_video_stream_duration_ms edge branches (N/A, non-numeric, non-positive, IngestError).
    monkeypatch.setattr(render_mod, "probe_stream", lambda *_a, **_kw: "N/A")
    assert _probe_video_stream_duration_ms(tmp_path / "x.mp4", Path("ffmpeg")) is None
    monkeypatch.setattr(render_mod, "probe_stream", lambda *_a, **_kw: "not_a_float")
    with pytest.raises(RenderError, match="invalid video stream duration"):
        _probe_video_stream_duration_ms(tmp_path / "x.mp4", Path("ffmpeg"))
    monkeypatch.setattr(render_mod, "probe_stream", lambda *_a, **_kw: "0.0")
    with pytest.raises(RenderError, match="invalid video stream duration"):
        _probe_video_stream_duration_ms(tmp_path / "x.mp4", Path("ffmpeg"))
    monkeypatch.setattr(
        render_mod,
        "probe_stream",
        lambda *_a, **_kw: (_ for _ in ()).throw(IngestError("probe boom")),
    )
    with pytest.raises(RenderError, match="probe boom"):
        _probe_video_stream_duration_ms(tmp_path / "x.mp4", Path("ffmpeg"))
    monkeypatch.undo()

    ff = _require_ffmpeg()
    ffprobe = ffprobe_for(ff)

    # Mismatched container (2.2s audio) vs short video (1.8s) must fail assert_encoded_span
    # AND fail end-to-end inside render_clip when probe_duration_ms is unpatched.
    mismatch_mp4 = _make_video(
        ff, tmp_path / "mismatch.mp4", fps_expr="25", duration_s=1.8, audio_duration_s=2.2
    )
    with pytest.raises(RenderError, match="encoded video stream is .* shorter than"):
        assert_encoded_span(2200, 2200, 40, video=mismatch_mp4, ffmpeg=ff)

    mismatch_bytes = mismatch_mp4.read_bytes()
    real_run = subprocess.run

    def _emit_truncated_video(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[Any]:
        if "-y" in cmd and str(cmd[-1]).endswith(".mp4"):
            Path(cmd[-1]).write_bytes(mismatch_bytes)
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
        return real_run(cmd, **kw)

    src_trunc = _make_video(ff, tmp_path / "src_trunc.mp4", fps_expr="25", duration_s=4.0)
    ass_trunc = tmp_path / "subs_trunc.ass"
    ass_trunc.write_text(
        build_ass(
            (
                Sentence(words=(Word("سڵاو", 0, 1000, 0.99),), complete=True),
                Sentence(words=(Word("کوردستان", 1000, 2200, 0.99),), complete=True),
            ),
            clip_in_ms=0,
            clip_duration_ms=2200,
            fonts_dir=FONTS_DIR,
            ffmpeg=ff,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(subprocess, "run", _emit_truncated_video)
    with pytest.raises(RenderError, match="encoded video stream is 1800 ms, shorter than"):
        render_clip(
            _sample_clip("trunc-vid", 500, 2700, 2200),
            src_trunc,
            ass_trunc,
            FONTS_DIR,
            tmp_path / "out_trunc.mp4",
            source_width=320,
            source_height=180,
            encoder=Encoder.X264,
            reframe=Reframe.STATIC_CENTRE,
            ffmpeg=ff,
            hwdecode="off",
            for_review=True,
        )
    assert not (tmp_path / "out_trunc.mp4").exists()
    monkeypatch.undo()

    # Real FFmpeg render_clip with dual head+tail freeze at 25 & 29.97 fps: zero truncation.
    remapped = (
        Sentence(words=(Word("سڵاو", 0, 1000, 0.99),), complete=True),
        Sentence(words=(Word("کوردستان", 1000, 2200, 0.99),), complete=True),
    )
    for label, fps_expr, expected_frames in (("25", "25", 55), ("29.97", "30000/1001", 66)):
        src = _make_video(ff, tmp_path / f"src_{label}.mp4", fps_expr=fps_expr, duration_s=4.0)
        ass_path = tmp_path / f"subs_{label}.ass"
        ass_path.write_text(
            build_ass(
                remapped,
                clip_in_ms=0,
                clip_duration_ms=2200,
                fonts_dir=FONTS_DIR,
                ffmpeg=ff,
            ),
            encoding="utf-8",
        )
        out_mp4 = tmp_path / f"out_{label}.mp4"
        res = render_clip(
            _sample_clip(f"dual-frz-{label}", 500, 3200, 2200),
            src,
            ass_path,
            FONTS_DIR,
            out_mp4,
            source_width=320,
            source_height=180,
            encoder=Encoder.X264,
            reframe=Reframe.STATIC_CENTRE,
            ffmpeg=ff,
            assembly_spans=spans,
            hwdecode="off",
            for_review=True,
        )
        assert abs(res.measured_duration_ms - 2200) <= 40
        pr = subprocess.run(
            [
                str(ffprobe),
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=duration,nb_frames",
                "-of",
                "json",
                str(out_mp4),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        vstream = json.loads(pr.stdout)["streams"][0]
        assert int(vstream["nb_frames"]) == expected_frames
        assert abs(float(vstream["duration"]) * 1000.0 - 2200.0) <= 40.0


# ---------------------------------------------------------------------------
# Bug 2: wpe_dereverb_numpy numerical stability on DC / clipped / band-limited
# ---------------------------------------------------------------------------


def test_bug02_wpe_dereverb_numpy_no_explosion_on_dc_clipped_and_bandlimited() -> None:
    dc = np.full(16_000, 0.75, dtype=np.float64)
    res_dc = wpe_dereverb_numpy(dc, 16_000)
    assert np.all(np.isfinite(res_dc.pcm))
    assert float(np.max(np.abs(res_dc.pcm))) < 1.2

    clipped_i16 = np.full((8_000, 2), 32767, dtype=np.int16)
    res_clip = wpe_dereverb_numpy(clipped_i16, 8_000)
    assert np.all(np.isfinite(res_clip.pcm))
    assert float(np.max(np.abs(res_clip.pcm))) < 1.5

    t8 = np.arange(8_000, dtype=np.float64) / 8_000.0
    sine_8k = 0.5 * np.sin(2.0 * math.pi * 200.0 * t8)
    res_sine = wpe_dereverb_numpy(sine_8k, 8_000)
    assert np.all(np.isfinite(res_sine.pcm))
    assert float(np.max(np.abs(res_sine.pcm))) < 1.0

    # Clean 200-3500 Hz band-limited speech-like signal (zero DC, 0.100 peak) at 16 kHz.
    rng = np.random.default_rng(42)
    raw = rng.standard_normal(16_000)
    freqs = np.fft.rfftfreq(16_000, d=1.0 / 16_000.0)
    spec = np.fft.rfft(raw)
    spec[(freqs < 200.0) | (freqs > 3500.0)] = 0.0
    speech = np.fft.irfft(spec, n=16_000)
    speech = 0.100 * (speech / float(np.max(np.abs(speech))))
    res_speech = wpe_dereverb_numpy(speech, 16_000)
    assert np.all(np.isfinite(res_speech.pcm))
    assert float(np.max(np.abs(res_speech.pcm))) < 0.25

    # Ultra-short buffer near delay threshold exercises active_mask fallback cleanly.
    short_sig = 0.2 * np.sin(2.0 * math.pi * 300.0 * np.arange(385, dtype=np.float64) / 16_000.0)
    res_short = wpe_dereverb_numpy(short_sig, 16_000, fft_size=512, hop_size=128, delay=3)
    assert res_short.pcm.shape == short_sig.shape
    assert np.all(np.isfinite(res_short.pcm))


# ---------------------------------------------------------------------------
# Bug 3: assemble_seamless_dialogue_wav local vs uniform gain_guard_scope
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Span:
    source_in_ms: int
    source_out_ms: int


def test_bug03_assemble_seamless_dialogue_wav_local_vs_uniform_gain_guard_scope(
    tmp_path: Path,
) -> None:
    sr = 48_000
    t_small = np.arange(sr // 2, dtype=np.float64) / sr

    # 1. Quiet -> scope == "none"
    quiet = 0.1 * np.sin(2.0 * math.pi * 440.0 * t_small)
    r_none = blend_audio_splice(quiet, quiet, sr, handle_ms=24.0)
    assert not r_none.gain_guard_applied
    assert r_none.gain_guard_scope == "none"

    # 2. -2.85 dBFS coherent 500 Hz seam (24 ms = 12 cycles -> in phase) -> scope == "local"
    mid = 0.72 * np.sin(2.0 * math.pi * 500.0 * t_small)
    r_local = blend_audio_splice(mid, mid, sr, handle_ms=24.0)
    assert r_local.gain_guard_applied
    assert r_local.gain_guard_scope == "local"
    assert r_local.final_true_peak_dbfs <= -1.0 + 1e-6

    # 3. Hot 0.98 signal -> exceeds -1 dBTP outside seam too -> scope == "uniform"
    hot = 0.98 * np.sin(2.0 * math.pi * 440.0 * t_small)
    r_unif = blend_audio_splice(hot, hot, sr, handle_ms=24.0)
    assert r_unif.gain_guard_applied
    assert r_unif.gain_guard_scope == "uniform"
    assert r_unif.final_true_peak_dbfs <= -1.0 + 1e-6

    # 4. Multi-cut assembly of -2.85 dBFS stereo: no step jump at keep_start and equal span RMS.
    t3 = np.arange(3 * sr, dtype=np.float64) / sr
    sig = 0.72 * np.sin(2.0 * math.pi * 440.0 * t3)
    in_wav = _write_wav_i16(tmp_path / "in_mid.wav", np.column_stack([sig, sig]), sr, channels=2)
    out_wav = tmp_path / "out_mid.wav"
    spans = [_Span(0, 1000), _Span(1000, 2000), _Span(2000, 3000)]
    assemble_seamless_dialogue_wav(
        in_wav,
        spans,
        out_wav,
        sample_rate=sr,
        channels=2,
        handle_ms=24.0,
        room_tone_mix=0.0,
        source_wav_48k=in_wav,
    )
    out_pcm, _, _ = _read_wav_f64(out_wav)
    rms0 = float(np.sqrt(np.mean(out_pcm[int(0.1 * sr) : int(0.5 * sr), 0] ** 2)))
    rms1 = float(np.sqrt(np.mean(out_pcm[int(1.1 * sr) : int(1.5 * sr), 0] ** 2)))
    rms2 = float(np.sqrt(np.mean(out_pcm[int(2.2 * sr) : int(2.8 * sr), 0] ** 2)))
    assert abs(20.0 * math.log10(rms0 / rms2)) < 0.05
    assert abs(20.0 * math.log10(rms1 / rms2)) < 0.05

    keep_idx = int(0.950 * sr)
    rms_before = float(np.sqrt(np.mean(out_pcm[keep_idx - 2000 : keep_idx, 0] ** 2)))
    rms_after = float(np.sqrt(np.mean(out_pcm[keep_idx : keep_idx + 2000, 0] ** 2)))
    assert abs(20.0 * math.log10(rms_after / rms_before)) < 0.25

    # 5. Hot multi-cut assembly ("uniform" scope) still keeps flushed prefix level-matched.
    sig_hot = 0.98 * np.sin(2.0 * math.pi * 440.0 * t3)
    in_hot = _write_wav_i16(
        tmp_path / "in_hot.wav", np.column_stack([sig_hot, sig_hot]), sr, channels=2
    )
    out_hot = tmp_path / "out_hot.wav"
    assemble_seamless_dialogue_wav(
        in_hot,
        spans,
        out_hot,
        sample_rate=sr,
        channels=2,
        handle_ms=24.0,
        room_tone_mix=0.0,
        source_wav_48k=in_hot,
    )
    hot_pcm, _, _ = _read_wav_f64(out_hot)
    h_before = float(np.sqrt(np.mean(hot_pcm[keep_idx - 2000 : keep_idx, 0] ** 2)))
    h_after = float(np.sqrt(np.mean(hot_pcm[keep_idx : keep_idx + 2000, 0] ** 2)))
    assert abs(20.0 * math.log10(h_after / h_before)) < 0.25


# ---------------------------------------------------------------------------
# Bug 4: episode_proxy hwdecode="auto" handles 10-bit & yuv444p H.264 cleanly
# ---------------------------------------------------------------------------


def test_bug04_episode_proxy_hwdecode_auto_handles_10bit_and_444_h264(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_cuda_hwdecode_probe_cache()
    monkeypatch.setattr(proxy_mod, "_probe_cuda_device_runtime", lambda _ff: True)
    fake_ff = Path("ffmpeg")

    assert probe_cuda_hwdecode_supported(fake_ff, "h264") is True
    assert probe_cuda_hwdecode_supported(fake_ff, "h264", pix_fmt="yuv420p") is True
    assert probe_cuda_hwdecode_supported(fake_ff, "h264", pix_fmt="yuvj420p") is True
    assert probe_cuda_hwdecode_supported(fake_ff, "h264", pix_fmt="yuv420p10le") is False
    assert probe_cuda_hwdecode_supported(fake_ff, "h264", pix_fmt="yuv444p") is False
    assert probe_cuda_hwdecode_supported(fake_ff, "h264", pix_fmt="") is False
    assert probe_cuda_hwdecode_supported(fake_ff, "hevc", pix_fmt="yuv420p10le") is True
    assert probe_cuda_hwdecode_supported(fake_ff, "vp9", pix_fmt="yuv420p10le") is True
    assert probe_cuda_hwdecode_supported(fake_ff, "av1", pix_fmt="yuv420p10le") is True
    assert probe_cuda_hwdecode_supported(fake_ff, "hevc", pix_fmt="yuv444p") is False
    monkeypatch.undo()
    clear_cuda_hwdecode_probe_cache()

    ff = _require_ffmpeg()
    for name, w, h, pfmt in (
        ("10bit_1080p", 320, 180, "yuv420p10le"),
        ("444_1080p", 320, 180, "yuv444p"),
        ("444_odd", 319, 179, "yuv444p"),
        ("8bit_420", 320, 180, "yuv420p"),
    ):
        src = _make_video(
            ff,
            tmp_path / f"src_{name}.mkv",
            width=w,
            height=h,
            fps_expr="25",
            duration_s=1.0,
            pix_fmt=pfmt,
        )
        px = build_or_load_episode_proxy(
            src,
            tmp_path / f"px_{name}",
            ffmpeg=ff,
            target_height=180,
            fps=25.0,
            hwdecode="auto",
        )
        assert px.proxy_video_640p.is_file()
        assert px.proxy_width % 2 == 0 and px.proxy_height % 2 == 0
        if pfmt in ("yuv420p10le", "yuv444p"):
            assert px.hwaccel_used == "cpu"

    # Explicit hwdecode="cuda" on 10-bit H.264 must fail-stop with EpisodeProxyError.
    with pytest.raises(EpisodeProxyError, match="zero silent CPU fallback"):
        build_or_load_episode_proxy(
            tmp_path / "src_10bit_1080p.mkv",
            tmp_path / "px_10bit_strict_cuda",
            ffmpeg=ff,
            target_height=180,
            fps=25.0,
            hwdecode="cuda",
        )


# ---------------------------------------------------------------------------
# Bug 5: sample_video_rgb_keyframes decodes Windows Unicode/Kurdish PNG paths
# ---------------------------------------------------------------------------


def test_bug05_sample_video_rgb_keyframes_kurdish_unicode_image_path(tmp_path: Path) -> None:
    kdir = tmp_path / "پۆدکاستی زار سۆرانی"
    kdir.mkdir(parents=True, exist_ok=True)
    k_png = kdir / "وێنە_تاقی.png"

    img_bgr = np.zeros((16, 16, 3), dtype=np.uint8)
    img_bgr[:, :, 1] = 200  # green in BGR -> RGB (0, 200, 0)
    ok, encoded = cv2.imencode(".png", img_bgr)
    assert ok
    k_png.write_bytes(encoded.tobytes())

    frames = sample_video_rgb_keyframes(k_png)
    assert len(frames) == 1
    assert frames[0].shape == (16, 16, 3)
    assert int(frames[0][0, 0, 1]) == 200

    corrupt_k = kdir / "خراپ.png"
    corrupt_k.write_bytes(b"NOT A PNG")
    with pytest.raises(ColorHarmonyError, match="could not decode image"):
        sample_video_rgb_keyframes(corrupt_k)


# ---------------------------------------------------------------------------
# Bug 6: slice_proxy_spans_fast rejects sub-frame spans & 0-frame MP4 outputs
# ---------------------------------------------------------------------------


def test_bug06_slice_proxy_spans_fast_rejects_subframe_and_zero_frame_outputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # assembled_splice_filter rejects sub-frame spans and invalid fps.
    sub_span = AssemblySpan(
        0,
        505,
        506,
        1,
        (Sentence(words=(Word("ا", 505, 506, 1.0),), complete=True),),
    )
    with pytest.raises(ValueError, match="shorter than one video frame"):
        assembled_splice_filter((sub_span,), fps=25.0)
    with pytest.raises(ValueError, match="fps must be positive finite"):
        assembled_splice_filter((sub_span,), fps=0.0)

    ff = _require_ffmpeg()
    src = _make_video(ff, tmp_path / "src_2997.mp4", fps_expr="30000/1001", duration_s=2.0)
    proxy = build_or_load_episode_proxy(
        src, tmp_path / "px", ffmpeg=ff, target_height=180, fps=30000 / 1001, hwdecode="off"
    )

    out_sub = tmp_path / "out_sub.mp4"
    with pytest.raises(ValueError, match="shorter than one proxy frame"):
        slice_proxy_spans_fast(proxy, [(1005, 1010)], out_sub, ffmpeg=ff)
    assert not out_sub.exists()

    # Defense-in-depth: even if FFmpeg exits 0 writing a 0-stream/header-only MP4, fail-stop.
    empty_mp4_bytes = tmp_path / "header_only.mp4"
    subprocess.run(
        [
            str(ff),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=64x64:r=25:d=0.2",
            "-vf",
            "trim=start=0.005:end=0.010",
            "-c:v",
            "libx264",
            "-an",
            "-f",
            "mp4",
            str(empty_mp4_bytes),
        ],
        check=True,
    )
    stub_payload = empty_mp4_bytes.read_bytes()
    real_run = subprocess.run

    def _fake_zero_frame_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if "-filter_complex" in cmd and any(str(a).endswith(".slice.mp4") for a in cmd):
            out_arg = Path(cmd[-1])
            out_arg.write_bytes(stub_payload)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return real_run(cmd, **kw)

    monkeypatch.setattr(subprocess, "run", _fake_zero_frame_run)
    out_empty = tmp_path / "out_empty.mp4"
    with pytest.raises(EpisodeProxyError, match="No video stream|zero frames"):
        slice_proxy_spans_fast(proxy, [(100, 600)], out_empty, ffmpeg=ff)
    assert not out_empty.exists()


# ---------------------------------------------------------------------------
# Bug 7: snap_locked_crops_to_cuts preserves gaps & rejects overlapping crops
# ---------------------------------------------------------------------------


def test_bug07_snap_locked_crops_to_cuts_preserves_gaps_and_rejects_overlaps() -> None:
    gapped = [
        LockedShotCrop(0, 1000, 400, 300, 200, 1),
        LockedShotCrop(1500, 3000, 900, 300, 200, 2),
    ]
    snapped_gap = snap_locked_crops_to_cuts(gapped, [1050])
    assert [(c.start_ms, c.end_ms) for c in snapped_gap] == [(0, 1000), (1500, 3000)]

    mixed = [
        LockedShotCrop(0, 1000, 400, 300, 200, 1),
        LockedShotCrop(1000, 2000, 900, 300, 200, 2),
        LockedShotCrop(2500, 3500, 400, 300, 200, 1),
        LockedShotCrop(3500, 4500, 900, 300, 200, 2),
    ]
    snapped_mixed = snap_locked_crops_to_cuts(mixed, [1040, 2200, 3460])
    assert [(c.start_ms, c.end_ms) for c in snapped_mixed] == [
        (0, 1040),
        (1040, 2000),
        (2500, 3460),
        (3460, 4500),
    ]

    overlapping = [
        LockedShotCrop(0, 1100, 400, 300, 200, 1),
        LockedShotCrop(1000, 1050, 900, 300, 200, 2),
    ]
    with pytest.raises(ValueError, match="non-overlapping"):
        snap_locked_crops_to_cuts(overlapping, [1080])
    with pytest.raises(ValueError, match="non-overlapping"):
        snap_locked_crops_to_cuts(overlapping, [])


# ---------------------------------------------------------------------------
# Bug 8: blurred_fill_filter clamps boxblur chroma radius on small targets
# ---------------------------------------------------------------------------


def test_bug08_blurred_fill_filter_clamps_boxblur_chroma_radius() -> None:
    assert "boxblur=20:2" in blurred_fill_filter(1920, 1080, 1080, 1920)
    assert "boxblur=16:2" in blurred_fill_filter(1919, 1079, 64, 114)
    assert "boxblur=15:2" in blurred_fill_filter(1919, 1079, 62, 110)
    assert "boxblur=1:2" in blurred_fill_filter(100, 100, 4, 4)
    assert "boxblur=0:2" in blurred_fill_filter(100, 100, 2, 2)

    with pytest.raises(ValueError, match="target dimensions must be positive"):
        blurred_fill_filter(1920, 1080, 0, 100)
    with pytest.raises(ValueError, match="blur_radius must be non-negative"):
        blurred_fill_filter(1920, 1080, 1080, 1920, blur_radius=-1)

    ff = _require_ffmpeg()
    for tw, th in ((64, 114), (62, 110), (16, 28)):
        bf = blurred_fill_filter(1919, 1079, target_width=tw, target_height=th)
        proc = subprocess.run(
            [
                str(ff),
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=blue:s=1919x1079:d=0.12:r=25",
                "-filter_complex",
                f"[0:v]{bf}[v]",
                "-map",
                "[v]",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"blurred_fill_filter({tw}x{th}) failed: {proc.stderr}"


# ---------------------------------------------------------------------------
# Bug 9: track_salient_non_face_roi float [0,1] scaling & (H,W,1)/(H,W,4)
# ---------------------------------------------------------------------------


def test_bug09_track_salient_non_face_roi_float01_and_channels() -> None:
    h, w = 120, 214
    f_hi = np.zeros((h, w), dtype=np.float32)
    f_hi[:, w - 24 :] = 0.9
    u8_hi = np.rint(f_hi * 255.0).astype(np.uint8)

    pts_f = track_salient_non_face_roi([f_hi, f_hi], fps=25.0, face_count=0, target_aspect=0.3)
    pts_u = track_salient_non_face_roi([u8_hi, u8_hi], fps=25.0, face_count=0, target_aspect=0.3)
    assert abs(pts_f[0].center_x - pts_u[0].center_x) <= 2

    # Float in [0, 255] and int16 frames both convert cleanly without wrap-around.
    f_255 = (f_hi * 255.0).astype(np.float32)
    pts_f255 = track_salient_non_face_roi([f_255, f_255], fps=25.0, face_count=0, target_aspect=0.3)
    assert abs(pts_f255[0].center_x - pts_u[0].center_x) <= 2

    i16_fr = u8_hi.astype(np.int16)
    pts_i16 = track_salient_non_face_roi(
        [i16_fr, i16_fr], fps=25.0, face_count=0, target_aspect=0.3
    )
    assert abs(pts_i16[0].center_x - pts_u[0].center_x) <= 2

    # (H, W, 1), (H, W, 3), and (H, W, 4) all succeed without cv2.error.
    hw1 = u8_hi[:, :, np.newaxis]
    hw3 = np.repeat(hw1, 3, axis=2)
    hw4 = np.concatenate([hw3, np.full((h, w, 1), 255, dtype=np.uint8)], axis=2)
    for arr in (hw1, hw3, hw4):
        pts = track_salient_non_face_roi([arr, arr], fps=25.0, face_count=0, target_aspect=0.3)
        assert abs(pts[0].center_x - pts_u[0].center_x) <= 2

    # Unsupported channel count and NaN floats fail-stop with ValueError.
    with pytest.raises(ValueError, match="unsupported channel count 2"):
        track_salient_non_face_roi([np.zeros((16, 16, 2), dtype=np.uint8)], fps=25.0, face_count=0)
    bad_nan = np.zeros((16, 16), dtype=np.float32)
    bad_nan[0, 0] = np.nan
    with pytest.raises(ValueError, match="non-finite"):
        track_salient_non_face_roi([bad_nan], fps=25.0, face_count=0)


# ---------------------------------------------------------------------------
# Bug 10: extract_blink_and_saccade_anchors rejects NaN/Inf frames
# ---------------------------------------------------------------------------


def test_bug10_extract_blink_and_saccade_anchors_rejects_nan_frames() -> None:
    nan_frame = np.full((64, 64), np.nan, dtype=np.float32)
    dets = [
        {"at_ms": i * 40, "w": 40, "h": 40, "landmarks": (20.0, 20.0, 40.0, 20.0, 30.0, 30.0)}
        for i in range(5)
    ]
    with pytest.raises(ValueError, match="non-finite"):
        extract_blink_and_saccade_anchors([nan_frame] * 5, dets, fps=25.0)

    inf_frame = np.full((64, 64, 3), np.inf, dtype=np.float32)
    with pytest.raises(ValueError, match="non-finite"):
        extract_blink_and_saccade_anchors([inf_frame] * 5, dets, fps=25.0)


# ---------------------------------------------------------------------------
# Bug 11: _cached_mask_matches rejects truncated/corrupt cached PNG masks
# ---------------------------------------------------------------------------


def test_bug11_cached_mask_matches_rejects_truncated_and_corrupt_pngs(tmp_path: Path) -> None:
    mask_p = tmp_path / "mask.png"
    ensure_rounded_rect_alpha_mask_png(32, 32, 4, mask_p)
    valid_bytes = mask_p.read_bytes()
    meta_tag = b"hawedit_mask\x0032x32_r4"
    assert _cached_mask_matches(mask_p, 32, 32, meta_tag) is True

    # 1. Truncate last 20 bytes (IHDR + tEXt intact, IDAT/IEND destroyed).
    mask_p.write_bytes(valid_bytes[:-20])
    assert _cached_mask_matches(mask_p, 32, 32, meta_tag) is False
    ensure_rounded_rect_alpha_mask_png(32, 32, 4, mask_p)
    assert mask_p.read_bytes() == valid_bytes

    # 2. Corrupt 1 byte inside IDAT (CRC mismatch).
    corrupted = bytearray(valid_bytes)
    corrupted[-18] ^= 0xFF
    mask_p.write_bytes(bytes(corrupted))
    assert _cached_mask_matches(mask_p, 32, 32, meta_tag) is False

    # 3. Trailing garbage after IEND.
    mask_p.write_bytes(valid_bytes + b"\x00")
    assert _cached_mask_matches(mask_p, 32, 32, meta_tag) is False

    # 4. Valid CRC but corrupt zlib payload inside IDAT.
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    bad_zlib = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", 32, 32, 8, 0, 0, 0, 0))
        + _chunk(b"tEXt", meta_tag)
        + _chunk(b"IDAT", b"not-zlib")
        + _chunk(b"IEND", b"")
    )
    mask_p.write_bytes(bad_zlib)
    assert _cached_mask_matches(mask_p, 32, 32, meta_tag) is False
    ensure_rounded_rect_alpha_mask_png(32, 32, 4, mask_p)
    assert mask_p.read_bytes() == valid_bytes


# ---------------------------------------------------------------------------
# Bug 12: VideoCapture handle release on pre-try exception & failed open
# ---------------------------------------------------------------------------


def test_bug12_videocapture_no_handle_leak_on_pre_try_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caps: list[Any] = []

    class _TrackingCap:
        def __init__(self, _path: str, *, opened: bool = True) -> None:
            self._opened = opened
            self.released = False
            caps.append(self)

        def isOpened(self) -> bool:
            return self._opened

        def release(self) -> None:
            self.released = True

    monkeypatch.setattr(cv2, "VideoCapture", lambda p: _TrackingCap(p, opened=True))

    with pytest.raises(TypeError):
        OpenCvFaceTracker(detector_kind="haar").track(
            tmp_path / "fake.mp4",
            0,
            1000,
            shot_cuts_ms=["not_an_int"],  # type: ignore[list-item]
        )
    assert [c for c in caps if not c.released] == []

    caps.clear()
    with pytest.raises(TypeError):
        MotionSpeakerTracker(detector_kind="haar").track_speakers(
            tmp_path / "fake.mp4",
            0,
            1000,
            turns=[Segment(0, 1000, "A")],
            shot_cuts_ms=["bad"],  # type: ignore[list-item]
        )
    assert [c for c in caps if not c.released] == []

    # Failed open (isOpened() == False) also releases handle cleanly.
    caps.clear()
    monkeypatch.setattr(cv2, "VideoCapture", lambda p: _TrackingCap(p, opened=False))
    with pytest.raises(RuntimeError, match="could not open"):
        OpenCvFaceTracker(detector_kind="haar").track(tmp_path / "fake.mp4", 0, 1000)
    assert len(caps) == 1 and caps[0].released is True

    caps.clear()
    with pytest.raises(RuntimeError, match="could not open"):
        MotionSpeakerTracker(detector_kind="haar").track_speakers(
            tmp_path / "fake.mp4", 0, 1000, turns=[Segment(0, 1000, "A")]
        )
    assert len(caps) == 1 and caps[0].released is True


# ---------------------------------------------------------------------------
# Bug 13: Fail-stop on corrupt proxy MP4 and corrupt/explicit YuNet ONNX
# ---------------------------------------------------------------------------


def test_bug13_fail_stop_on_corrupt_proxy_mp4_and_corrupt_yunet_onnx(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corrupt_mp4 = tmp_path / "corrupt.mp4"
    corrupt_mp4.write_bytes(b"NOT A VALID MP4 FILE AT ALL")
    with pytest.raises(VisualAwareError, match="could not open proxy video"):
        measure_hand_motion_saliency(corrupt_mp4, 0, 2000, 0.35, 0.20)

    # Existing proxy with invalid FPS (0.0) raises VisualAwareError and releases capture.
    released: list[bool] = []

    class _ZeroFpsCap:
        def __init__(self, _p: str) -> None:
            pass

        def isOpened(self) -> bool:
            return True

        def get(self, _prop: int) -> float:
            return 0.0

        def release(self) -> None:
            released.append(True)

    monkeypatch.setattr(cv2, "VideoCapture", _ZeroFpsCap)
    with pytest.raises(VisualAwareError, match="Invalid FPS"):
        measure_hand_motion_saliency(corrupt_mp4, 0, 2000, 0.35, 0.20)
    assert released == [True]
    monkeypatch.undo()

    # Absent proxy_mp4=None or non-existent path still returns 0.0 cleanly.
    assert measure_hand_motion_saliency(None, 0, 2000, 0.35, 0.20) == 0.0
    assert measure_hand_motion_saliency(tmp_path / "missing.mp4", 0, 2000, 0.35, 0.20) == 0.0

    # Corrupt explicit YuNet ONNX under detector_kind="auto" raises RuntimeError (no silent None).
    corrupt_onnx = tmp_path / "corrupt_yunet.onnx"
    corrupt_onnx.write_bytes(b"CORRUPT ONNX BYTES")
    with pytest.raises(RuntimeError, match="could not load YuNet face detector"):
        _load_yunet_detector(cv2, "auto", corrupt_onnx)

    # Missing explicit YuNet ONNX under detector_kind="auto" raises RuntimeError.
    with pytest.raises(RuntimeError, match="model file does not exist"):
        _load_yunet_detector(cv2, "auto", tmp_path / "nonexistent_yunet.onnx")

    # Missing FaceDetectorYN attribute: strict raises, non-strict auto returns None.
    no_yn_cv2 = types.SimpleNamespace()
    with pytest.raises(RuntimeError, match="FaceDetectorYN is unavailable"):
        _load_yunet_detector(no_yn_cv2, "auto", corrupt_onnx)

    # FaceDetectorYN.create returning None raises RuntimeError.
    none_cv2 = types.SimpleNamespace(
        FaceDetectorYN=types.SimpleNamespace(create=lambda *_a, **_kw: None)
    )
    with pytest.raises(RuntimeError, match="returned None"):
        _load_yunet_detector(none_cv2, "auto", corrupt_onnx)

    # Auto mode with no explicit path & no default file on disk returns None cleanly.
    monkeypatch.setattr(reframe_mod, "__file__", str(tmp_path / "a" / "b" / "reframe.py"))
    assert _load_yunet_detector(cv2, "auto", None) is None
    default_model = tmp_path / "models" / "face_detection_yunet.onnx"
    default_model.parent.mkdir(parents=True, exist_ok=True)
    default_model.write_bytes(b"placeholder")
    assert _load_yunet_detector(no_yn_cv2, "auto", None) is None


# ---------------------------------------------------------------------------
# Bug 14: Small-canvas geometry bounds (_top_pip_geometry & split crops)
# ---------------------------------------------------------------------------


def test_bug14_small_canvas_geometry_bounds(tmp_path: Path) -> None:
    broll_img = tmp_path / "broll.png"
    ok, enc = cv2.imencode(".png", np.full((64, 128, 3), 128, dtype=np.uint8))
    assert ok
    broll_img.write_bytes(enc.tobytes())

    item = BRollItem(path=broll_img, start_ms=0, duration_ms=1000, position="top_pip", width=920)
    # Standard 1080x1920 preserves exact geometry.
    assert _top_pip_geometry(item, 1080, 1920) == (920, 518, 28, 150)

    for tw, th in ((100, 178), (120, 214), (64, 114)):
        pw, ph, pr, py = _top_pip_geometry(item, tw, th)
        assert pw >= 2 and pw % 2 == 0 and pw + 6 <= tw
        assert ph >= 2 and ph % 2 == 0 and ph + 6 <= th
        assert py >= 0 and py + ph + 6 <= th
        assert 0 <= pr <= min(pw, ph) // 2

    # Real FFmpeg verification on 100x178 small canvas with top_pip + alphamerge mask.
    ff = _require_ffmpeg()
    pw, ph, pr, _ = _top_pip_geometry(item, 100, 178)
    mask_p = ensure_rounded_rect_alpha_mask_png(pw + 6, ph + 6, pr, tmp_path / "pip_mask.png")
    clause, v_next = build_broll_overlay_clause(
        1,
        item,
        0,
        "[0:v]",
        fps=25.0,
        target_width=100,
        target_height=178,
        alpha_mask_input_idx=2,
    )
    proc = subprocess.run(
        [
            str(ff),
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=100x178:d=0.4:r=25",
            "-i",
            str(broll_img),
            "-i",
            str(mask_p),
            "-filter_complex",
            f"{clause}{v_next}null[vout]",
            "-map",
            "[vout]",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"small-canvas top_pip overlay failed: {proc.stderr}"

    # visual_aware.compute_two_person_split_crops rejects < 2x2 and stays in bounds for >= 2x2.
    for sw, sh in ((1, 1), (1, 1080), (1920, 1), (0, 0)):
        with pytest.raises(ValueError, match="at least 2x2"):
            compute_two_person_split_crops(0.25, 0.4, 0.2, 0.75, 0.4, 0.2, sw, sh)

    for sw, sh in ((2, 2), (3, 3), (120, 214), (1919, 1079)):
        tc, bc = compute_two_person_split_crops(
            sw * 0.25, sh * 0.4, sh * 0.2, sw * 0.75, sh * 0.4, sh * 0.2, sw, sh
        )
        for x, y, cw, ch in (tc, bc):
            assert x >= 0 and y >= 0 and cw >= 2 and ch >= 2
            assert x + cw <= sw and y + ch <= sh
