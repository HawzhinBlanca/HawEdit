"""Track C (Wave 1) tests: Micro-Edit Tier 4, Zero-Jitter & Saliency, Reinhard LAB LUT,
Direct 48k WAV & Adaptive Speech Rescue, B-Roll Vault/Dedup, and NLE/Telemetry Parity."""

from __future__ import annotations

import json
import math
import subprocess
import time
import wave
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import cv2
import numpy as np
import pytest

from hawedit.audio_craft import (
    AudioCraftError,
    apply_adaptive_speech_rescue,
    assemble_seamless_dialogue_wav,
    blend_audio_splice,
    measure_true_peak_dbfs,
)
from hawedit.brand import BrandKit, BrandKitError
from hawedit.captions import find_ffmpeg
from hawedit.editorial_camera import EditorialCameraError, snap_cuts_to_perceptual_anchors
from hawedit.reframe import (
    clamp_locked_crops_hysteresis,
    extract_blink_and_saccade_anchors,
    track_salient_non_face_roi,
)
from hawedit.v8.asd import FaceDetectionFrame, LockedShotCrop, measure_crop_stability
from hawedit.v8.broll import (
    broll_asset_id,
    resolve_visual_cues_to_broll,
    scan_local_broll_vault,
)
from hawedit.v8.color_harmony import (
    ColorHarmonyError,
    build_ffmpeg_lut3d_filter,
    ensure_rounded_rect_alpha_mask_png,
    generate_reinhard_match_cube_lut,
    sample_video_rgb_keyframes,
)
from hawedit.v8.compiler import measure_audio_seam_clicks_db
from hawedit.v8.delivery_pack import (
    ClientDeliveryPack,
    _format_grill_summary,
    write_client_review_html,
)
from hawedit.v8.nle_export import (
    NLECameraPunch,
    NLEJLCutOffset,
    export_all_nle_projects,
)
from hawedit.v8.story_editor import VisualCue
from hawedit.v8.styles import CLIENT_STYLE_PRESETS, ClientStylePreset


def _pb_varint(value: int) -> bytes:
    out = bytearray()
    v = int(value)
    while v >= 0x80:
        out.append((v & 0x7F) | 0x80)
        v >>= 7
    out.append(v)
    return bytes(out)


def _pb_len(field_num: int, payload: bytes) -> bytes:
    return _pb_varint((field_num << 3) | 2) + _pb_varint(len(payload)) + payload


def _pb_int(field_num: int, value: int) -> bytes:
    return _pb_varint((field_num << 3) | 0) + _pb_varint(value)


def _write_minimal_gtcrn_identity_onnx(dest: Path) -> Path:
    """Write a valid zero-dep ONNX Identity model accepting dynamic float32 (1, 257, T, 2)."""

    def _tensor_type(dims: tuple[int | str, ...]) -> bytes:
        dim_bytes = b""
        for d in dims:
            if isinstance(d, int):
                dim_bytes += _pb_len(1, _pb_int(1, d))
            else:
                dim_bytes += _pb_len(1, _pb_len(2, d.encode("utf-8")))
        shape = _pb_len(2, dim_bytes)
        # TensorProto.FLOAT = 1
        return _pb_len(1, _pb_int(1, 1) + shape)

    def _value_info(name: str, dims: tuple[int | str, ...]) -> bytes:
        return _pb_len(1, name.encode("utf-8")) + _pb_len(2, _tensor_type(dims))

    node = (
        _pb_len(1, b"mix") + _pb_len(2, b"enh") + _pb_len(3, b"id_node") + _pb_len(4, b"Identity")
    )
    graph = (
        _pb_len(1, node)
        + _pb_len(2, b"gtcrn_test_graph")
        + _pb_len(11, _value_info("mix", (1, 257, "T", 2)))
        + _pb_len(12, _value_info("enh", (1, 257, "T", 2)))
    )
    opset = _pb_len(1, b"") + _pb_int(2, 13)
    model = _pb_int(1, 7) + _pb_len(8, opset) + _pb_len(7, graph)
    dest.write_bytes(model)
    return dest


# ---------------------------------------------------------------------------
# 1. Color Harmony: Reinhard LAB LUT, Keyframe Sampler, FFmpeg Filter & SDF Mask
# ---------------------------------------------------------------------------


class TestColorHarmony:
    def test_reinhard_match_cube_lut_identity_transfer_and_validation(self, tmp_path: Path) -> None:
        rng = np.random.default_rng(7)
        # Cool/dark B-roll vs warm/bright studio.
        broll = [
            np.stack(
                (
                    rng.integers(25, 65, size=(120, 160), dtype=np.uint8),
                    rng.integers(45, 95, size=(120, 160), dtype=np.uint8),
                    rng.integers(90, 150, size=(120, 160), dtype=np.uint8),
                ),
                axis=-1,
            )
            for _ in range(3)
        ]
        studio = [
            np.stack(
                (
                    rng.integers(155, 225, size=(120, 160), dtype=np.uint8),
                    rng.integers(125, 185, size=(120, 160), dtype=np.uint8),
                    rng.integers(80, 130, size=(120, 160), dtype=np.uint8),
                ),
                axis=-1,
            )
            for _ in range(3)
        ]

        # alpha=0.0 produces exact identity lattice in R-fastest Adobe .cube ordering.
        id_cube = generate_reinhard_match_cube_lut(
            broll, studio, tmp_path / "identity.cube", lut_size=17, alpha=0.0
        )
        lines = id_cube.read_text(encoding="utf-8").splitlines()
        assert lines[0].startswith("TITLE ")
        assert "LUT_3D_SIZE 17" in lines
        data_lines = [ln for ln in lines if ln and ln[0].isdigit()]
        assert len(data_lines) == 17**3
        # R varies fastest: index 0 is (0,0,0), index 1 is (1/16, 0, 0), index 16 is (1, 0, 0).
        r0, g0, b0 = (float(x) for x in data_lines[0].split())
        r1, g1, b1 = (float(x) for x in data_lines[1].split())
        r16, g16, b16 = (float(x) for x in data_lines[16].split())
        r17, g17, b17 = (float(x) for x in data_lines[17].split())
        assert (r0, g0, b0) == pytest.approx((0.0, 0.0, 0.0), abs=1e-5)
        assert (r1, g1, b1) == pytest.approx((1.0 / 16.0, 0.0, 0.0), abs=1e-5)
        assert (r16, g16, b16) == pytest.approx((1.0, 0.0, 0.0), abs=1e-5)
        assert (r17, g17, b17) == pytest.approx((0.0, 1.0 / 16.0, 0.0), abs=1e-5)

        # Conservative Reinhard LAB transfer warms & brightens mid-gray (index 8 + 8*17 + 8*289).
        t0 = time.perf_counter()
        match_cube = generate_reinhard_match_cube_lut(
            broll, studio, tmp_path / "match.cube", lut_size=17, alpha=0.45
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert match_cube.is_file()
        assert elapsed_ms < 200.0  # generous CI headroom; compute itself is ~3-5 ms

        m_data = [
            tuple(float(v) for v in ln.split())
            for ln in match_cube.read_text(encoding="utf-8").splitlines()
            if ln and ln[0].isdigit()
        ]
        assert len(m_data) == 17**3
        mid_idx = 8 + 8 * 17 + 8 * 289
        mr, mg, mb = m_data[mid_idx]
        # Warm bright studio target lifts mid-gray red above blue and luma above 0.5.
        assert mr > mb + 0.04
        assert (mr + mg + mb) / 3.0 > 0.52

        # Strict fail-stop on invalid inputs.
        with pytest.raises(ColorHarmonyError):
            generate_reinhard_match_cube_lut([], studio, tmp_path / "bad.cube")
        with pytest.raises(ValueError, match="lut_size"):
            generate_reinhard_match_cube_lut(broll, studio, tmp_path / "bad.cube", lut_size=1)
        with pytest.raises(ValueError, match="alpha"):
            generate_reinhard_match_cube_lut(broll, studio, tmp_path / "bad.cube", alpha=1.5)
        with pytest.raises(ValueError, match="std_ratio_clamp"):
            generate_reinhard_match_cube_lut(
                broll, studio, tmp_path / "bad.cube", std_ratio_clamp=(1.5, 0.5)
            )

    def test_sample_keyframes_windows_lut3d_and_sdf_alpha_mask_with_ffmpeg(
        self, tmp_path: Path
    ) -> None:
        # 1. Keyframe sampling on both image and video + fail-stop on unreadable media.
        img_path = tmp_path / "studio.png"
        bgr = np.zeros((64, 96, 3), dtype=np.uint8)
        bgr[:, :] = (40, 120, 210)  # BGR -> RGB (210, 120, 40)
        assert cv2.imwrite(str(img_path), bgr)
        img_frames = sample_video_rgb_keyframes(img_path, count=3)
        assert len(img_frames) == 1
        assert tuple(int(v) for v in img_frames[0][10, 10]) == (210, 120, 40)

        bad_file = tmp_path / "corrupt.mp4"
        bad_file.write_bytes(b"not-a-valid-video")
        with pytest.raises(ColorHarmonyError):
            sample_video_rgb_keyframes(bad_file, count=3)
        with pytest.raises(ColorHarmonyError):
            sample_video_rgb_keyframes(tmp_path / "missing.mp4", count=3)

        # 2. Windows drive-letter colon & backslash escaping.
        win_path = Path(r"C:\Studio Work\luts\warm_match.cube")
        flt = build_ffmpeg_lut3d_filter(win_path, interp="tetrahedral")
        assert flt == "lut3d=file='C\\:/Studio Work/luts/warm_match.cube':interp=tetrahedral"
        with pytest.raises(ValueError, match="lut interp"):
            build_ffmpeg_lut3d_filter(win_path, interp="bogus")

        # 3. SDF rounded-rect alpha mask PNG: AA corners + caching + FFmpeg alphamerge.
        mask_path = tmp_path / "pip_mask.png"
        ensure_rounded_rect_alpha_mask_png(160, 90, 20, mask_path)
        assert mask_path.is_file()
        mask = cv2.imread(str(mask_path), cv2.IMREAD_UNCHANGED)
        assert mask is not None and mask.shape == (90, 160)
        assert int(mask[45, 80]) == 255  # interior fully opaque
        assert int(mask[0, 0]) == 0  # corner fully transparent
        # Antialiased edge pixels strictly between 0 and 255 exist near rounded corner.
        corner = mask[:24, :24]
        assert bool(np.any((corner > 0) & (corner < 255)))

        mtime_before = mask_path.stat().st_mtime_ns
        ensure_rounded_rect_alpha_mask_png(160, 90, 20, mask_path)
        assert mask_path.stat().st_mtime_ns == mtime_before  # cache hit, no rewrite

        # Regenerates cleanly when dimensions change on the same path.
        ensure_rounded_rect_alpha_mask_png(120, 80, 16, mask_path)
        mask2 = cv2.imread(str(mask_path), cv2.IMREAD_UNCHANGED)
        assert mask2 is not None and mask2.shape == (80, 120)

        ff = find_ffmpeg()
        if ff is not None:
            cube_p = generate_reinhard_match_cube_lut(
                img_frames, img_frames, tmp_path / "id with space.cube", alpha=0.45
            )
            r_lut = subprocess.run(
                [
                    str(ff),
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=0x336699:s=64x64:d=0.1",
                    "-vf",
                    build_ffmpeg_lut3d_filter(cube_p),
                    "-f",
                    "null",
                    "-",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            assert r_lut.returncode == 0, r_lut.stderr

            r_mask = subprocess.run(
                [
                    str(ff),
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=red:s=120x80:d=0.1",
                    "-loop",
                    "1",
                    "-i",
                    str(mask_path),
                    "-filter_complex",
                    "[0:v]format=rgba[v];[1:v]format=gray[m];[v][m]alphamerge",
                    "-t",
                    "0.1",
                    "-f",
                    "null",
                    "-",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            assert r_mask.returncode == 0, r_mask.stderr


# ---------------------------------------------------------------------------
# 2. Micro-Edit Tier 4 + Zero-Jitter Deadband + General-Subject Saliency
# ---------------------------------------------------------------------------


class TestMicroEditJitterAndSaliency:
    def test_extract_blink_and_saccade_anchors_zero_extra_models(self) -> None:
        fps = 25.0
        n_frames = 50  # 2.0 s
        frames: list[np.ndarray[Any, Any]] = []
        dets: list[FaceDetectionFrame] = []

        for i in range(n_frames):
            img = np.full((180, 320), 120, dtype=np.uint8)
            re_x, re_y = 135.0, 80.0
            le_x, le_y = 185.0, 80.0
            # Blink closure during frames 15..17 (600..720 ms): uniform skin-tone eyelids.
            is_blink = 15 <= i <= 17
            if not is_blink:
                # High vertical contrast open eyes (dark lid / bright sclera / dark pupil).
                for ex in (135, 185):
                    img[74:78, ex - 8 : ex + 9] = 20
                    img[78:83, ex - 8 : ex + 9] = 235
                    img[83:87, ex - 8 : ex + 9] = 25
            # Head-turn saccade centered at frame 35 (1400 ms): rapid horizontal nose shift.
            if i < 34:
                nose_x = 160.0
            elif i == 34:
                nose_x = 164.0
            elif i == 35:
                nose_x = 178.0
            else:
                nose_x = 180.0

            frames.append(img)
            dets.append(
                FaceDetectionFrame(
                    at_ms=int(round(i * 1000.0 / fps)),
                    track_id=1,
                    cx=160.0,
                    cy=95.0,
                    w=90.0,
                    h=110.0,
                    landmarks=(re_x, re_y, le_x, le_y, nose_x, 102.0, 145.0, 125.0, 175.0, 125.0),
                )
            )

        metrics = extract_blink_and_saccade_anchors(frames, dets, fps=fps)
        assert metrics.frames_analyzed == n_frames
        assert len(metrics.blink_windows_ms) == 1
        b_start, b_end = metrics.blink_windows_ms[0]
        assert 560 <= b_start <= 640
        assert 680 <= b_end <= 760
        assert any(1320 <= pk <= 1480 for pk in metrics.saccade_peaks_ms)

    def test_snap_cuts_to_perceptual_anchors_blinks_saccades_and_min_shot(self) -> None:
        # Cut 1 (2040 ms) lands mid-blink [2000, 2100] -> shifts to blink completion 2100 (+60ms).
        # Cut 2 (4500 ms) is within +-120 ms of saccade peak 4430 ms -> snaps to 4430 ms.
        # Cut 3 (5250 ms) has a saccade at 5200 ms, which would leave 5200 - 4430 = 770 < 800 ms ->
        # min_shot_ms guard refuses the snap and keeps 5250 ms (820 >= 800 ms).
        snapped = snap_cuts_to_perceptual_anchors(
            [2_040, 4_500, 5_250],
            blink_windows_ms=[(2_000, 2_100)],
            saccade_peaks_ms=[4_430, 5_200],
            max_shift_ms=120,
            min_shot_ms=800,
        )
        assert snapped == (2_100, 4_430, 5_250)
        assert snapped[1] - snapped[0] >= 800
        assert snapped[2] - snapped[1] >= 800

        # Saccade inside a blink window is never chosen.
        snapped2 = snap_cuts_to_perceptual_anchors(
            [3_000],
            blink_windows_ms=[(3_030, 3_120)],
            saccade_peaks_ms=[3_050],
            max_shift_ms=120,
            min_shot_ms=800,
        )
        assert snapped2 == (3_000,)

        with pytest.raises(EditorialCameraError):
            snap_cuts_to_perceptual_anchors([2_000, 1_500])

    def test_clamp_locked_crops_hysteresis_fixes_r08_jitter_below_4px(self) -> None:
        # Reproduce r08's 19.1 px RMS intra-shot single-face drift (< 4% of 1920px = 76.8 px).
        drifting_crops = (
            LockedShotCrop(
                0,
                1_000,
                focus_x_px=960,
                face_center_y_px=420,
                face_height_px=220,
                active_track_id=1,
            ),
            LockedShotCrop(
                1_000,
                2_000,
                focus_x_px=979,
                face_center_y_px=422,
                face_height_px=222,
                active_track_id=1,
            ),
            LockedShotCrop(
                2_000,
                3_000,
                focus_x_px=960,
                face_center_y_px=419,
                face_height_px=219,
                active_track_id=1,
            ),
            LockedShotCrop(
                3_000,
                4_000,
                focus_x_px=979,
                face_center_y_px=421,
                face_height_px=221,
                active_track_id=1,
            ),
            # Real shot cut at 4000 ms to speaker 2 at x=1450.
            LockedShotCrop(
                4_000,
                6_000,
                focus_x_px=1450,
                face_center_y_px=430,
                face_height_px=210,
                active_track_id=2,
            ),
        )
        before_rms, _ = measure_crop_stability(
            drifting_crops, source_height=1080, shot_cuts_ms=(4_000,)
        )
        assert before_rms >= 18.0  # matches r08's ~19.1 px jitter

        clamped = clamp_locked_crops_hysteresis(
            drifting_crops, frame_width=1920, frame_height=1080, shot_cuts_ms=(4_000,)
        )
        after_rms, _ = measure_crop_stability(clamped, source_height=1080, shot_cuts_ms=(4_000,))
        assert after_rms <= 4.0
        assert after_rms == 0.0
        # Speaker 2 after shot cut is untouched.
        assert clamped[-1].focus_x_px == 1450

    def test_track_salient_non_face_roi_tracks_object_and_refuses_face_fallback(self) -> None:
        frames: list[np.ndarray[Any, Any]] = []
        for i in range(16):
            img = np.full((180, 320), 25, dtype=np.uint8)
            # High-contrast textured demo box starting at right side (x ~ 250).
            cx = 240 + (i // 4) * 4
            img[65:115, cx - 18 : cx + 18] = 230
            img[75:105, cx - 10 : cx + 10] = 40
            img[82:98, cx - 5 : cx + 5] = 245
            frames.append(img)

        pts = track_salient_non_face_roi(frames, target_aspect=9.0 / 16.0, fps=25.0, face_count=0)
        assert len(pts) == 16
        # Tracks into the right side of the 320px frame (clamped inside 9:16 crop center bounds).
        assert pts[-1].center_x > 200

        # Strictly refuses to run as a silent fallback when faces exist.
        with pytest.raises(ValueError, match="face_count == 0"):
            track_salient_non_face_roi(frames, face_count=1)


# ---------------------------------------------------------------------------
# 3. Audio Precision: Direct 48k WAV, Zero-Cross/HF Splice, Adaptive Rescue
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Span:
    source_in_ms: int
    source_out_ms: int


def _write_stereo_48k_wav(path: Path, pcm_2d: np.ndarray[Any, Any], sr: int = 48_000) -> Path:
    pcm_i16 = np.clip(np.rint(pcm_2d * 32767.0), -32768.0, 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(int(pcm_2d.shape[1]))
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm_i16.tobytes())
    return path


class TestAudioPrecisionAndSpeechRescue:
    def test_assemble_seamless_dialogue_wav_48k_zero_ffmpeg_and_fail_stop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sr = 48_000
        dur_s = 3.0
        n = int(sr * dur_s)
        t = np.arange(n, dtype=np.float64) / float(sr)
        # Speech + quiet room floor so room-tone extraction succeeds.
        rng = np.random.default_rng(11)
        sig = rng.normal(0.0, 0.004, size=(n, 2))
        for s0, s1, freq in ((0.2, 1.0, 260.0), (1.6, 2.5, 310.0)):
            i0, i1 = int(s0 * sr), int(s1 * sr)
            tone = 0.25 * np.sin(2.0 * math.pi * freq * t[i0:i1])
            sig[i0:i1, 0] += tone
            sig[i0:i1, 1] += tone * 0.95

        src_wav = _write_stereo_48k_wav(tmp_path / "source_48k.wav", sig, sr=sr)
        spans = (_Span(200, 1_100), _Span(1_550, 2_550))  # 900 ms + 1000 ms = 1900 ms exact

        def _forbid_subprocess(*_a: Any, **_kw: Any) -> Any:
            raise AssertionError("FFmpeg subprocess must NOT run when source_wav_48k is provided")

        monkeypatch.setattr(subprocess, "run", _forbid_subprocess)

        dest = tmp_path / "assembled.wav"
        out_path = assemble_seamless_dialogue_wav(
            tmp_path / "unused_media.mp4",
            spans,
            dest,
            sample_rate=sr,
            channels=2,
            source_wav_48k=src_wav,
        )
        assert out_path == dest and dest.is_file()
        with wave.open(str(dest), "rb") as wf:
            assert wf.getframerate() == sr
            assert wf.getnchannels() == 2
            assert wf.getsampwidth() == 2
            expected_frames = int(round(1.900 * sr))
            assert wf.getnframes() == expected_frames  # 0.000 ms cumulative A/V drift
            raw = wf.readframes(expected_frames)
        out_pcm = np.frombuffer(raw, dtype="<i2").reshape(-1, 2).astype(np.float64) / 32768.0
        assert measure_true_peak_dbfs(out_pcm, sr) <= -1.0

        # Strict fail-stop on missing, corrupt, truncated, or wrong-rate WAV.
        with pytest.raises(AudioCraftError):
            assemble_seamless_dialogue_wav(
                tmp_path / "x.mp4", spans, dest, source_wav_48k=tmp_path / "missing.wav"
            )
        corrupt = tmp_path / "corrupt.wav"
        corrupt.write_bytes(b"RIFFbadheader")
        with pytest.raises(AudioCraftError):
            assemble_seamless_dialogue_wav(tmp_path / "x.mp4", spans, dest, source_wav_48k=corrupt)
        wrong_sr = _write_stereo_48k_wav(tmp_path / "wrong_16k.wav", sig[:16_000], sr=16_000)
        with pytest.raises(AudioCraftError, match="sample_rate mismatch"):
            assemble_seamless_dialogue_wav(
                tmp_path / "x.mp4", spans, dest, sample_rate=48_000, source_wav_48k=wrong_sr
            )

    def test_blend_audio_splice_zero_cross_snap_and_hf_smoothing_under_12db(self) -> None:
        sr = 48_000
        n = int(0.4 * sr)
        t = np.arange(n, dtype=np.float64) / float(sr)
        # Two opposite-phase harsh consonant bursts with high-frequency energy at 200 ms.
        left = 0.25 * np.sin(2.0 * math.pi * 420.0 * t) + 0.12 * np.sin(2.0 * math.pi * 4800.0 * t)
        right = -0.25 * np.sin(2.0 * math.pi * 420.0 * t) - 0.12 * np.sin(
            2.0 * math.pi * 4800.0 * t
        )
        # Inject a sharp 1-sample consonant transient spike right near the cut.
        cut_idx = int(0.2 * sr)
        left[cut_idx] = 0.55
        right[cut_idx] = -0.55

        res_no_snap = blend_audio_splice(
            left,
            right,
            sr,
            handle_ms=20.0,
            left_cut_ms=200.0,
            right_cut_ms=200.0,
            zero_cross_snap_ms=0.0,
        )
        res_snap = blend_audio_splice(
            left,
            right,
            sr,
            handle_ms=20.0,
            left_cut_ms=200.0,
            right_cut_ms=200.0,
            zero_cross_snap_ms=3.0,
        )
        # Exact sample count preservation (0.000 ms cumulative drift).
        assert res_snap.pcm.shape == res_no_snap.pcm.shape == (n,)
        pcm_i16 = np.clip(np.rint(res_snap.pcm * 32767.0), -32768.0, 32767.0)
        max_click_db, defects = measure_audio_seam_clicks_db(pcm_i16, sr, [200])
        assert not defects
        assert max_click_db is not None and max_click_db < 12.0

    def test_adaptive_speech_rescue_auto_bypass_wpe_and_gtcrn_onnx(self, tmp_path: Path) -> None:
        sr = 16_000
        dur_s = 2.0
        n = int(sr * dur_s)
        t = np.arange(n, dtype=np.float64) / float(sr)
        rng = np.random.default_rng(19)

        # Build clean dry speech bursts + tiny studio floor (-50 dB -> SNR > 35 dB).
        clean = np.zeros(n, dtype=np.float64)
        for idx, bs in enumerate((0.10, 0.55, 1.00, 1.45)):
            i0, i1 = int(bs * sr), int((bs + 0.14) * sr)
            tb = t[i0:i1] - bs
            env = np.sin(math.pi * tb / 0.14)
            f0 = 160.0 + 20.0 * idx
            clean[i0:i1] = 0.35 * env * np.sin(2.0 * math.pi * f0 * tb)
        studio_mic = clean + rng.normal(0.0, 0.001, size=n)

        # 1. Clean studio mic -> transparent passthrough on mode="auto".
        out_clean, rep_clean = apply_adaptive_speech_rescue(studio_mic, sr, mode="auto")
        assert rep_clean.bypassed is True
        assert rep_clean.action_taken == "bypass_clean"
        assert rep_clean.estimated_snr_db >= 22.0
        assert rep_clean.wpe_applied is False
        assert rep_clean.gtcrn_applied is False
        assert np.array_equal(out_clean, studio_mic)

        # 2. Reverberant mic -> auto engages wpe_dereverb_numpy().
        rir = np.zeros(int(0.18 * sr), dtype=np.float64)
        rir[0] = 1.0
        for echo_ms, gain in ((45, 0.60), (75, -0.45), (110, 0.35), (145, -0.25)):
            rir[int(echo_ms * sr / 1000)] = gain
        reverb_sig = np.convolve(clean, rir, mode="full")[:n] + rng.normal(0.0, 0.002, size=n)
        out_rev, rep_rev = apply_adaptive_speech_rescue(reverb_sig, sr, mode="auto")
        assert rep_rev.bypassed is False
        assert rep_rev.wpe_applied is True
        assert rep_rev.action_taken == "wpe"
        assert out_rev.shape == reverb_sig.shape
        assert not np.array_equal(out_rev, reverb_sig)

        # 3. Noisy dry mic + real minimal GTCRN ONNX checkpoint via onnxruntime.
        noisy_sig = clean + rng.normal(0.0, 0.05, size=n)
        gtcrn_onnx = _write_minimal_gtcrn_identity_onnx(tmp_path / "gtcrn_min.onnx")
        out_noisy, rep_noisy = apply_adaptive_speech_rescue(
            noisy_sig, sr, mode="auto", gtcrn_onnx_path=gtcrn_onnx, snr_bypass_db=22.0
        )
        assert rep_noisy.estimated_snr_db < 22.0
        assert rep_noisy.gtcrn_applied is True
        assert rep_noisy.bypassed is False
        assert out_noisy.shape == noisy_sig.shape
        assert bool(np.all(np.isfinite(out_noisy)))

        # 4. Strict fail-stop when mode="gtcrn" without an existing model file.
        with pytest.raises(AudioCraftError, match="gtcrn_onnx_path"):
            apply_adaptive_speech_rescue(noisy_sig, sr, mode="gtcrn", gtcrn_onnx_path=None)
        with pytest.raises(AudioCraftError, match="gtcrn_onnx_path"):
            apply_adaptive_speech_rescue(
                noisy_sig, sr, mode="gtcrn", gtcrn_onnx_path=tmp_path / "does_not_exist.onnx"
            )


# ---------------------------------------------------------------------------
# 4. B-Roll Local Studio Vault & Episode Dedup + LUT Config Fields
# ---------------------------------------------------------------------------


class TestBRollVaultDedupAndLutConfig:
    def test_local_vault_ranks_mp4_ahead_of_stills_and_pexels(self, tmp_path: Path) -> None:
        vault = tmp_path / "studio_vault"
        vault.mkdir()
        (vault / "kurdish_economy_chart.jpg").write_bytes(b"\xff\xd8\xff" + b"0" * 1024)
        (vault / "kurdish_economy_studio.mp4").write_bytes(b"ftypmp42" + b"1" * 2048)

        ranked = scan_local_broll_vault(vault, "kurdish economy", cache_dir=tmp_path / "cache")
        assert len(ranked) == 2
        assert ranked[0].is_video is True
        assert ranked[0].path.suffix == ".mp4"
        assert ranked[1].is_video is False

        # In resolve_visual_cues_to_broll, local_broll_dir wins ahead of web stock (0 HTTP calls).
        def _forbid_http(*_a: Any, **_kw: Any) -> tuple[int, bytes]:
            raise AssertionError("Web stock transport should not be called when local vault hits")

        cues = (
            VisualCue(
                anchor_word_idx=1,
                duration_ms=2_500,
                layout="broll_fullscreen",
                query_en="kurdish economy",
            ),
        )
        items, _stats = resolve_visual_cues_to_broll(
            cues,
            {1: 5_000},
            duration_ms=20_000,
            cache_dir=tmp_path / "cache",
            local_broll_dir=vault,
            enable_web_stock=True,
            enable_ai_images=False,
            verify_with_gemini=False,
            transport=_forbid_http,
        )
        assert len(items) == 1
        assert items[0].path.suffix == ".mp4"
        assert items[0].ken_burns is False  # real studio MP4 video

    def test_episode_dedup_excludes_previously_used_stock_across_reels(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PEXELS_API_KEY", "test-pexels-key")
        vid_bytes_1 = b"\x00\x00\x00\x18ftypmp42" + b"A" * 20_000
        vid_bytes_2 = b"\x00\x00\x00\x18ftypmp42" + b"B" * 20_000

        def _fake_transport(url: str, _body: Any, _hdrs: Any) -> tuple[int, bytes]:
            if "api.pexels.com/videos/search" in url:
                payload = {
                    "videos": [
                        {
                            "id": 101,
                            "video_files": [
                                {
                                    "file_type": "video/mp4",
                                    "width": 1080,
                                    "size": 20_000,
                                    "link": "https://videos.pexels.com/video-files/101.mp4",
                                }
                            ],
                        },
                        {
                            "id": 202,
                            "video_files": [
                                {
                                    "file_type": "video/mp4",
                                    "width": 1080,
                                    "size": 20_000,
                                    "link": "https://videos.pexels.com/video-files/202.mp4",
                                }
                            ],
                        },
                    ]
                }
                return 200, json.dumps(payload).encode("utf-8")
            if url.endswith("/101.mp4"):
                return 200, vid_bytes_1
            if url.endswith("/202.mp4"):
                return 200, vid_bytes_2
            return 404, b""

        cue = VisualCue(
            anchor_word_idx=1,
            duration_ms=2_500,
            layout="broll_fullscreen",
            query_en="city traffic night",
        )
        cache_dir = tmp_path / "broll_cache"
        reel1_items, _ = resolve_visual_cues_to_broll(
            (cue,),
            {1: 5_000},
            duration_ms=20_000,
            cache_dir=cache_dir,
            enable_ai_images=False,
            verify_with_gemini=False,
            transport=_fake_transport,
        )
        assert len(reel1_items) == 1
        used_id = broll_asset_id(reel1_items[0].path)
        assert used_id == "pexels:101"

        # Reel 2 passes exclude_asset_ids from Reel 1 -> gets distinct stock clip 202!
        reel2_items, _ = resolve_visual_cues_to_broll(
            (cue,),
            {1: 5_000},
            duration_ms=20_000,
            cache_dir=cache_dir,
            exclude_asset_ids={used_id},
            enable_ai_images=False,
            verify_with_gemini=False,
            transport=_fake_transport,
        )
        assert len(reel2_items) == 1
        assert broll_asset_id(reel2_items[0].path) == "pexels:202"
        assert reel2_items[0].path != reel1_items[0].path

    def test_style_preset_and_brand_kit_lut_fields(self, tmp_path: Path) -> None:
        vg = CLIENT_STYLE_PRESETS["viral_gold"]
        assert vg.lut_path is None
        assert vg.lut_interp == "tetrahedral"

        cube = tmp_path / "brand_grade.cube"
        cube.write_text('TITLE "Brand"\nLUT_3D_SIZE 2\n', encoding="utf-8")

        d = vg.to_full_dict()
        d["lut_path"] = str(cube)
        d["lut_interp"] = "trilinear"
        restored = ClientStylePreset.from_dict(d)
        assert restored.lut_path == cube
        assert restored.lut_interp == "trilinear"
        assert restored.to_dict()["lut_path"] == str(cube)

        with pytest.raises(ValueError, match="lut_interp"):
            ClientStylePreset.from_dict({**d, "lut_interp": "cubic"})

        kit = BrandKit(lut_path=cube, lut_interp="tetrahedral")
        kit.assert_valid()
        kit_json = tmp_path / "kit.json"
        kit_json.write_text(json.dumps(kit.to_dict()), encoding="utf-8")
        loaded = BrandKit.from_json(kit_json)
        assert loaded.lut_path == cube
        assert loaded.lut_interp == "tetrahedral"

        with pytest.raises(BrandKitError, match="brand LUT file not found"):
            BrandKit(lut_path=tmp_path / "missing.cube").assert_valid()
        with pytest.raises(ValueError, match="lut_interp"):
            BrandKit(lut_interp="invalid")


# ---------------------------------------------------------------------------
# 5. NLE Keyframe, J/L-Cut & LUT Parity + Delivery Pack Telemetry
# ---------------------------------------------------------------------------


class TestNLEParityAndDeliveryTelemetry:
    def test_nle_export_emits_scale_keyframes_jl_cuts_and_lut_in_all_3_formats(
        self, tmp_path: Path
    ) -> None:
        clip_id = "zar-parity-01"
        mp4 = tmp_path / f"{clip_id}.v8.mp4"
        clean = tmp_path / f"{clip_id}.v8.clean.mp4"
        mp4.write_bytes(b"mp4")
        clean.write_bytes(b"clean")
        (tmp_path / f"{clip_id}.director.json").write_text(
            json.dumps({"clip_id": clip_id, "hook_title_ckb": "کلیپی تاقیکردنەوە"}),
            encoding="utf-8",
        )
        (tmp_path / f"{clip_id}.words.json").write_text(
            json.dumps(
                {
                    "clip_id": clip_id,
                    "duration_ms": 6_000,
                    "fps": 25.0,
                    "width": 1080,
                    "height": 1920,
                    "seam_cuts_ms": [2_400, 4_200],
                    "words": [
                        {"w": "سڵاو", "start_ms": 200, "end_ms": 700, "conf": 0.99},
                        {"w": "دونیا", "start_ms": 2_500, "end_ms": 3_100, "conf": 0.99},
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        lut = tmp_path / "studio_harmony.cube"
        lut.write_text('TITLE "Studio"\nLUT_3D_SIZE 2\n', encoding="utf-8")

        punches = (NLECameraPunch(start_ms=400, end_ms=1_600, scale_start=1.0, scale_end=1.15),)
        jl_cuts = (
            NLEJLCutOffset(cut_ms=2_400, offset_ms=-280),  # J-cut (-7 frames at 25fps)
            NLEJLCutOffset(cut_ms=4_200, offset_ms=320),  # L-cut (+8 frames at 25fps)
        )

        results = export_all_nle_projects(
            mp4,
            camera_punches=punches,
            jl_cut_offsets_ms=jl_cuts,
            lut_path=lut,
        )
        capcut_res, prem_res, fcp_res = results

        # CapCut checks: scale keyframes, audio split-edit track, LUT effect material.
        with zipfile.ZipFile(capcut_res.output_path, "r") as zf:
            cc = json.loads(zf.read("draft_content.json").decode("utf-8"))
        v_seg0 = cc["tracks"][0]["segments"][0]
        kf_types = [kf["property_type"] for kf in v_seg0["common_keyframes"]]
        assert kf_types == ["KFTypeScaleX", "KFTypeScaleY"]
        assert v_seg0["common_keyframes"][0]["keyframe_list"][1]["values"] == [1.15]
        assert cc["materials"]["effects"][0]["type"] == "lut"
        assert cc["materials"]["effects"][0]["name"] == "studio_harmony.cube"
        assert v_seg0["extra_material_refs"] == [cc["materials"]["effects"][0]["id"]]
        audio_tracks = [tr for tr in cc["tracks"] if tr["type"] == "audio"]
        assert len(audio_tracks) == 1
        assert audio_tracks[0]["segments"][1]["target_timerange"]["start"] == (2_400 - 280) * 1_000
        assert audio_tracks[0]["segments"][2]["target_timerange"]["start"] == (4_200 + 320) * 1_000

        # Premiere XMEML v5 checks: Basic Motion scale keyframes, J/L audio frames, Lumetri LUT.
        root_p = ET.fromstring(prem_res.output_path.read_text(encoding="utf-8"))
        v_clips = root_p.findall(".//video/track/clipitem")
        a_clips = root_p.findall(".//audio/track/clipitem")
        scale_kfs = v_clips[0].findall("filter/effect[effectid='basic']/parameter/keyframe")
        assert len(scale_kfs) == 2
        assert scale_kfs[1].findtext("value") == "115.00"
        assert v_clips[0].findtext(
            "filter/effect[effectid='AE.ADBE Lumetri']/parameter/value"
        ) == str(lut)
        # Video cut 1 is at 60f (2400ms), J-cut shifts audio cut 1 to 53f (-7f).
        assert int(v_clips[1].findtext("start") or "0") == 60
        assert int(a_clips[1].findtext("start") or "0") == 53
        # Video cut 2 is at 105f (4200ms), L-cut shifts audio cut 2 to 113f (+8f).
        assert int(v_clips[2].findtext("start") or "0") == 105
        assert int(a_clips[2].findtext("start") or "0") == 113
        lut_markers = [
            m
            for m in root_p.findall("sequence/marker")
            if "hawedit_lut" in (m.findtext("comment") or "")
        ]
        assert len(lut_markers) == 1

        # FCPXML 1.10: adjust-transform scale keyframes, audioStart/audioDuration, LUT filter.
        root_f = ET.fromstring(fcp_res.output_path.read_text(encoding="utf-8"))
        spine = root_f.findall(".//spine/asset-clip")
        fcp_kfs = spine[0].findall(
            "adjust-transform/param[@name='scale']/keyframeAnimation/keyframe"
        )
        assert len(fcp_kfs) == 2
        assert fcp_kfs[1].attrib["value"] == "1.1500 1.1500"
        assert spine[1].attrib["audioStart"] == "53/25s"
        assert spine[2].attrib["audioStart"] == "113/25s"
        assert root_f.find(".//resources/effect[@id='r3']") is not None
        assert spine[0].find("filter-video[@ref='r3']/param[@name='LUTPath']") is not None

    def test_delivery_pack_telemetry_duck_typed_in_summary_and_html(self, tmp_path: Path) -> None:
        # Legacy duck-typed report without new fields preserves exact legacy summary string.
        plain_rep = SimpleNamespace(
            passed=True,
            audio_flat_factor=0.0,
            duration_ms=30_000,
            defects=(),
        )
        assert _format_grill_summary(plain_rep) == (  # type: ignore[arg-type]
            "PASSED (0 double-cuts, 0 trailing, 0 silences, flat=0.000, 30.00s)"
        )

        # Report carrying overlay_face_overlap_defects, speech_rescue & lut_applied renders all 3.
        rich_rep = SimpleNamespace(
            passed=True,
            audio_flat_factor=0.0,
            duration_ms=32_500,
            defects=(),
            overlay_face_overlap_defects=("chunk#2 overlapped chin at 12.4s",),
            speech_rescue=SimpleNamespace(action_taken="wpe"),
            lut_applied=Path("studio_match.cube"),
        )
        summary = _format_grill_summary(rich_rep)  # type: ignore[arg-type]
        assert "overlay_face_overlaps=1" in summary
        assert "speech_rescue=wpe" in summary
        assert "lut=studio_match.cube" in summary

        # Review HTML includes metric pills for all three telemetry fields.
        mp4 = tmp_path / "r1.v8.mp4"
        srt = tmp_path / "r1.v8.srt"
        edl = tmp_path / "r1.v8.edl"
        otio = tmp_path / "r1.v8.otio"
        cov = tmp_path / "r1.v8.cover.png"
        dj = tmp_path / "r1.director.json"
        for p in (mp4, srt, edl, otio, cov):
            p.write_bytes(b"ok")
        dj.write_text(json.dumps({"clip_id": "r1"}), encoding="utf-8")

        pack = ClientDeliveryPack(
            clip_id="r1",
            mp4_path=mp4,
            srt_path=srt,
            edl_path=edl,
            otio_path=otio,
            cover_png_path=cov,
            director_json_path=dj,
            grill_json_path=None,
            duration_ms=32_500,
            grill_passed=True,
            grill_summary=summary,
            overlay_face_overlap_defects=("chunk#2 overlapped chin at 12.4s",),
            speech_rescue="wpe",
            lut_applied="studio_match.cube",
        )
        assert pack.to_dict()["speech_rescue"] == "wpe"
        assert pack.to_dict()["lut_applied"] == "studio_match.cube"
        assert pack.to_dict()["overlay_face_overlap_defects"] == [
            "chunk#2 overlapped chin at 12.4s"
        ]

        html_path = write_client_review_html([pack], tmp_path / "client-review.html")
        html_txt = html_path.read_text(encoding="utf-8")
        assert "Overlay-Face Overlaps <strong>1</strong>" in html_txt
        assert "Speech Rescue <strong>wpe</strong>" in html_txt
        assert "LUT <strong>studio_match.cube</strong>" in html_txt
