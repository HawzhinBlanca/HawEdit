"""V20 Cinema Signal Forensics tests (D-399): seam clicks, crop stability, LRA, CPS, VMAF, HTML."""

from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path
from typing import Any

import numpy as np
import pytest

import hawedit.measure as measure_mod
import hawedit.render as render_mod
import hawedit.v8.compiler as compiler_mod
from hawedit.assembly import AssemblySpan
from hawedit.boundary import Boundary
from hawedit.clip import Clip, ClipTranscript, DiscoveryPath, Editorial, Output, Provenance, Qc
from hawedit.sentences import Sentence
from hawedit.transcripts import AsrProvenance, Word
from hawedit.v8.asd import LockedShotCrop, measure_crop_stability
from hawedit.v8.compiler import (
    LockedCropWindow,
    VideoGrillReport,
    grill_rendered_v8_video,
    measure_audio_seam_clicks_db,
    measure_clip_vmaf,
)
from hawedit.v8.delivery_pack import ClientDeliveryPack, write_client_review_html


def test_v20_seam_click_detector_flags_dc_step_and_passes_crossfaded_seam(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Un-faded DC/phase step click triggers defect; 12 ms crossfaded seam & plosive pass."""
    sr = 48_000
    n = sr * 2  # 2.0 s
    cut_idx = sr  # seam at 1000 ms
    t = np.arange(n, dtype=np.float64) / sr
    # 300 Hz speech-like carrier (amp=10000); invert phase abruptly at 1000 ms for a DC/step click.
    raw = 10_000.0 * np.cos(2.0 * math.pi * 300.0 * t)
    stepped = raw.copy()
    stepped[cut_idx:] = -raw[cut_idx:]

    click_db, defects = measure_audio_seam_clicks_db(stepped.astype(np.int16), sr, (1_000,))
    assert click_db is not None and click_db > 18.0
    assert len(defects) == 1
    assert "seam_click" in defects[0]

    # Smooth 12 ms quarter-sine fade-out / fade-in across the exact same phase-inverted seam.
    smooth = stepped.copy()
    fade_n = int(0.012 * sr)
    ramp = np.sin(0.5 * math.pi * np.linspace(0.0, 1.0, fade_n))
    smooth[cut_idx - fade_n : cut_idx] *= ramp[::-1]
    smooth[cut_idx : cut_idx + fade_n] *= ramp

    smooth_db, smooth_defects = measure_audio_seam_clicks_db(smooth.astype(np.int16), sr, (1_000,))
    assert smooth_db is not None and smooth_db < 18.0
    assert smooth_defects == ()

    # Natural speech plosive (rises smoothly over 2 ms, well below single-sample digital step).
    plosive = 4_000.0 * np.sin(2.0 * math.pi * 220.0 * t)
    burst_n = int(0.002 * sr)
    plosive[cut_idx : cut_idx + burst_n] += 11_000.0 * np.sin(
        math.pi * np.linspace(0.0, 1.0, burst_n)
    )
    _, plosive_defects = measure_audio_seam_clicks_db(plosive.astype(np.int16), sr, (1_000,))
    assert plosive_defects == ()

    # Verify render_clip enforces >= 12 ms qsin micro-fade even if caller passes tiny crossfade_ms.
    captured: list[str] = []
    ass = tmp_path / "c.ass"
    ass.write_text(
        "[Script Info]\nPlayResX: 1080\nPlayResY: 1920\n"
        "[V4+ Styles]\nStyle: Default,Vazirmatn,60,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,"
        "0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1\n"
        "[Events]\nDialogue: 0,0:00:00.10,0:00:01.00,Default,,0,0,0,,سڵاو\n",
        encoding="utf-8",
    )
    fonts = tmp_path / "fonts"
    fonts.mkdir()
    src = tmp_path / "src.mp4"
    src.write_bytes(b"mp4")
    out = tmp_path / "out.mp4"

    class _FakeProc:
        def __init__(self, stdout: str = "") -> None:
            self.returncode = 0
            self.stdout = stdout
            self.stderr = b""

    def _fake_run(cmd: list[str], **_kwargs: Any) -> _FakeProc:
        if "-version" in cmd:
            return _FakeProc("ffmpeg version 7.0")
        if "-buildconf" in cmd:
            return _FakeProc("--enable-libass --enable-libharfbuzz --enable-libfribidi")
        if "-filter_complex" in cmd:
            captured.append(cmd[cmd.index("-filter_complex") + 1])
        for tok in cmd:
            if tok.endswith(".mp4") and tok != str(src):
                Path(tok).write_bytes(b"encoded")
        return _FakeProc()

    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr(render_mod, "assert_rtl_stack", lambda *a, **k: None)
    monkeypatch.setattr(render_mod, "linked_libraries", lambda *a, **k: "")
    monkeypatch.setattr(render_mod, "encoder_available", lambda *a, **k: True)
    monkeypatch.setattr(render_mod, "assert_ass_fonts_cover_kurdish", lambda *a, **k: None)
    monkeypatch.setattr(render_mod, "probe_duration_ms", lambda *a, **k: 3_000)
    monkeypatch.setattr(render_mod, "frame_duration_ms", lambda *a, **k: 40)

    s1 = Sentence(words=(Word("سڵاو", 0, 1_000, 1.0),), complete=True)
    s2 = Sentence(words=(Word("دونیا", 1_200, 2_800, 1.0),), complete=True)
    spans = (
        AssemblySpan(0, 0, 1_200, 1_200, (s1,)),
        AssemblySpan(1, 1_200, 3_000, 1_800, (s2,)),
    )
    clip = Clip(
        clip_id="seam-guard",
        media_id="src",
        media_sha256="0" * 64,
        in_ms=0,
        out_ms=3_000,
        discovery_path=DiscoveryPath.VERBAL,
        boundary=Boundary(0, 3_000, 0, 3_000, None, None, True, 1.0),
        transcript=ClipTranscript(
            "سڵاو دونیا",
            "سڵاو دونیا",
            None,
            (Word("سڵاو", 0, 1_000, 1.0), Word("دونیا", 1_500, 2_500, 1.0)),
            AsrProvenance("omniASR_LLM_7B_v2"),
        ),
        editorial=Editorial(0.9, True, 1.0, 0.0, 0.9, "v8", "gemini-4-carbon"),
        output=Output("t", "d", "active", "tiktok", (3_000,)),
        qc=Qc(auto_pass=True),
        provenance=Provenance.current(),
    )
    render_mod.render_clip(
        clip,
        src,
        ass,
        fonts,
        out,
        1920,
        1080,
        encoder=render_mod.Encoder.X264,
        ffmpeg=Path("ffmpeg"),
        reframe=render_mod.Reframe.STATIC_CENTRE,
        fps=25.0,
        for_review=True,
        assembly_spans=spans,
        assembly_crossfade_ms=4,
    )
    assert len(captured) == 1
    assert "afade=t=out:st=1.188:d=0.012:curve=qsin" in captured[0]
    assert "afade=t=in:st=0:d=0.012:curve=qsin" in captured[0]


def test_v20_measure_crop_stability_locked_vs_jittering() -> None:
    """Locked shots prove 0.0 px RMS jitter; drifting same-shot crops surface exact RMS."""
    locked = (
        LockedShotCrop(
            0, 4_000, focus_x_px=480, face_center_y_px=380, face_height_px=240, active_track_id=1
        ),
        LockedShotCrop(
            4_000,
            8_000,
            focus_x_px=480,
            face_center_y_px=380,
            face_height_px=240,
            active_track_id=1,
        ),
        LockedShotCrop(
            8_000,
            12_000,
            focus_x_px=1420,
            face_center_y_px=390,
            face_height_px=240,
            active_track_id=2,
        ),
    )
    jitter_locked, eye_locked = measure_crop_stability(locked, source_height=1080)
    assert jitter_locked == 0.0
    assert eye_locked is not None and 0.30 <= eye_locked <= 0.36

    jittery = (
        LockedCropWindow(
            0, 1_000, focus_x_px=960, face_center_y_px=380, face_height_px=240, active_track_id=1
        ),
        LockedCropWindow(
            1_000,
            2_000,
            focus_x_px=975,
            face_center_y_px=384,
            face_height_px=240,
            active_track_id=1,
        ),
        LockedCropWindow(
            2_000,
            3_000,
            focus_x_px=955,
            face_center_y_px=376,
            face_height_px=240,
            active_track_id=1,
        ),
    )
    jitter_bad, eye_bad = measure_crop_stability(jittery, source_height=1080)
    expected_rms = round(math.sqrt(((15**2 + 4**2) + (20**2 + 8**2)) / 2.0), 3)
    assert jitter_bad == pytest.approx(expected_rms)
    assert eye_bad is not None and 0.30 <= eye_bad <= 0.36

    assert measure_crop_stability(()) == (0.0, None)


def test_v20_video_grill_report_serializes_signal_forensics_and_lra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """VideoGrillReport serializes new telemetry and grill parses LRA + SRT CPS in one pass."""
    mp4 = tmp_path / "clip01.v8.mp4"
    mp4.write_bytes(b"\x00" * 64)
    srt = tmp_path / "clip01.v8.srt"
    srt.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nسڵاو هاوڕێیان\n\n"
        "2\n00:00:01,000 --> 00:00:01,500\nتاقیکردنەوە\n",
        encoding="utf-8",
    )
    fake_frames = bytes([128] * (compiler_mod._GRILL_SCAN_W * compiler_mod._GRILL_SCAN_H * 4))
    audio_stderr = (
        "Peak level dB: -1.200000\n"
        "Flat factor: 0.000000\n"
        '{\n\t"input_i" : "-14.10",\n\t"input_tp" : "-1.15",\n'
        '\t"input_lra" : "4.60",\n\t"input_thresh" : "-24.50",\n'
        '\t"target_offset" : "0.10"\n}\n'
    )
    audio_calls = 0

    def _fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[Any]:
        nonlocal audio_calls
        if any("rawvideo" in str(a) for a in cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout=fake_frames, stderr=b"")
        audio_calls += 1
        assert any("loudnorm=" in str(a) for a in cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=audio_stderr)

    monkeypatch.setattr(compiler_mod, "probe_duration_ms", lambda *_a, **_k: 2_000)
    monkeypatch.setattr(compiler_mod, "frame_rate", lambda *_a, **_k: 25.0)
    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr(
        measure_mod,
        "probe_vmaf",
        lambda *_a, **_k: measure_mod.VmafMeasurement(vmaf_score=93.84, psnr_db=None),
    )

    ref = tmp_path / "ref.mp4"
    ref.write_bytes(b"\x00" * 64)
    crops = (
        LockedCropWindow(
            0, 2_000, focus_x_px=960, face_center_y_px=380, face_height_px=240, active_track_id=1
        ),
    )
    report = grill_rendered_v8_video(
        mp4,
        ffmpeg=Path("ffmpeg"),
        locked_crops=crops,
        source_height=1080,
        subtitle_srt_path=srt,
        reference_mp4=ref,
    )
    assert audio_calls == 1
    assert report.passed is True
    assert report.lra_lu == pytest.approx(4.6)
    assert report.vmaf_score == pytest.approx(93.84)
    assert report.crop_jitter_px_rms == 0.0
    assert report.eye_line_y_ratio is not None and 0.30 <= report.eye_line_y_ratio <= 0.36
    assert report.subtitle_max_cps == pytest.approx(22.0)
    assert report.subtitle_p95_cps is not None and report.subtitle_p95_cps <= 22.0

    payload = report.to_dict()
    assert payload["lra_lu"] == pytest.approx(4.6)
    assert payload["vmaf_score"] == pytest.approx(93.84)
    assert payload["subtitle_p95_cps"] == report.subtitle_p95_cps
    assert payload["subtitle_max_cps"] == pytest.approx(22.0)
    assert payload["max_seam_click_db"] is None
    assert payload["seam_click_defects"] == []
    assert payload["crop_jitter_px_rms"] == 0.0

    # Backward-compatible construction without new optional fields still works cleanly.
    minimal = VideoGrillReport(
        mp4_path=mp4,
        duration_ms=2_000,
        fps=25.0,
        frame_count=50,
        cut_times_s=(),
        double_cuts=(),
        trailing_cuts=(),
        long_silences=(),
        audio_flat_factor=0.0,
        passed=True,
        defects=(),
    )
    assert minimal.lra_lu is None and minimal.seam_click_defects == ()


def test_v20_measure_clip_vmaf_delegates_to_probe_vmaf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """measure_clip_vmaf directly delegates to hawedit.measure.probe_vmaf without duplication."""
    rendered = tmp_path / "rendered.mp4"
    reference = tmp_path / "reference.mp4"
    ffmpeg_bin = tmp_path / "ffmpeg"
    seen: list[tuple[Path, Path, Path]] = []

    def _fake_probe_vmaf(v: Path, r: Path, b: Path) -> measure_mod.VmafMeasurement | None:
        seen.append((v, r, b))
        return measure_mod.VmafMeasurement(vmaf_score=95.436, psnr_db=None)

    monkeypatch.setattr(measure_mod, "probe_vmaf", _fake_probe_vmaf)
    score = measure_clip_vmaf(rendered, reference, ffmpeg_bin)
    assert score == pytest.approx(95.44)
    assert seen == [(rendered, reference, ffmpeg_bin)]

    monkeypatch.setattr(measure_mod, "probe_vmaf", lambda *_a, **_k: None)
    assert measure_clip_vmaf(rendered, reference, ffmpeg_bin) is None


def test_v20_client_review_html_renders_research_signal_badges(tmp_path: Path) -> None:
    """write_client_review_html renders research badges when populated and omits when absent."""
    mp4 = tmp_path / "c01.v8.mp4"
    srt = tmp_path / "c01.v8.srt"
    edl = tmp_path / "c01.v8.edl"
    otio = tmp_path / "c01.v8.otio"
    cover = tmp_path / "c01.v8.cover.png"
    djson = tmp_path / "c01.director.json"
    for p in (mp4, srt, edl, otio, cover):
        p.write_bytes(b"ok")
    djson.write_text(json.dumps({"clip_id": "c01"}), encoding="utf-8")

    rich_pack = ClientDeliveryPack(
        clip_id="c01",
        mp4_path=mp4,
        srt_path=srt,
        edl_path=edl,
        otio_path=otio,
        cover_png_path=cover,
        director_json_path=djson,
        grill_json_path=None,
        duration_ms=34_000,
        grill_passed=True,
        grill_summary="PASSED",
        vmaf_score=94.2,
        lra_lu=4.8,
        max_seam_click_db=2.4,
        crop_jitter_px_rms=0.0,
        subtitle_p95_cps=15.6,
    )
    html_rich = write_client_review_html([rich_pack], tmp_path / "rich.html").read_text(
        encoding="utf-8"
    )
    assert "research-pills" in html_rich
    assert "VMAF <strong>94.2</strong>" in html_rich
    assert "LRA <strong>4.8 LU</strong>" in html_rich
    assert "Seam Click <strong>2.4 dB</strong>" in html_rich
    assert "Jitter <strong>0.00 px</strong>" in html_rich
    assert "Sub P95 <strong>15.6 CPS</strong>" in html_rich
    assert rich_pack.to_dict()["vmaf_score"] == pytest.approx(94.2)

    plain_pack = ClientDeliveryPack(
        clip_id="c02",
        mp4_path=mp4,
        srt_path=srt,
        edl_path=edl,
        otio_path=otio,
        cover_png_path=cover,
        director_json_path=djson,
        grill_json_path=None,
        duration_ms=34_000,
        grill_passed=True,
        grill_summary="PASSED",
    )
    html_plain = write_client_review_html([plain_pack], tmp_path / "plain.html").read_text(
        encoding="utf-8"
    )
    assert '<div class="research-pills"' not in html_plain


def test_v20_seam_click_detector_ignores_smooth_loud_speech_burst() -> None:
    """D-399 Pass 2: Dirac impulse isolation prevents false positives on 4 kHz speech oscillations."""
    sr = 48_000
    n = sr  # 1.0 s
    t = np.arange(n, dtype=np.float64) / sr
    # Quiet background with a smooth 3.5 kHz speech burst right near cut_ms=500ms.
    pcm = 150.0 * np.sin(2.0 * math.pi * 220.0 * t)
    burst_start = int(0.495 * sr)
    burst_end = int(0.510 * sr)
    bt = np.arange(burst_end - burst_start, dtype=np.float64) / sr
    env = np.hanning(burst_end - burst_start)
    pcm[burst_start:burst_end] += 15_000.0 * env * np.sin(2.0 * math.pi * 3500.0 * bt)
    max_db, defects = measure_audio_seam_clicks_db(pcm, sr, (500,))
    assert max_db is not None
    assert defects == ()
