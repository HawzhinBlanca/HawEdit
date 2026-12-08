"""Wave 2 Core Media hardening regression tests and Linux CI branch-coverage tests."""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import stat
import struct
import subprocess
import sys
import types
import wave
from pathlib import Path, PurePosixPath
from typing import Any, cast

import numpy as np
import pytest

from hawedit import (
    assembly as assembly_mod,
)
from hawedit import (
    audio_signals as audio_signals_mod,
)
from hawedit import (
    captions as captions_mod,
)
from hawedit import (
    clip as clip_mod,
)
from hawedit import (
    cover as cover_mod,
)
from hawedit import (
    ingest as ingest_mod,
)
from hawedit import (
    pipeline as pipeline_mod,
)
from hawedit import (
    render as render_mod,
)
from hawedit import (
    video_input as video_input_mod,
)
from hawedit.assembly import assemble_spans, render_assembled_reel
from hawedit.boundary import Boundary
from hawedit.brand import BrandKit, EndCardConfig, ProgressBarConfig, progress_bar_filter
from hawedit.captions import (
    CaptionVerificationError,
    _escape_ass_text,
    _escape_filter_path,
    build_ass,
    measure_rendered_caption_width,
)
from hawedit.clip import (
    Clip,
    ClipTranscript,
    DiscoveryPath,
    Editorial,
    Output,
    Provenance,
)
from hawedit.diarization import Segment
from hawedit.ingest import IngestError, IngestResult, probe_duration_ms
from hawedit.judge import KURDISH_EDITORIAL_JUDGE
from hawedit.keyframes import KeyframeError, extract_judge_frames
from hawedit.measure import (
    _SILENCE_DB_FLOOR,
    AudioMeasurement,
    CaptionMeasurement,
    ClipMeasurement,
    FaceTrackMeasurement,
    FileSummary,
    MeasureError,
    VideoMeasurement,
    probe_audio_dynamics,
    probe_container,
)
from hawedit.reframe import (
    MotionSpeakerTracker,
    OpenCvFaceTracker,
    compute_two_person_split_crops,
)
from hawedit.render import (
    FACE_COMPOSITION_LINE,
    Encoder,
    ProvenanceViolation,
    RenderError,
    _assert_fonts_dir_provenance,
    assert_asset_provenance,
    crop_filter,
    frame_duration_ms,
    frame_rate,
    linked_libraries,
    measure_audio_loudness,
    render_clip,
)
from hawedit.sentences import Sentence
from hawedit.silence import SilencePlan, silence_trim_filter
from hawedit.transcripts import AsrProvenance, Word
from hawedit.v8.compiler import V8CompileError, _build_spliced_director_proxy
from hawedit.video_input import (
    VideoInputError,
    WindowFrames,
    extract_window_frames,
    load_window_images,
)
from hawedit.visual_index import SceneWindow
from hawedit.wsl_setup import wsl_native_path

ROOT = Path(__file__).resolve().parents[1]
FONTS_DIR = ROOT / "assets" / "fonts"


def _word(text: str, start_ms: int, end_ms: int) -> Word:
    return Word(w=text, start_ms=start_ms, end_ms=end_ms, conf=0.95)


def _sentence(*items: tuple[str, int, int], complete: bool = True) -> Sentence:
    return Sentence(words=tuple(_word(t, s, e) for t, s, e in items), complete=complete)


def _make_clip(in_ms: int = 0, out_ms: int = 5_000) -> Clip:
    words = (_word("سڵاو", in_ms, in_ms + 1_000), _word("کوردستان", in_ms + 1_000, out_ms))
    return Clip(
        clip_id="wave2-clip",
        media_id="wave2-media",
        media_sha256="a" * 64,
        in_ms=in_ms,
        out_ms=out_ms,
        discovery_path=DiscoveryPath.VERBAL,
        boundary=Boundary(
            anchor_in_ms=in_ms,
            anchor_out_ms=out_ms,
            final_in_ms=in_ms,
            final_out_ms=out_ms,
            in_extended_by=None,
            out_extended_by=None,
            sentence_complete=True,
        ),
        transcript=ClipTranscript(
            raw_ckb="سڵاو کوردستان",
            norm_ckb="سڵاو کوردستان",
            en_aux=None,
            words=words,
            asr=AsrProvenance(canonical="omniASR_LLM_7B_v2"),
        ),
        editorial=Editorial(
            hook_score=0.9,
            self_contained=True,
            meaning_fidelity=0.95,
            misleading_edit_risk=0.05,
            cultural_landing=0.9,
            narrative_role="payoff",
            judge=KURDISH_EDITORIAL_JUDGE,
        ),
        output=Output(
            title_ckb="سڵاو کوردستان",
            description_ckb="وەسفی کورت",
            crop_target="static_centre",
            caption_style="word_highlight",
            durations=(5,),
        ),
        provenance=Provenance(
            git_commit="1f9c3e0",
            revisions_digest="c" * 64,
            judge_prompt_sha256="d" * 64,
            judge_response_id="resp-1",
            thresholds={"min_hook": 0.7},
            vad_scene={"threshold": 27.0},
            crop_constants={"width": 1080},
            ffmpeg={"version": "8.1.1"},
        ),
    )


def _write_minimal_ass(path: Path, end_ms: int = 5_000) -> Path:
    ass_text = build_ass([_sentence(("سڵاو", 0, 1_000), ("کوردستان", 1_000, end_ms))])
    path.write_text(ass_text, encoding="utf-8")
    return path


def _write_verified_font_dir(fonts_dir: Path, filename: str = "FakeFont.ttf") -> Path:
    fonts_dir.mkdir(parents=True, exist_ok=True)
    font = fonts_dir / filename
    payload = b"fake-ttf-bytes"
    font.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    sidecar = font.with_name(f"{font.name}.provenance.json")
    sidecar.write_text(json.dumps({"sha256": digest}), encoding="utf-8")
    return font


def _stub_render_preflight(
    monkeypatch: pytest.MonkeyPatch,
    *,
    duration_ms: int = 5_000,
    fps: float = 25.0,
) -> None:
    def _fake_probe_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "-version" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="ffmpeg version 8.1.1-test\n", stderr=""
            )
        if "-buildconf" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="--enable-libass --enable-libharfbuzz --enable-libfribidi\n",
                stderr="",
            )
        raise AssertionError(f"unexpected subprocess.run call: {cmd}")

    monkeypatch.setattr(subprocess, "run", _fake_probe_run)
    monkeypatch.setattr(render_mod, "assert_rtl_stack", lambda *_a, **_k: None)
    monkeypatch.setattr(render_mod, "linked_libraries", lambda *_a, **_k: "")
    monkeypatch.setattr(render_mod, "encoder_available", lambda *_a, **_k: True)
    monkeypatch.setattr(render_mod, "assert_ass_fonts_cover_kurdish", lambda *_a, **_k: None)
    monkeypatch.setattr(render_mod, "_assert_fonts_dir_provenance", lambda *_a, **_k: None)
    monkeypatch.setattr(render_mod, "probe_duration_ms", lambda *_a, **_k: duration_ms)
    monkeypatch.setattr(render_mod, "frame_rate", lambda *_a, **_k: fps)


def _valid_loudnorm_stderr_bytes() -> bytes:
    payload = (
        "[Parsed_loudnorm_0 @ 0x0]\n"
        + json.dumps(
            {
                "input_i": "-18.00",
                "input_tp": "-1.50",
                "input_lra": "6.00",
                "input_thresh": "-28.00",
                "target_offset": "0.10",
            }
        )
        + "\n"
    )
    return payload.encode("utf-8")


# ---------------------------------------------------------------------------
# 1. silence.py + render.py (#2): single-interval silence trimming & refusal
# ---------------------------------------------------------------------------


def test_silence_trim_filter_emits_trim_for_leading_and_trailing_single_interval() -> None:
    leading = silence_trim_filter([(500, 3_000)], video_in="[v_framed]")
    assert leading == (
        "[v_framed]trim=start=0.500:end=3.000,setpts=PTS-STARTPTS[v_tightened];"
        "[0:a]atrim=start=0.500:end=3.000,asetpts=PTS-STARTPTS[a_tightened]"
    )

    trailing = silence_trim_filter([(0, 2_500)], video_in="[v_framed]", clip_duration_ms=3_000)
    assert "trim=start=0.000:end=2.500" in trailing
    assert "atrim=start=0.000:end=2.500" in trailing

    assert silence_trim_filter([(0, 3_000)], clip_duration_ms=3_000) == ""
    assert silence_trim_filter([]) == ""

    with pytest.raises(ValueError, match="invalid retained silence interval"):
        silence_trim_filter([(500, 500)])


def test_measure_audio_loudness_trims_leading_only_single_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src.mp4"
    source.write_bytes(b"mp4")
    fake_ffmpeg = tmp_path / "ffmpeg"
    fake_ffmpeg.write_bytes(b"bin")
    captured: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        captured.append(cmd)
        return subprocess.CompletedProcess(
            cmd, 0, stdout=b"", stderr=_valid_loudnorm_stderr_bytes()
        )

    monkeypatch.setattr(subprocess, "run", _fake_run)
    stats = measure_audio_loudness(
        source=source,
        in_ms=0,
        duration_ms=3_000,
        binary=fake_ffmpeg,
        retained_intervals_ms=((500, 3_000),),
    )
    assert stats.input_i == pytest.approx(-18.0)
    assert len(captured) == 1
    cmd = captured[0]
    assert "-filter_complex" in cmd
    assert "-af" not in cmd
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert "atrim=start=0.500:end=3.000" in graph
    assert "concat=n=1" not in graph


def test_render_clip_refuses_empty_trim_filter_when_silence_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src.mp4"
    source.write_bytes(b"mp4")
    ass_path = _write_minimal_ass(tmp_path / "clip.ass", end_ms=5_000)
    out_dir = tmp_path / "out"
    output = out_dir / "clip.mp4"
    fake_ffmpeg = tmp_path / "ffmpeg"
    fake_ffmpeg.write_bytes(b"bin")
    _stub_render_preflight(monkeypatch, duration_ms=5_000)

    bogus_plan = SilencePlan(
        clip_in_ms=0,
        clip_out_ms=5_000,
        threshold_ms=400,
        target_gap_ms=120,
        retained_intervals_ms=((0, 5_000),),
        removed_intervals_ms=((0, 500),),
        total_removed_ms=500,
    )

    with pytest.raises(RenderError, match="empty trim filter"):
        render_clip(
            _make_clip(0, 5_000),
            source,
            ass_path,
            FONTS_DIR,
            output,
            source_width=1920,
            source_height=1080,
            encoder=Encoder.X264,
            ffmpeg=fake_ffmpeg,
            for_review=True,
            silence_plan=bogus_plan,
        )

    assert not output.exists()
    assert list(out_dir.glob(".*")) == []


# ---------------------------------------------------------------------------
# 2. captions.py (#3 & #5): path escaping, ASS escaping, font name validation
# ---------------------------------------------------------------------------


def test_escape_filter_path_control_chars_metachars_and_posix_backslash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for bad in ("bad\rpath.ass", "bad\npath.ass", "bad\0path.ass"):
        with pytest.raises(ValueError, match="control characters"):
            _escape_filter_path(cast(Path, PurePosixPath(bad)))

    monkeypatch.setattr(os, "name", "posix")
    posix_special = cast(Path, PurePosixPath("/tmp/a\\b:c=d;e,f[g]'h.ass"))
    escaped = _escape_filter_path(posix_special)
    assert escaped == r"/tmp/a\\\\b\\:c\\=d\;e\,f\[g\]\\\'h.ass"

    win_path = cast(Path, PurePosixPath(r"C:\Users\dir\a=b;c,d[e]'f.ass"))
    win_escaped = _escape_filter_path(win_path)
    assert win_escaped == r"C\\:/Users/dir/a\\=b\;c\,d\[e\]\\\'f.ass"


def test_escape_ass_text_neutralizes_newlines_and_escapes() -> None:
    raw = "سڵاو\r\nدونیا\u2028خەت\\Nتێست\\nبۆشایی\\hکۆتایی\\{}N\\{b1}n\\{}h\0"
    cleaned = _escape_ass_text(raw)
    for forbidden in ("\r", "\n", "\u2028", "\u2029", "\0", "{", "}", "\\N", "\\n", "\\h"):
        assert forbidden not in cleaned
    assert "سڵاو" in cleaned
    assert "کۆتایی" in cleaned


@pytest.mark.parametrize(
    "bad_font",
    [
        "",
        "   ",
        "Vazirmatn,20",
        "Vazirmatn\nStyle: Bad",
        "Vazirmatn\rBold",
        "Vazirmatn{1}",
        "Vazirmatn\0",
        "A" * 257,
    ],
)
def test_build_ass_and_measure_width_reject_invalid_font_name(
    bad_font: str, tmp_path: Path
) -> None:
    sent = _sentence(("سڵاو", 0, 1_000))
    with pytest.raises(ValueError, match="invalid ASS font_name"):
        build_ass([sent], font_name=bad_font)

    with pytest.raises(CaptionVerificationError, match="exceed their bounds"):
        measure_rendered_caption_width(
            "سڵاو",
            font_name=bad_font,
            font_size=72,
            fonts_dir=FONTS_DIR,
            ffmpeg=tmp_path / "ffmpeg",
        )


# ---------------------------------------------------------------------------
# 3. render.py + measure.py + ingest.py (#4 & #11): VFR, durations, ebur128
# ---------------------------------------------------------------------------


def test_render_frame_rate_prefers_avg_rejects_90000_and_clamps_frame_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = tmp_path / "vfr.mp4"
    video.write_bytes(b"mp4")

    calls: list[str] = []

    def _probe_avg(_v: Path, entry: str, *_a: Any, **_k: Any) -> str:
        calls.append(entry)
        return "30000/1001" if entry == "stream=avg_frame_rate" else "90000/1"

    monkeypatch.setattr(render_mod, "probe_stream", _probe_avg)
    assert frame_rate(video) == pytest.approx(30000 / 1001)
    assert calls == ["stream=avg_frame_rate"]

    def _probe_90k(_v: Path, entry: str, *_a: Any, **_k: Any) -> str:
        return "0/0" if entry == "stream=avg_frame_rate" else "90000/1"

    monkeypatch.setattr(render_mod, "probe_stream", _probe_90k)
    with pytest.raises(RenderError, match="out-of-range rate"):
        frame_rate(video)

    def _probe_fallback(_v: Path, entry: str, *_a: Any, **_k: Any) -> str:
        return "N/A" if entry == "stream=avg_frame_rate" else "25/1"

    monkeypatch.setattr(render_mod, "probe_stream", _probe_fallback)
    assert frame_rate(video) == pytest.approx(25.0)

    monkeypatch.setattr(render_mod, "probe_stream", lambda *_a, **_k: "0/0")
    with pytest.raises(RenderError, match="could not read a frame rate"):
        frame_rate(video)

    def _raise_ingest(*_a: Any, **_k: Any) -> str:
        raise IngestError("ffprobe exploded")

    monkeypatch.setattr(render_mod, "probe_stream", _raise_ingest)
    with pytest.raises(RenderError, match="ffprobe exploded"):
        frame_rate(video)

    monkeypatch.setattr(render_mod, "frame_rate", lambda *_a, **_k: 2000.0)
    assert frame_duration_ms(video) == 1

    monkeypatch.setattr(render_mod, "frame_rate", lambda *_a, **_k: float("nan"))
    with pytest.raises(RenderError, match="invalid rate"):
        frame_duration_ms(video)


def test_measure_probe_container_vfr_and_na_duration_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = tmp_path / "sample.mp4"
    video.write_bytes(b"0123456789abcdef")
    ffprobe = tmp_path / "ffprobe"
    ffprobe.write_bytes(b"bin")

    def _mock_ffprobe(payload: dict[str, Any]) -> None:
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, **_k: subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps(payload), stderr=""
            ),
        )

    _mock_ffprobe(
        {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 1080,
                    "height": 1920,
                    "avg_frame_rate": "24000/1001",
                    "r_frame_rate": "90000/1",
                    "duration": "N/A",
                    "bit_rate": "1500000",
                    "pix_fmt": "yuv420p",
                }
            ],
            "format": {"duration": "12.50", "bit_rate": "N/A", "size": "N/A"},
        }
    )
    video_meas, _audio_info, summary = probe_container(video, ffprobe)
    assert video_meas.fps == pytest.approx(24000 / 1001, abs=1e-4)
    assert video_meas.fps_ratio == "24000/1001"
    assert video_meas.duration_ms == 12_500
    assert video_meas.bitrate_kbps == pytest.approx(1500.0)
    assert summary.size_bytes == 16

    _mock_ffprobe(
        {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 1080,
                    "height": 1920,
                    "avg_frame_rate": "0/0",
                    "r_frame_rate": "90000/1",
                    "duration": "5.0",
                }
            ],
            "format": {"duration": "5.0"},
        }
    )
    with pytest.raises(MeasureError, match="out of valid range"):
        probe_container(video, ffprobe)

    _mock_ffprobe(
        {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 1080,
                    "height": 1920,
                    "avg_frame_rate": "25/1",
                    "duration": "N/A",
                }
            ],
            "format": {"duration": "N/A"},
        }
    )
    with pytest.raises(MeasureError, match="missing ffprobe duration"):
        probe_container(video, ffprobe)

    _mock_ffprobe(
        {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 1080,
                    "height": 1920,
                    "avg_frame_rate": "25/1",
                    "duration": "corrupt",
                }
            ],
            "format": {"duration": "5.0"},
        }
    )
    with pytest.raises(MeasureError, match="invalid ffprobe stream duration"):
        probe_container(video, ffprobe)


def test_ingest_probe_duration_ms_na_fallback_and_fail_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"mp4")

    def _probe_fallback(_s: Path, entries: str, *_a: Any, **_k: Any) -> str:
        return "N/A" if entries == "format=duration" else "4.25"

    monkeypatch.setattr(ingest_mod, "probe_stream", _probe_fallback)
    assert probe_duration_ms(source) == 4_250

    monkeypatch.setattr(ingest_mod, "probe_stream", lambda *_a, **_k: "N/A")
    with pytest.raises(IngestError, match="no duration"):
        probe_duration_ms(source)

    for bad in ("not-a-float", "-1.0", "nan", "0.0001"):
        monkeypatch.setattr(ingest_mod, "probe_stream", lambda *_a, _b=bad, **_k: _b)
        with pytest.raises(IngestError):
            probe_duration_ms(source)


def test_measure_probe_audio_dynamics_missing_summary_and_neg_inf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = tmp_path / "audio.mp4"
    video.write_bytes(b"mp4")
    ffmpeg = tmp_path / "ffmpeg"
    ffmpeg.write_bytes(b"bin")

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_k: subprocess.CompletedProcess(
            cmd, 0, stdout="", stderr="no summary emitted\n"
        ),
    )
    with pytest.raises(MeasureError, match="missing ebur128 summary"):
        probe_audio_dynamics(video, ffmpeg, {"sample_rate": "48000", "channels": "2"}, 4_000)

    silence_stderr = (
        "  Integrated loudness:\n"
        "    I:         -inf LUFS\n"
        "  Loudness range:\n"
        "    LRA:        0.0 LU\n"
        "  True peak:\n"
        "    Peak:      -inf dBFS\n"
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_k: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=silence_stderr),
    )
    audio_meas = probe_audio_dynamics(
        video, ffmpeg, {"codec_name": "aac", "sample_rate": "48000", "channels": "2"}, 4_000
    )
    assert audio_meas.integrated_lufs == _SILENCE_DB_FLOOR == -120.0
    assert audio_meas.true_peak_db == _SILENCE_DB_FLOOR == -120.0
    assert audio_meas.lra_lu == 0.0

    def _reject_constant(token: str) -> Any:
        raise ValueError(f"non-RFC-8259 JSON constant: {token}")

    def _make_measurement(audio: AudioMeasurement) -> ClipMeasurement:
        return ClipMeasurement(
            schema=1,
            file=FileSummary(path=str(video), sha256="a" * 64, size_bytes=3),
            video=VideoMeasurement(
                width=1080,
                height=1920,
                fps=25.0,
                fps_ratio="25/1",
                duration_ms=4_000,
                frames_count=100,
                bitrate_kbps=1500.0,
                codec="h264",
                pix_fmt="yuv420p",
                color_space="bt709",
                color_transfer="bt709",
                color_primaries="bt709",
            ),
            audio=audio,
            scenes={"cuts_ms": []},
            faces=FaceTrackMeasurement(
                sample_interval_ms=250,
                samples_count=1,
                face_detected_frames_count=1,
                face_detected_share=1.0,
                median_face_height_share=0.2,
                median_y_center_share=0.38,
            ),
            captions=CaptionMeasurement(
                events_count=0,
                ink_energy_detected_share=0.0,
                median_contrast_ratio=None,
            ),
            vmaf=None,
            tool_metadata={"ffmpeg": "8.1.1"},
        )

    valid_json = _make_measurement(audio_meas).to_json()
    parsed = json.loads(valid_json, parse_constant=_reject_constant)
    assert parsed["audio"]["integrated_lufs"] == -120.0
    assert parsed["audio"]["true_peak_db"] == -120.0

    nonfinite_audio = AudioMeasurement(
        codec="aac",
        sample_rate=48000,
        channels=2,
        duration_ms=4_000,
        integrated_lufs=float("-inf"),
        true_peak_db=-1.0,
        lra_lu=0.0,
        silences=[],
        total_silence_ms=0,
        silence_share=0.0,
    )
    with pytest.raises(ValueError, match="Out of range float values"):
        _make_measurement(nonfinite_audio).to_json()

    with pytest.raises(MeasureError, match="invalid audio stream metadata"):
        probe_audio_dynamics(video, ffmpeg, {"sample_rate": "bad", "channels": "2"}, 4_000)


# ---------------------------------------------------------------------------
# 4. render.py + brand.py (#6, #7, #10, #13)
# ---------------------------------------------------------------------------


def test_asset_provenance_rejects_missing_symlink_bad_sha_and_nested_uppercase_fonts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ProvenanceViolation, match="cannot inspect asset"):
        assert_asset_provenance(tmp_path / "does_not_exist.ttf")

    asset = tmp_path / "linked.ttf"
    asset.write_bytes(b"font")
    real_lstat = os.lstat

    class _FakeSymlinkStat:
        st_mode = stat.S_IFLNK | 0o777
        st_nlink = 1
        st_file_attributes = 0

    monkeypatch.setattr(
        os,
        "lstat",
        lambda p: _FakeSymlinkStat() if Path(p) == asset else real_lstat(p),
    )
    with pytest.raises(ProvenanceViolation, match="symlink or reparse point"):
        assert_asset_provenance(asset)
    monkeypatch.setattr(os, "lstat", real_lstat)

    bad_font = tmp_path / "badsha.ttf"
    bad_font.write_bytes(b"font")
    bad_font.with_name(f"{bad_font.name}.provenance.json").write_text(
        json.dumps({"sha256": "not-a-valid-hex-digest"}), encoding="utf-8"
    )
    with pytest.raises(ProvenanceViolation, match="valid 64-hex"):
        assert_asset_provenance(bad_font)

    upper_dir = tmp_path / "fonts_upper"
    upper_dir.mkdir()
    (upper_dir / "BOLD.TTF").write_bytes(b"font")
    with pytest.raises(ProvenanceViolation, match="lacks provenance sidecar"):
        _assert_fonts_dir_provenance(upper_dir)

    nested_dir = tmp_path / "fonts_nested"
    (nested_dir / "sub").mkdir(parents=True)
    (nested_dir / "sub" / "Deep.OTF").write_bytes(b"font")
    with pytest.raises(ProvenanceViolation, match="lacks provenance sidecar"):
        _assert_fonts_dir_provenance(nested_dir)

    good_dir = tmp_path / "fonts_ok"
    _write_verified_font_dir(good_dir, "Vazirmatn.TTF")
    _assert_fonts_dir_provenance(good_dir)


def test_render_clip_cleans_up_staging_and_sfx_wav_on_early_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src.mp4"
    source.write_bytes(b"mp4")
    ass_path = _write_minimal_ass(tmp_path / "clip.ass", end_ms=5_000)
    out_dir = tmp_path / "out"
    output = out_dir / "clip.mp4"
    fake_ffmpeg = tmp_path / "ffmpeg"
    fake_ffmpeg.write_bytes(b"bin")
    _stub_render_preflight(monkeypatch, duration_ms=5_000)

    sfx_written: list[Path] = []

    def _fake_write_sfx(path: Path, *_a: Any, **_k: Any) -> Path:
        path.write_bytes(b"RIFFstub")
        sfx_written.append(path)
        return path

    monkeypatch.setattr(render_mod, "write_cinema_sfx_wav", _fake_write_sfx)

    with pytest.raises(RenderError, match="subtitle overlay file not found"):
        render_clip(
            _make_clip(0, 5_000),
            source,
            ass_path,
            FONTS_DIR,
            output,
            source_width=1920,
            source_height=1080,
            encoder=Encoder.X264,
            ffmpeg=fake_ffmpeg,
            for_review=True,
            cinema_music_mood="cinematic",
            subtitle_overlay_path=tmp_path / "missing_overlay.mov",
        )

    assert len(sfx_written) == 1
    assert not sfx_written[0].exists()
    assert not output.exists()
    assert list(out_dir.glob(".*")) == []
    assert list(out_dir.glob("*.sfx.wav")) == []

    with pytest.raises(RenderError, match="invalid frame rate"):
        render_clip(
            _make_clip(0, 5_000),
            source,
            ass_path,
            FONTS_DIR,
            output,
            source_width=1920,
            source_height=1080,
            encoder=Encoder.X264,
            ffmpeg=fake_ffmpeg,
            for_review=True,
            fps=float("nan"),
        )
    assert list(out_dir.glob(".*")) == []


def test_brand_configs_reject_filtergraph_injection_and_non_finite_values() -> None:
    injected = "#E50914:s=1x1,movie=/etc/passwd"
    with pytest.raises(ValueError, match="invalid FFmpeg color"):
        ProgressBarConfig(enabled=True, color=injected)

    with pytest.raises(ValueError, match="invalid FFmpeg color"):
        progress_bar_filter(10.0, color=injected)

    with pytest.raises(ValueError, match="positive and finite"):
        EndCardConfig(enabled=True, duration_s=float("nan"))

    with pytest.raises(ValueError, match="positive and finite"):
        EndCardConfig(enabled=True, duration_s=float("inf"))

    with pytest.raises(ValueError, match="positive and finite"):
        EndCardConfig(enabled=True, duration_s=cast(float, True))

    with pytest.raises(ValueError, match="invalid FFmpeg background_color"):
        EndCardConfig(enabled=True, background_color="#000000,null")

    with pytest.raises(ValueError, match="logo_opacity"):
        BrandKit(logo_opacity=float("nan"))

    assert ProgressBarConfig(enabled=True, color="#E50914@0.8").color == "#E50914@0.8"
    assert "color=0xFFD700@0.9" in progress_bar_filter(5.0, color="0xFFD700@0.9")


def test_measure_audio_loudness_fails_cleanly_when_ffmpeg_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src.mp4"
    source.write_bytes(b"mp4")
    monkeypatch.setattr(render_mod, "find_ffmpeg", lambda: None)
    with pytest.raises(RenderError, match="no ffmpeg available"):
        measure_audio_loudness(source=source, in_ms=0, duration_ms=1_000, binary=None)


def test_render_clip_split_screen_windows_validation_and_silence_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src.mp4"
    source.write_bytes(b"mp4")
    ass_path = _write_minimal_ass(tmp_path / "clip.ass", end_ms=5_000)
    out_dir = tmp_path / "out"
    output = out_dir / "clip.mp4"
    fake_ffmpeg = tmp_path / "ffmpeg"
    fake_ffmpeg.write_bytes(b"bin")
    _stub_render_preflight(monkeypatch, duration_ms=5_000)

    valid_win = ((500, 2_000, (0, 0, 640, 720), (640, 0, 640, 720)),)
    silence_plan = SilencePlan(
        clip_in_ms=0,
        clip_out_ms=5_000,
        threshold_ms=400,
        target_gap_ms=120,
        retained_intervals_ms=((500, 5_000),),
        removed_intervals_ms=((0, 500),),
        total_removed_ms=500,
    )

    with pytest.raises(ValueError, match="framed_before_silence=True"):
        render_clip(
            _make_clip(0, 5_000),
            source,
            ass_path,
            FONTS_DIR,
            output,
            source_width=1920,
            source_height=1080,
            encoder=Encoder.X264,
            ffmpeg=fake_ffmpeg,
            for_review=True,
            silence_plan=silence_plan,
            split_screen_windows=valid_win,
        )

    bad_cases = [
        (((2_000, 1_000, (0, 0, 640, 720), (640, 0, 640, 720)),), "invalid interval"),
        (((500, 2_000, (1500, 0, 640, 720), (640, 0, 640, 720)),), "exceeds source dimensions"),
        (((500, 2_000, (-10, 0, 640, 720), (640, 0, 640, 720)),), "non-negative"),
        (((500, 2_000, (0, 0, 0, 720), (640, 0, 640, 720)),), "must be positive"),
    ]
    for windows, expected_msg in bad_cases:
        with pytest.raises(ValueError, match=expected_msg):
            render_clip(
                _make_clip(0, 5_000),
                source,
                ass_path,
                FONTS_DIR,
                output,
                source_width=1920,
                source_height=1080,
                encoder=Encoder.X264,
                ffmpeg=fake_ffmpeg,
                for_review=True,
                split_screen_windows=windows,
            )
    assert list(out_dir.glob(".*")) == []


def test_crop_filter_preserves_vertical_face_framing_when_first_shot_has_no_face() -> None:
    filt = crop_filter(
        1920,
        1080,
        focus_x=960,
        face_center_y=None,
        face_height=None,
        per_shot_boxes=((0, 2_000, None, None), (2_000, 4_000, 320, 220)),
        clip_in_ms=0,
    )
    assert "540-out_h/2" in filt
    assert f"320-{FACE_COMPOSITION_LINE}*out_h" in filt
    assert r"if(lt(t\,1.998)" in filt


# ---------------------------------------------------------------------------
# 5. assembly.py (#14): atomic staging, parent dir, font provenance, script spill
# ---------------------------------------------------------------------------


def test_render_assembled_reel_atomic_staging_parent_dir_provenance_and_script_spill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.mp4"
    source.write_bytes(b"mp4")
    fake_ffmpeg = tmp_path / "ffmpeg"
    fake_ffmpeg.write_bytes(b"bin")

    s1 = _sentence(("سەرەتا", 1_000, 2_000))
    s2 = _sentence(("کۆتایی", 5_000, 6_000))
    reel = assemble_spans([[s1], [s2]])

    def _buildconf_ok(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="--enable-libass --enable-libharfbuzz --enable-libfribidi\n",
            stderr="",
        )

    monkeypatch.setattr(assembly_mod, "linked_libraries", lambda *_a, **_k: "")
    monkeypatch.setattr(assembly_mod, "build_ass", lambda *_a, **_k: "[Script Info]\n[Events]\n")

    # 1. Font provenance violation refused before render
    unverified_fonts = tmp_path / "bad_fonts"
    unverified_fonts.mkdir()
    (unverified_fonts / "Unverified.TTF").write_bytes(b"font")
    monkeypatch.setattr(subprocess, "run", lambda cmd, **_k: _buildconf_ok(cmd))
    with pytest.raises(ProvenanceViolation, match="lacks provenance sidecar"):
        render_assembled_reel(
            reel=reel,
            source_video_path=source,
            output_path=tmp_path / "prov_out" / "out.mp4",
            work_dir=tmp_path / "work_prov",
            fonts_dir=unverified_fonts,
            ffmpeg=fake_ffmpeg,
        )

    # 2. TimeoutExpired leaves no partial output_path and cleans staging (and creates parent dir)
    nested_out = tmp_path / "nested" / "deep" / "assembled.mp4"

    def _run_timeout(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        if "-buildconf" in cmd:
            return _buildconf_ok(cmd)
        Path(cmd[-1]).write_bytes(b"partial")
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=120.0)

    monkeypatch.setattr(subprocess, "run", _run_timeout)
    with pytest.raises(RenderError, match="timed out or failed"):
        render_assembled_reel(
            reel=reel,
            source_video_path=source,
            output_path=nested_out,
            work_dir=tmp_path / "work_timeout",
            fonts_dir=FONTS_DIR,
            ffmpeg=fake_ffmpeg,
        )
    assert nested_out.parent.is_dir()
    assert not nested_out.exists()
    assert list(nested_out.parent.glob(".*")) == []

    # 3. Non-zero exit leaves no partial output_path and cleans staging
    def _run_fail(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        if "-buildconf" in cmd:
            return _buildconf_ok(cmd)
        Path(cmd[-1]).write_bytes(b"partial")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="encode boom")

    monkeypatch.setattr(subprocess, "run", _run_fail)
    with pytest.raises(RenderError, match="exit 1"):
        render_assembled_reel(
            reel=reel,
            source_video_path=source,
            output_path=nested_out,
            work_dir=tmp_path / "work_fail",
            fonts_dir=FONTS_DIR,
            ffmpeg=fake_ffmpeg,
        )
    assert not nested_out.exists()
    assert list(nested_out.parent.glob(".*")) == []

    # 4. >8000 char filtergraph spills to -filter_complex_script and publishes atomically
    many_spans = [[_sentence((f"وشە{idx}", idx * 1_000, idx * 1_000 + 800))] for idx in range(70)]
    big_reel = assemble_spans(many_spans)
    spill_out = tmp_path / "spill" / "big.mp4"
    observed_scripts: list[tuple[Path, int]] = []

    def _run_spill(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        if "-buildconf" in cmd:
            return _buildconf_ok(cmd)
        assert "-filter_complex_script" in cmd
        assert "-filter_complex" not in cmd
        script_path = Path(cmd[cmd.index("-filter_complex_script") + 1])
        script_text = script_path.read_text(encoding="utf-8")
        observed_scripts.append((script_path, len(script_text)))
        Path(cmd[-1]).write_bytes(b"assembled-mp4-bytes")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _run_spill)
    produced = render_assembled_reel(
        reel=big_reel,
        source_video_path=source,
        output_path=spill_out,
        work_dir=tmp_path / "work_spill",
        fonts_dir=FONTS_DIR,
        ffmpeg=fake_ffmpeg,
    )
    assert produced == spill_out
    assert spill_out.read_bytes() == b"assembled-mp4-bytes"
    assert len(observed_scripts) == 1
    script_path, script_len = observed_scripts[0]
    assert script_len > 8_000
    assert not script_path.exists()
    assert list(spill_out.parent.glob(".*")) == []


# ---------------------------------------------------------------------------
# 6. audio_signals.py + cover.py (#12)
# ---------------------------------------------------------------------------


def test_analyze_sentence_audio_handles_trailing_incomplete_pcm_bytes(tmp_path: Path) -> None:
    wav_path = tmp_path / "trailing.wav"
    sr = 16_000
    n_frames = 3_200  # 200 ms of 16-bit stereo PCM (4 bytes/frame)
    t = np.arange(n_frames, dtype=np.float32) / sr
    tone = (0.25 * np.sin(2.0 * np.pi * 440.0 * t) * 32767.0).astype("<i2")
    stereo = np.column_stack([tone, tone]).reshape(-1)
    pcm_bytes = stereo.tobytes() + b"\x11\x22\x33"  # 3 trailing incomplete bytes

    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(stereo.tobytes())

    raw = bytearray(wav_path.read_bytes())
    data_idx = raw.index(b"data")
    riff_size = struct.unpack_from("<I", raw, 4)[0] + 3
    data_size = struct.unpack_from("<I", raw, data_idx + 4)[0] + 3
    struct.pack_into("<I", raw, 4, riff_size)
    struct.pack_into("<I", raw, data_idx + 4, data_size)
    raw.extend(b"\x11\x22\x33")
    wav_path.write_bytes(bytes(raw))

    decoded = audio_signals_mod._decode_pcm_mono_float32(pcm_bytes, n_channels=2, sampwidth=2)
    assert decoded.shape == (n_frames,)

    sent = _sentence(("سڵاو", 0, 200))
    stats = audio_signals_mod.analyze_sentence_audio(wav_path, [sent])
    assert len(stats) == 1
    assert math.isfinite(stats[0].rms_db)
    assert stats[0].rms_db > -30.0


def test_detect_laughter_empty_words_and_corrupt_wav(tmp_path: Path) -> None:
    missing = tmp_path / "missing.wav"
    assert audio_signals_mod.detect_laughter_and_reaction_spans(missing, ()) == ()

    corrupt = tmp_path / "corrupt.wav"
    corrupt.write_bytes(b"NOT_A_RIFF_WAV_FILE")
    words = (_word("سڵاو", 0, 400), _word("کوردستان", 1_000, 1_400))
    with pytest.raises(ValueError, match="Malformed WAV"):
        audio_signals_mod.detect_laughter_and_reaction_spans(corrupt, words)

    with pytest.raises(FileNotFoundError):
        audio_signals_mod.detect_laughter_and_reaction_spans(missing, words)


def test_select_cover_frame_writes_kurdish_utf8_path_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cv2

    video = tmp_path / "clip.mp4"
    video.write_bytes(b"stub")
    out_png = tmp_path / "کوردی_تێست" / "بەرگی_ڤیدیۆ.png"

    frame = np.full((64, 64, 3), 180, dtype=np.uint8)

    class _FakeCap:
        def isOpened(self) -> bool:
            return True

        def get(self, prop: int) -> float:
            if prop == cv2.CAP_PROP_FPS:
                return 25.0
            if prop == cv2.CAP_PROP_FRAME_COUNT:
                return 50.0
            return 0.0

        def set(self, _prop: int, _val: float) -> bool:
            return True

        def read(self) -> tuple[bool, np.ndarray[Any, Any]]:
            return True, frame.copy()

        def release(self) -> None:
            return None

    class _EmptyCascade:
        def detectMultiScale(self, *_a: Any, **_k: Any) -> tuple[Any, ...]:
            return ()

    monkeypatch.setattr(cv2, "VideoCapture", lambda _p: _FakeCap())
    monkeypatch.setattr(cover_mod, "_load_cascades", lambda: (_EmptyCascade(), _EmptyCascade()))

    res = cover_mod.select_cover_frame(
        video, out_png, in_ms=0, out_ms=1_000, sample_interval_ms=500
    )
    assert res.cover_path == out_png
    assert out_png.is_file()
    raw = out_png.read_bytes()
    assert raw.startswith(b"\x89PNG\r\n\x1a\n")
    assert list(out_png.parent.glob(".*.tmp")) == []


# ---------------------------------------------------------------------------
# 7. reframe.py + pipeline.py + video_input.py + keyframes.py + wsl_setup.py
# ---------------------------------------------------------------------------


def test_face_and_speaker_trackers_reject_invalid_detector_kind_and_fail_stop_yunet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError, match="detector_kind"):
        OpenCvFaceTracker(detector_kind="bogus")

    with pytest.raises(ValueError, match="detector_kind"):
        MotionSpeakerTracker(detector_kind="bogus")

    cascade_calls: list[str] = []
    import cv2

    monkeypatch.setattr(
        cv2,
        "CascadeClassifier",
        lambda path: cascade_calls.append(str(path)),
    )
    missing_model = tmp_path / "missing_yunet.onnx"
    dummy_video = tmp_path / "dummy.mp4"
    dummy_video.write_bytes(b"mp4")

    with pytest.raises(RuntimeError, match="YuNet face detector requested"):
        OpenCvFaceTracker(detector_kind="yunet", yunet_model_path=missing_model).track(
            dummy_video, 0, 1_000
        )
    assert cascade_calls == []

    turns = (Segment(speaker="SPEAKER_00", start_ms=0, end_ms=1_000),)
    with pytest.raises(RuntimeError, match="YuNet face detector requested"):
        MotionSpeakerTracker(detector_kind="yunet", yunet_model_path=missing_model).track_speakers(
            dummy_video, 0, 1_000, turns
        )
    assert cascade_calls == []

    fake_model = tmp_path / "yunet.onnx"
    fake_model.write_bytes(b"onnx")

    class _ExplodingYuNet:
        def setInputSize(self, _size: tuple[int, int]) -> None:
            return None

        def detect(self, _frame: Any) -> tuple[int, Any]:
            raise RuntimeError("onnx runtime boom")

    class _FakeCap:
        def isOpened(self) -> bool:
            return True

        def set(self, _prop: int, _val: float) -> bool:
            return True

        def read(self) -> tuple[bool, np.ndarray[Any, Any]]:
            return True, np.zeros((120, 160, 3), dtype=np.uint8)

        def release(self) -> None:
            return None

    fake_yn = types.SimpleNamespace(create=lambda *_a, **_k: _ExplodingYuNet())
    monkeypatch.setattr(cv2, "FaceDetectorYN", fake_yn, raising=False)
    monkeypatch.setattr(cv2, "VideoCapture", lambda _p: _FakeCap())

    with pytest.raises(RuntimeError, match="YuNet face detection failed"):
        OpenCvFaceTracker(sample_fps=2.0, detector_kind="yunet", yunet_model_path=fake_model).track(
            dummy_video, 0, 1_000
        )
    assert cascade_calls == []

    class _EmptyYuNet:
        def setInputSize(self, _size: tuple[int, int]) -> None:
            return None

        def detect(self, _frame: Any) -> tuple[int, None]:
            return 1, None

    monkeypatch.setattr(
        cv2,
        "FaceDetectorYN",
        types.SimpleNamespace(create=lambda *_a, **_k: _EmptyYuNet()),
        raising=False,
    )
    points = OpenCvFaceTracker(
        sample_fps=2.0, detector_kind="yunet", yunet_model_path=fake_model
    ).track(dummy_video, 0, 500)
    assert points == ()
    assert cascade_calls == []


def test_compute_two_person_split_crops_even_dims_and_rejects_under_2() -> None:
    for sw, sh in ((1920, 1080), (640, 360), (1919, 1079), (3, 3)):
        top_crop, bot_crop = compute_two_person_split_crops(sw, sh, sw // 3, (2 * sw) // 3)
        for cx, cy, cw, ch in (top_crop, bot_crop):
            assert cw >= 2 and cw % 2 == 0
            assert ch >= 2 and ch % 2 == 0
            assert cx >= 0 and cx + cw <= sw
            assert cy >= 0 and cy + ch <= sh

    with pytest.raises(ValueError, match="at least 2x2"):
        compute_two_person_split_crops(1, 1080, 0, 0)

    with pytest.raises(ValueError, match="at least 2x2"):
        compute_two_person_split_crops(1920, 1, 100, 200)

    with pytest.raises(ValueError, match="pane_aspect_ratio must be positive"):
        compute_two_person_split_crops(1920, 1080, 480, 1440, pane_aspect_ratio=float("nan"))


def test_resolve_camera_rejects_invalid_non_face_layout(tmp_path: Path) -> None:
    source = tmp_path / "src.mp4"
    source.write_bytes(b"mp4")
    ingested = IngestResult(
        media_id="m1",
        source=str(source),
        source_sha256="b" * 64,
        audio_path=str(tmp_path / "a.wav"),
        proxy_path=str(tmp_path / "p.mp4"),
        duration_ms=5_000,
        shot_cuts_ms=(),
        speech=(),
        diarization=None,
    )
    boundary = Boundary(
        anchor_in_ms=0,
        anchor_out_ms=5_000,
        final_in_ms=0,
        final_out_ms=5_000,
        in_extended_by=None,
        out_extended_by=None,
        sentence_complete=True,
    )
    with pytest.raises(ValueError, match="invalid non_face_layout"):
        pipeline_mod._resolve_camera(
            source,
            ingested,
            boundary,
            speaker_tracker=None,
            subject_tracker=None,
            two_person_split="never",
            profile="default",
            ffmpeg=None,
            non_face_layout="static_centre",
        )


def test_video_input_and_keyframes_timeout_and_image_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_ffmpeg = tmp_path / "ffmpeg"
    fake_ffmpeg.write_bytes(b"bin")
    source = tmp_path / "video.mp4"
    source.write_bytes(b"mp4")

    def _raise_timeout(cmd: list[str], **_k: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=30.0)

    window = SceneWindow(
        media_id="m1", scene_index=0, window_index=0, in_ms=0, out_ms=2_000, fps=2.0
    )
    monkeypatch.setattr(subprocess, "run", _raise_timeout)
    with pytest.raises(VideoInputError, match="ffmpeg timed out"):
        extract_window_frames(source, window, tmp_path / "vframes", ffmpeg=fake_ffmpeg)

    kf_work = tmp_path / "kf_work"
    monkeypatch.setattr(subprocess, "run", _raise_timeout)
    with pytest.raises(KeyframeError, match="ffmpeg timed out"):
        extract_judge_frames(source, 0, 2_000, kf_work, count=4, ffmpeg=fake_ffmpeg)
    assert list(kf_work.glob(".judge-*")) == []

    # load_window_images closes image handles via context manager so cleanup succeeds on Windows
    closed_paths: list[Path] = []

    class _FakeImg:
        def __init__(self, path: Path) -> None:
            self._path = path

        def __enter__(self) -> _FakeImg:
            return self

        def __exit__(self, *_exc: object) -> None:
            closed_paths.append(self._path)

        def convert(self, mode: str) -> str:
            return f"{self._path.name}:{mode}"

    fake_image_mod = types.SimpleNamespace(open=lambda p: _FakeImg(Path(p)))
    fake_pil = types.ModuleType("PIL")
    fake_pil.Image = fake_image_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "PIL", fake_pil)

    frame_dir = tmp_path / "owned_frames"
    frame_dir.mkdir()
    img_path = frame_dir / "000_0001.jpg"
    img_path.write_bytes(b"jpg")
    wf = WindowFrames(
        window=window,
        paths=(img_path,),
        _owner_dir=frame_dir,
        _owner_identity=video_input_mod._owned_directory_identity(frame_dir),
    )
    loaded = load_window_images(wf)
    assert loaded == ["000_0001.jpg:RGB"]
    assert closed_paths == [img_path]
    wf.cleanup()
    assert not frame_dir.exists()


def test_wsl_native_path_handles_posix_unc_paths() -> None:
    assert (
        wsl_native_path(cast(Path, PurePosixPath(r"\\wsl.localhost\Ubuntu\home\ai\m")))
        == "/home/ai/m"
    )
    assert wsl_native_path(cast(Path, PurePosixPath(r"\\wsl.localhost\Ubuntu"))) == "/"
    assert (
        wsl_native_path(cast(Path, PurePosixPath(r"\\wsl$\Ubuntu-24.04\tmp\model.pt")))
        == "/tmp/model.pt"
    )
    assert wsl_native_path(cast(Path, PurePosixPath("/home/ai/local"))) is None


# ---------------------------------------------------------------------------
# 8. Linux CI branch coverage portability tests (#39 Section 1)
# ---------------------------------------------------------------------------


def test_clip_probe_ffmpeg_version_portability_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HAWEDIT_FFMPEG", raising=False)
    fake_repo = tmp_path / "repo"
    fake_clip_file = fake_repo / "src" / "hawedit" / "clip.py"
    fake_clip_file.parent.mkdir(parents=True)
    fake_clip_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(clip_mod, "__file__", str(fake_clip_file))

    path_ffmpeg = tmp_path / "usr_bin_ffmpeg"
    path_ffmpeg.write_bytes(b"bin")
    monkeypatch.setattr(
        shutil, "which", lambda name: str(path_ffmpeg) if name == "ffmpeg" else None
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_k: subprocess.CompletedProcess(
            cmd, 0, stdout="ffmpeg version 8.1.1-which\n", stderr=""
        ),
    )
    assert clip_mod._probe_ffmpeg_version() == "ffmpeg version 8.1.1-which"

    vendored = fake_repo / ".ffmpeg" / "ffmpeg"
    vendored.parent.mkdir(parents=True)
    vendored.write_bytes(b"bin")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_k: subprocess.CompletedProcess(
            cmd, 0, stdout="ffmpeg version 8.1.1-vendored\n", stderr=""
        ),
    )
    assert clip_mod._probe_ffmpeg_version() == "ffmpeg version 8.1.1-vendored"


def test_captions_find_ffmpeg_portability_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_bin = tmp_path / "env_ffmpeg"
    env_bin.write_bytes(b"bin")
    monkeypatch.setenv("HAWEDIT_FFMPEG", str(env_bin))
    assert captions_mod.find_ffmpeg() == env_bin

    monkeypatch.delenv("HAWEDIT_FFMPEG", raising=False)
    fake_repo = tmp_path / "repo_caps"
    fake_caps_file = fake_repo / "src" / "hawedit" / "captions.py"
    fake_caps_file.parent.mkdir(parents=True)
    fake_caps_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(captions_mod, "__file__", str(fake_caps_file))

    from hawedit import ffmpeg_setup as ffmpeg_setup_mod

    monkeypatch.setattr(ffmpeg_setup_mod, "default_ffmpeg_dir", lambda: tmp_path / "empty_user_dir")
    which_bin = tmp_path / "system_ffmpeg"
    which_bin.write_bytes(b"bin")
    monkeypatch.setattr(shutil, "which", lambda name: str(which_bin) if name == "ffmpeg" else None)
    assert captions_mod.find_ffmpeg() == which_bin

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    assert captions_mod.find_ffmpeg() is None


def test_render_linked_libraries_portability_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ffmpeg = tmp_path / "ffmpeg"
    ffmpeg.write_bytes(b"bin")

    def _raise_oserror(*_a: Any, **_k: Any) -> Any:
        raise FileNotFoundError("ldd not found")

    monkeypatch.setattr(subprocess, "run", _raise_oserror)
    assert linked_libraries(ffmpeg) == ""

    expected_out = "\tlibass.so.9 => /usr/lib/libass.so.9 (0x0000)\n"
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_k: subprocess.CompletedProcess(cmd, 0, stdout=expected_out, stderr=""),
    )
    assert linked_libraries(ffmpeg) == expected_out


# ---------------------------------------------------------------------------
# 9. Wave 2 Round-2 Adversarial Review Fixes (#55/#58/#59)
# ---------------------------------------------------------------------------


def test_fonts_dir_provenance_rejects_disguised_files_and_accepts_repo_fonts(
    tmp_path: Path,
) -> None:
    # Real repository assets/fonts/ (verified fonts + OFL/COPYRIGHT notices) passes cleanly
    _assert_fonts_dir_provenance(FONTS_DIR)

    disguised_cases: list[tuple[str, bytes, str]] = [
        ("Vazirmatn.otc", b"OTTOfake", "lacks provenance sidecar"),
        ("Vazirmatn.bin", b"binary-font", "unverified file refused"),
        ("Vazirmatn_noext", b"no-extension-font", "unverified file refused"),
        ("OFL.txt", b"License text\x00with binary", "binary data refused"),
        ("NOTICE.txt", b"%!PS-AdobeFont-1.0: EvilFont\n", "disguised font payload"),
        ("TYPE1.md", b"%!FontType1-1.0: EvilFont\n", "disguised font payload"),
        ("BITMAP.txt", b"STARTFONT 2.1\n", "disguised font payload"),
        (
            "orphan.ttf.provenance.json",
            json.dumps({"sha256": "a" * 64}).encode("utf-8"),
            "orphan provenance sidecar",
        ),
    ]
    for idx, (filename, payload, expected_msg) in enumerate(disguised_cases):
        fdir = tmp_path / f"fdir_{idx}"
        _write_verified_font_dir(fdir, "Good.ttf")
        (fdir / filename).write_bytes(payload)
        with pytest.raises(ProvenanceViolation, match=expected_msg):
            _assert_fonts_dir_provenance(fdir)


def test_render_clip_checks_fonts_dir_provenance_before_kurdish_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src.mp4"
    source.write_bytes(b"mp4")
    ass_path = _write_minimal_ass(tmp_path / "clip.ass", end_ms=5_000)
    output = tmp_path / "out" / "clip.mp4"
    fake_ffmpeg = tmp_path / "ffmpeg"
    fake_ffmpeg.write_bytes(b"bin")
    bad_fonts = tmp_path / "bad_fonts"
    bad_fonts.mkdir()
    (bad_fonts / "disguised.bin").write_bytes(b"not-a-verified-font")

    _stub_render_preflight(monkeypatch, duration_ms=5_000)
    # Restore real provenance check and ensure Kurdish coverage is NOT called beforehand.
    monkeypatch.setattr(render_mod, "_assert_fonts_dir_provenance", _assert_fonts_dir_provenance)
    coverage_called: list[bool] = []

    def _fail_if_called(*_a: Any, **_k: Any) -> None:
        coverage_called.append(True)
        raise AssertionError("assert_ass_fonts_cover_kurdish ran before provenance check")

    monkeypatch.setattr(render_mod, "assert_ass_fonts_cover_kurdish", _fail_if_called)

    with pytest.raises(ProvenanceViolation, match="unverified file refused"):
        render_clip(
            _make_clip(0, 5_000),
            source,
            ass_path,
            bad_fonts,
            output,
            source_width=1920,
            source_height=1080,
            encoder=Encoder.X264,
            ffmpeg=fake_ffmpeg,
            for_review=True,
        )
    assert coverage_called == []


def test_asset_provenance_verifies_fstat_identity_and_nofollow_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asset = _write_verified_font_dir(tmp_path / "fonts", "Secure.ttf")
    real_open = os.open
    real_fstat = os.fstat
    seen_flags: list[int] = []
    asset_fds: set[int] = set()

    def _spy_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        fd = real_open(path, flags, *args, **kwargs)
        if Path(path) == asset:
            seen_flags.append(flags)
            asset_fds.add(fd)
        return fd

    # 1. Clean path passes and uses O_NOFOLLOW when platform defines it
    monkeypatch.setattr(os, "open", _spy_open)
    assert_asset_provenance(asset)
    assert len(seen_flags) == 1
    expected_nofollow = getattr(os, "O_NOFOLLOW", 0)
    assert (seen_flags[0] & expected_nofollow) == expected_nofollow

    # 2. fstat identity mismatch on asset open (TOCTOU swap) -> ProvenanceViolation
    class _SwappedStat:
        st_mode = stat.S_IFREG | 0o644
        st_nlink = 1
        st_dev = 999_999
        st_ino = 888_888
        st_size = 14
        st_mtime_ns = 0
        st_ctime_ns = 0

    asset_fds.clear()
    monkeypatch.setattr(
        os,
        "fstat",
        lambda fd: _SwappedStat() if fd in asset_fds else real_fstat(fd),
    )
    with pytest.raises(ProvenanceViolation, match="changed or is not a regular file while opening"):
        assert_asset_provenance(asset)
    monkeypatch.setattr(os, "fstat", real_fstat)

    # 3. fstat ctime change mid-hash on asset descriptor -> ProvenanceViolation
    asset_fds.clear()
    asset_fstat_calls = 0

    def _mutated_second_fstat(fd: int) -> Any:
        nonlocal asset_fstat_calls
        st = real_fstat(fd)
        if fd not in asset_fds:
            return st
        asset_fstat_calls += 1
        if asset_fstat_calls == 2:
            return types.SimpleNamespace(
                st_mode=st.st_mode,
                st_nlink=st.st_nlink,
                st_dev=st.st_dev,
                st_ino=st.st_ino,
                st_size=st.st_size,
                st_mtime_ns=st.st_mtime_ns,
                st_ctime_ns=st.st_ctime_ns + 1,
            )
        return st

    monkeypatch.setattr(os, "fstat", _mutated_second_fstat)
    with pytest.raises(ProvenanceViolation, match="changed while being verified"):
        assert_asset_provenance(asset)
    assert asset_fstat_calls == 2


def test_detect_laughter_streams_candidate_gaps_in_bounded_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = tmp_path / "episode_gap.wav"
    sr = 16_000
    total_s = 4.0
    n_samples = int(sr * total_s)
    signal = np.zeros(n_samples, dtype=np.float32)

    # Place 4 rhythmic laugh syllables (5 Hz bursts) inside a 3.0 s inter-word gap [300..3300 ms]
    for burst_ms in (1_000, 1_200, 1_400, 1_600):
        s0 = int(burst_ms * sr / 1000)
        s1 = int((burst_ms + 80) * sr / 1000)
        t = np.arange(s1 - s0, dtype=np.float32) / sr
        signal[s0:s1] = 0.55 * np.sin(2.0 * np.pi * 380.0 * t)

    pcm = (np.clip(signal, -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())

    read_sizes: list[int] = []
    real_wave_open = wave.open

    class _SpyWaveRead:
        def __init__(self, inner: wave.Wave_read) -> None:
            self._inner = inner

        def __enter__(self) -> _SpyWaveRead:
            self._inner.__enter__()
            return self

        def __exit__(self, *args: object) -> None:
            self._inner.__exit__(*args)

        def readframes(self, nframes: int) -> bytes:
            read_sizes.append(nframes)
            return self._inner.readframes(nframes)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    monkeypatch.setattr(
        wave,
        "open",
        lambda path, mode="rb": _SpyWaveRead(real_wave_open(path, mode)),
    )
    words = (_word("سڵاو", 0, 300), _word("کوردستان", 3_300, 3_600))
    spans = audio_signals_mod.detect_laughter_and_reaction_spans(wav_path, words)

    assert len(spans) >= 1
    assert any(span.kind == "laughter" for span in spans)
    assert len(read_sizes) >= 3
    assert max(read_sizes) <= sr  # bounded ~1 s chunks, never whole multi-second gap or WAV


@pytest.mark.parametrize(
    ("intervals", "clip_duration_ms"),
    [
        ([(-100, 5_000)], 5_000),
        ([(-100, 5_000)], None),
        ([(-500, -100)], 5_000),
        ([(0, 0)], 5_000),
        ([(0, 0)], None),
        ([(0, -100)], 5_000),
        ([(0, 1_000), (1_500, 1_500)], 5_000),
        ([(0, 1_000), (-10, 500)], 5_000),
    ],
)
def test_silence_trim_filter_rejects_invalid_single_and_multi_intervals(
    intervals: list[tuple[int, int]], clip_duration_ms: int | None
) -> None:
    with pytest.raises(ValueError, match="invalid retained silence interval"):
        silence_trim_filter(intervals, clip_duration_ms=clip_duration_ms)


def test_measure_fps_fallback_from_zero_numerator_and_rejects_zero_ms_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = tmp_path / "fps_zero.mp4"
    video.write_bytes(b"01234567")
    ffprobe = tmp_path / "ffprobe"
    ffprobe.write_bytes(b"bin")

    def _mock_probe(payload: dict[str, Any]) -> None:
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, **_k: subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps(payload), stderr=""
            ),
        )

    _mock_probe(
        {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 1080,
                    "height": 1920,
                    "avg_frame_rate": "0/1",
                    "r_frame_rate": "30/1",
                    "duration": "6.0",
                }
            ],
            "format": {"duration": "6.0"},
        }
    )
    video_meas, _audio, _summary = probe_container(video, ffprobe)
    assert video_meas.fps == pytest.approx(30.0)
    assert video_meas.fps_ratio == "30/1"

    _mock_probe(
        {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 1080,
                    "height": 1920,
                    "avg_frame_rate": "25/1",
                    "duration": "0.0001",
                }
            ],
            "format": {"duration": "0.0001"},
        }
    )
    with pytest.raises(MeasureError, match="non-positive duration"):
        probe_container(video, ffprobe)


def test_v8_spliced_director_proxy_trailing_trim_and_empty_filter_fail_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src.mp4"
    source.write_bytes(b"mp4")
    ffmpeg = tmp_path / "ffmpeg"
    ffmpeg.write_bytes(b"bin")
    out_mp4 = tmp_path / "proxy.mp4"

    # 1. Trailing-only single-interval trim emits valid trim/atrim (not empty leading ';')
    captured: list[list[str]] = []

    def _fake_run(cmd: list[str], **_k: Any) -> subprocess.CompletedProcess[str]:
        captured.append(cmd)
        Path(cmd[-1]).write_bytes(b"proxy-mp4")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    trailing_plan = SilencePlan(
        clip_in_ms=10_000,
        clip_out_ms=15_000,
        threshold_ms=400,
        target_gap_ms=120,
        retained_intervals_ms=((0, 4_200),),
        removed_intervals_ms=((4_200, 5_000),),
        total_removed_ms=800,
    )
    produced = _build_spliced_director_proxy(
        source,
        clip_in_ms=10_000,
        clip_out_ms=15_000,
        silence_plan=trailing_plan,
        assembly_spans=None,
        out_mp4=out_mp4,
        ffmpeg=ffmpeg,
    )
    assert produced == out_mp4
    assert len(captured) == 1
    fc = captured[0][captured[0].index("-filter_complex") + 1]
    assert not fc.startswith(";")
    assert "trim=start=0.000:end=4.200" in fc
    assert "atrim=start=0.000:end=4.200" in fc

    # 2. Empty trim filter when total_removed_ms > 0 raises V8CompileError
    empty_plan = SilencePlan(
        clip_in_ms=10_000,
        clip_out_ms=15_000,
        threshold_ms=400,
        target_gap_ms=120,
        retained_intervals_ms=((0, 5_000),),
        removed_intervals_ms=((0, 500),),
        total_removed_ms=500,
    )
    with pytest.raises(V8CompileError, match="empty trim filter"):
        _build_spliced_director_proxy(
            source,
            clip_in_ms=10_000,
            clip_out_ms=15_000,
            silence_plan=empty_plan,
            assembly_spans=None,
            out_mp4=tmp_path / "proxy2.mp4",
            ffmpeg=ffmpeg,
        )


def test_escape_filter_path_escapes_edge_whitespace_and_assembly_checks_buildconf_rc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead_escaped = _escape_filter_path(cast(Path, PurePosixPath(" leading.ass")))
    assert lead_escaped == r"\\\ leading.ass"

    trail_escaped = _escape_filter_path(cast(Path, PurePosixPath("dir/trailing.ass ")))
    assert trail_escaped == r"dir/trailing.ass\\\ "

    both_escaped = _escape_filter_path(cast(Path, PurePosixPath("  mid name\t")))
    assert both_escaped == "\\\\\\ \\\\\\ mid name\\\\\\\t"

    # render_assembled_reel fails cleanly when ffmpeg -buildconf exits non-zero
    source = tmp_path / "src.mp4"
    source.write_bytes(b"mp4")
    fake_ffmpeg = tmp_path / "ffmpeg"
    fake_ffmpeg.write_bytes(b"bin")
    reel = assemble_spans([[_sentence(("سڵاو", 0, 1_000))]])

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_k: subprocess.CompletedProcess(
            cmd,
            1,
            stdout="--enable-libass --enable-libharfbuzz --enable-libfribidi\n",
            stderr="buildconf error",
        ),
    )
    with pytest.raises(RenderError, match="failed to read ffmpeg build configuration"):
        render_assembled_reel(
            reel=reel,
            source_video_path=source,
            output_path=tmp_path / "out.mp4",
            work_dir=tmp_path / "work",
            fonts_dir=FONTS_DIR,
            ffmpeg=fake_ffmpeg,
        )
