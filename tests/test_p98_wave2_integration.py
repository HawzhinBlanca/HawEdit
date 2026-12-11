"""Wave-2 end-to-end integration tests for HawEdit 9.8 craft tracks (Tracks A-D wired)."""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
import wave
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from hawedit.assembly import AssemblySpan
from hawedit.boundary import Boundary
from hawedit.captions import find_ffmpeg
from hawedit.clip import Clip, ClipTranscript, DiscoveryPath, Editorial, Output, Provenance, Qc
from hawedit.normalize import normalize_sorani
from hawedit.render import (
    BRollItem,
    Encoder,
    RenderError,
    build_broll_overlay_clause,
    render_clip,
)
from hawedit.sentences import Sentence
from hawedit.transcripts import AsrProvenance, Word
from hawedit.v8.__main__ import (
    _load_nle_metadata_from_words_json,
    build_compile_parser,
    build_episode_parser,
    main,
)
from hawedit.v8.cactus_mirage import MirageClipFrameCache
from hawedit.v8.color_harmony import generate_reinhard_match_cube_lut
from hawedit.v8.compiler import (
    DefaultV8SubtitleRenderer,
    LockedCropWindow,
    ReelQualityError,
    SubtitleArtifact,
    V8CompileConfig,
    V8CompileResult,
    VideoGrillReport,
    _extract_assembled_proxy_and_wav,
    _PreparedTimeline,
    compile_v8_clip,
    composite_subtitle_overlay_onto_clean_base,
    grill_rendered_v8_video,
)
from hawedit.v8.episode import V8EpisodeConfig, compile_v8_episode
from hawedit.v8.episode_proxy import EpisodeMediaProxy
from hawedit.v8.face_occlusion import SPLIT_SCREEN_SAFE_HOOK_Y_TOP_PX
from hawedit.v8.schema import CameraMove, CaptionBeat, DirectorScript
from hawedit.v8.story_editor import MultiCutStoryRecipe, WordSpan
from hawedit.v8.tiktok_subs import overlay_band_metadata_path
from hawedit.v8.visual_aware import ShotVisualProfile, run_local_video_awareness

ROOT = Path(__file__).resolve().parents[1]
FONTS_DIR = ROOT / "assets" / "fonts"


def _write_provenance(asset: Path) -> None:
    digest = hashlib.sha256(asset.read_bytes()).hexdigest()
    asset.with_name(f"{asset.name}.provenance.json").write_text(
        json.dumps(
            {
                "asset": asset.name,
                "sha256": digest,
                "license": "CC0-1.0",
                "source_url": "https://example.invalid/test",
            }
        ),
        encoding="utf-8",
    )


def _write_wav(path: Path, *, sr: int = 48_000, ch: int = 2, dur_s: float = 2.0) -> Path:
    n = int(sr * dur_s)
    t = np.linspace(0.0, dur_s, n, endpoint=False)
    sig = (np.sin(2.0 * np.pi * 440.0 * t) * 8000.0).astype("<i2")
    pcm = np.column_stack([sig, sig]) if ch == 2 else sig
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(ch)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return path


def _make_stub_clip(clip_id: str, media_sha: str, words: tuple[Word, ...]) -> Clip:
    raw = " ".join(w.w for w in words)
    return Clip(
        clip_id=clip_id,
        media_id="test_src",
        media_sha256=media_sha,
        in_ms=0,
        out_ms=max(1_000, words[-1].end_ms),
        discovery_path=DiscoveryPath.VERBAL,
        boundary=Boundary(
            anchor_in_ms=0,
            anchor_out_ms=max(1_000, words[-1].end_ms),
            final_in_ms=0,
            final_out_ms=max(1_000, words[-1].end_ms),
            in_extended_by=None,
            out_extended_by=None,
            sentence_complete=True,
            confidence=1.0,
        ),
        transcript=ClipTranscript(
            raw_ckb=raw,
            norm_ckb=normalize_sorani(raw),
            en_aux=None,
            words=words,
            asr=AsrProvenance(canonical="omniASR_LLM_7B_v2"),
        ),
        editorial=Editorial(
            hook_score=0.9,
            self_contained=True,
            meaning_fidelity=1.0,
            misleading_edit_risk=0.0,
            cultural_landing=0.9,
            narrative_role="test",
            judge="gemini-4-carbon",
        ),
        output=Output(
            title_ckb="تاقیکردنەوە",
            description_ckb="تاقیکردنەوە",
            crop_target="static_centre",
            caption_style="tiktok_skia",
            durations=(max(1_000, words[-1].end_ms),),
        ),
        qc=Qc(auto_pass=True),
        provenance=Provenance.current(),
    )


def _kurdish_words() -> tuple[Word, ...]:
    tokens = (
        "ئەمڕۆ",
        "باس",
        "لە",
        "داهاتووی",
        "زیرەکی",
        "دەستکرد",
        "دەکەین",
        "بە",
        "تەواوی",
        "لێرەدا",
    )
    return tuple(Word(tok, i * 500, i * 500 + 420, 0.98) for i, tok in enumerate(tokens))


def _fake_prepared(tmp_path: Path, words: tuple[Word, ...], dur_ms: int) -> _PreparedTimeline:
    proxy = tmp_path / "proxy.mp4"
    proxy.write_bytes(b"fake-proxy-video")
    wav_16k = _write_wav(tmp_path / "clip_16k.wav", sr=16_000, ch=1, dur_s=dur_ms / 1000.0)
    return _PreparedTimeline(
        source_width=1920,
        source_height=1080,
        source_fps=25.0,
        effective_duration_ms=dur_ms,
        effective_words=words,
        raw_shot_cuts_ms=(2_500,),
        effective_shot_cuts_ms=(2_500,),
        effective_jump_cuts_ms=(),
        silence_plan=None,
        assembly_spans=None,
        clip_wav_path=wav_16k,
        proxy_mp4_path=proxy,
        director_proxy_mp4=None,
        effective_reaction_spans=(),
    )


def test_split_screen_t0_deferral_forced_split_top_band_and_grill_occlusion_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Split-screen t=0 deferral, forced-split 110 px top band, dual-pane faces & Grill gate."""
    src_mp4 = tmp_path / "src.mp4"
    src_mp4.write_bytes(b"fake-mp4-bytes")
    words = _kurdish_words()
    dur_ms = 6_000

    # 1. DefaultV8SubtitleRenderer.set_face_boxes appends dual-pane faces regardless of call order.
    sub_rnd = DefaultV8SubtitleRenderer(width=1080, height=1920)
    sub_rnd.set_face_boxes(
        (LockedCropWindow(0, dur_ms, 960, 420, 260, active_track_id=1),),
        1920,
        1080,
    )
    solo_count = len(sub_rnd._face_boxes_ms)
    sub_rnd.set_split_screen_windows(((2_600, 6_000),))
    assert len(sub_rnd._face_boxes_ms) == solo_count + 2
    assert (2_600, 6_000, 200, 540) in sub_rnd._face_boxes_ms
    assert (2_600, 6_000, 1160, 1500) in sub_rnd._face_boxes_ms

    # 2. compile_v8_clip defers [0, 6000] split window past 2600 ms when defer_split_during_hook
    #    is True, and keeps safe top-band 110.0 px when defer_split_during_hook=False.
    prepared = _fake_prepared(tmp_path, words, dur_ms)
    banter_profile = ShotVisualProfile(
        start_ms=0,
        end_ms=dur_ms,
        shot_scale="wide_2shot",
        track_ids=(1, 2),
        dual_active_banter=True,
        hand_motion_energy=0.05,
        safe_overlay_zone="top",
        split_crops=((100, 100, 600, 534), (1100, 100, 600, 534)),
    )

    # Patch real-media helpers so compile_v8_clip exercises its full orchestration path cleanly.
    import hawedit.v8.compiler as comp_mod

    class _FakeTracker(comp_mod.DefaultV8ActiveSpeakerTracker):
        def __init__(self, **_kw: Any) -> None:
            super().__init__()
            self.last_detections = ()
            self.last_scores = ()
            self.last_proxy_dims = (640, 360)
            self.last_frames_gray = ()
            self.last_proxy_fps = 25.0

        def plan_locked_crops(self, **_kw: Any) -> tuple[LockedCropWindow, ...]:
            return (LockedCropWindow(0, dur_ms, 960, 420, 220, active_track_id=1),)

    monkeypatch.setattr(comp_mod, "_prepare_real_timeline", lambda **_kw: prepared)
    monkeypatch.setattr(
        comp_mod,
        "analyze_shot_visual_profiles",
        lambda *_a, **_kw: (banter_profile,),
    )
    monkeypatch.setattr(
        comp_mod,
        "DefaultV8ActiveSpeakerTracker",
        _FakeTracker,
    )
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_kw: type(
            "_Sal",
            (),
            {
                "protected_regions": (),
                "reaction_spans": (),
                "to_dict": lambda self: {
                    "backends_used": ["yunet"],
                    "protected_regions": [],
                    "reaction_spans": [],
                    "emphasis_peaks_ms": [],
                },
            },
        )(),
    )
    monkeypatch.setattr(
        comp_mod.DefaultV8ClipRenderer,
        "render_clip_media",
        lambda _self, **kw: (kw["output_mp4"].write_bytes(b"mp4"), kw["output_mp4"])[1],
    )
    monkeypatch.setattr(
        comp_mod.DefaultV8SubtitleRenderer,
        "render_subtitles",
        lambda _self, **kw: SubtitleArtifact(
            engine="libass",
            ass_path=kw["out_dir"] / "s.ass",
            overlay_path=None,
            chunk_count=1,
        ),
    )

    # 2a. Deferred split window (default defer_split_during_hook=True)
    out_defer = tmp_path / "out_defer"
    compile_v8_clip(
        source_mp4=src_mp4,
        clip_id="defer-test",
        clip_in_ms=0,
        clip_out_ms=dur_ms,
        words=words,
        out_dir=out_defer,
        semantic_hook_title_ckb="چیرۆکی زیرەکی دەستکرد",
        config=V8CompileConfig(
            director_backend="offline",
            sub_engine="libass",
            show_hook_banner=True,
            defer_split_during_hook=True,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
            enable_broll=False,
        ),
    )
    wdoc_defer = json.loads((out_defer / "defer-test.words.json").read_text(encoding="utf-8"))
    assert wdoc_defer["split_screen_windows_ms"] == [[2600, 6000]]

    # 2b. Forced split at t=0 (defer_split_during_hook=False) -> safe top-band 110.0 px (not 1310!)
    out_forced = tmp_path / "out_forced"
    compile_v8_clip(
        source_mp4=src_mp4,
        clip_id="forced-test",
        clip_in_ms=0,
        clip_out_ms=dur_ms,
        words=words,
        out_dir=out_forced,
        semantic_hook_title_ckb="چیرۆکی زیرەکی دەستکرد",
        config=V8CompileConfig(
            director_backend="offline",
            sub_engine="libass",
            show_hook_banner=True,
            defer_split_during_hook=False,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
            enable_broll=False,
        ),
    )
    wdoc_forced = json.loads((out_forced / "forced-test.words.json").read_text(encoding="utf-8"))
    assert wdoc_forced["split_screen_windows_ms"] == [[0, 6000]]
    assert wdoc_forced["hook_y_top_px"] == SPLIT_SCREEN_SAFE_HOOK_Y_TOP_PX

    # 3. Forensic Grill fails on overlapping hook (1310..1490 over bottom-pane face) & passes on 110
    fake_mp4 = tmp_path / "grill_target.mp4"
    fake_mp4.write_bytes(b"mp4")
    monkeypatch.setattr(comp_mod, "_resolve_ffmpeg", lambda _ff: Path("ffmpeg"))
    monkeypatch.setattr(comp_mod, "probe_duration_ms", lambda _p, _b: 3_000)
    monkeypatch.setattr(comp_mod, "frame_rate", lambda _p, _b: 25.0)
    gray_frames = np.full((10, 240, 135), 120, dtype=np.uint8).tobytes()
    pcm_clean = np.zeros(48_000, dtype="<i2").tobytes()

    def _fake_grill_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        if "rawvideo" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=gray_frames, stderr=b"")
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=pcm_clean,
            stderr=(
                b'Flat factor: 0.0\nPeak level dB: -3.0\n{"input_i": "-14.0", "input_lra": "5.0"}'
            ),
        )

    monkeypatch.setattr("hawedit.v8.compiler.subprocess.run", _fake_grill_run)

    bad_rep = grill_rendered_v8_video(
        fake_mp4,
        hook_bbox_ms=(0, 2_400, 1310, 1490),
        split_screen_windows_ms=((0, 3_000),),
    )
    assert bad_rep.passed is False
    assert bad_rep.overlay_face_overlap_defects
    assert bad_rep.max_face_overlap_ratio > 0.15
    assert "overlay_face_overlap_defects" in bad_rep.to_dict()

    good_rep = grill_rendered_v8_video(
        fake_mp4,
        hook_bbox_ms=(0, 2_400, 110, 230),
        split_screen_windows_ms=((0, 3_000),),
    )
    assert good_rep.passed is True
    assert good_rep.overlay_face_overlap_defects == ()


def test_grill_root_cause_retry_router_skips_source_splice_and_strips_camera(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Source-splice double_cuts never burn cam_moves=[] retries; camera causes do strip."""
    src_mp4 = tmp_path / "src.mp4"
    src_mp4.write_bytes(b"fake-mp4")
    words = _kurdish_words()
    dur_ms = 10_000
    cam_move = CameraMove(
        start_ms=5_000,
        end_ms=7_500,
        kind="punch_cut",
        scale_start=1.14,
        scale_end=1.14,
        reason="emphasis",
    )
    base_script = DirectorScript(
        clip_id="router-clip",
        hook_title_ckb="داهاتووی زیرەکی دەستکرد",
        camera_moves=(cam_move,),
        caption_beats=(CaptionBeat(word_indices=(0, 1, 2), power_word_index=2),),
    )

    class _StubDir:
        def direct_clip(self, **_kw: Any) -> DirectorScript:
            return base_script

        def critique_clip(self, **_kw: Any) -> Any:
            raise AssertionError("critique disabled")

    class _StubSubs:
        def render_subtitles(self, **kw: Any) -> SubtitleArtifact:
            p = kw["out_dir"] / "s.ass"
            p.write_text("[Script Info]\n", encoding="utf-8")
            return SubtitleArtifact(engine="libass", ass_path=p, overlay_path=None, chunk_count=1)

    render_calls: list[tuple[CameraMove, ...]] = []

    class _SpyRnd:
        def render_clip_media(self, **kw: Any) -> Path:
            render_calls.append(tuple(kw["script"].camera_moves))
            out_p: Path = kw["output_mp4"]
            out_p.write_bytes(b"mp4")
            return out_p

    # Case 1: Pure source-splice double_cut at 2.00s->2.12s (far from camera_move at 5.0..7.5s).
    # Router MUST NOT burn useless cam_moves=[] retries!
    render_calls.clear()
    with pytest.raises(ReelQualityError, match="double_cuts"):
        compile_v8_clip(
            source_mp4=src_mp4,
            clip_id="router-clip",
            clip_in_ms=0,
            clip_out_ms=dur_ms,
            words=words,
            out_dir=tmp_path / "splice_case",
            config=V8CompileConfig(
                sub_engine="libass",
                enable_asd=False,
                enable_critique=False,
                enable_grill=True,
                enable_local_vlm=False,
            ),
            director=_StubDir(),
            subtitle_renderer=_StubSubs(),
            clip_renderer=_SpyRnd(),
            semantic_cut_times_ms=((2_000, 500),),
            video_griller=lambda p: VideoGrillReport(
                mp4_path=p,
                duration_ms=dur_ms,
                fps=25.0,
                frame_count=250,
                cut_times_s=(2.0, 2.12),
                double_cuts=((2.0, 2.12),),
                trailing_cuts=(),
                long_silences=(),
                audio_flat_factor=0.0,
                passed=False,
                defects=("double_cuts: 1 flash (2.00s->2.12s)",),
            ),
        )
    assert len(render_calls) == 1  # Zero wasted cam_moves=[] retries!

    # Case 2: Camera-caused double_cut at 5.00s->5.12s (matches cam_move start=5000 ms).
    # Router strips camera_moves and passes on retry!
    render_calls.clear()
    call_idx = [0]

    def _cam_griller(p: Path) -> VideoGrillReport:
        call_idx[0] += 1
        if call_idx[0] == 1:
            return VideoGrillReport(
                mp4_path=p,
                duration_ms=dur_ms,
                fps=25.0,
                frame_count=250,
                cut_times_s=(5.0, 5.12),
                double_cuts=((5.0, 5.12),),
                trailing_cuts=(),
                long_silences=(),
                audio_flat_factor=0.0,
                passed=False,
                defects=("double_cuts: 1 flash (5.00s->5.12s)",),
            )
        return VideoGrillReport(
            mp4_path=p,
            duration_ms=dur_ms,
            fps=25.0,
            frame_count=250,
            cut_times_s=(),
            double_cuts=(),
            trailing_cuts=(),
            long_silences=(),
            audio_flat_factor=0.0,
            passed=True,
            defects=(),
        )

    res_ok = compile_v8_clip(
        source_mp4=src_mp4,
        clip_id="router-clip",
        clip_in_ms=0,
        clip_out_ms=dur_ms,
        words=words,
        out_dir=tmp_path / "cam_case",
        config=V8CompileConfig(
            sub_engine="libass",
            enable_asd=False,
            enable_critique=False,
            enable_grill=True,
            enable_local_vlm=False,
        ),
        director=_StubDir(),
        subtitle_renderer=_StubSubs(),
        clip_renderer=_SpyRnd(),
        video_griller=_cam_griller,
    )
    assert len(render_calls) == 2
    assert len(render_calls[0]) == 1
    assert render_calls[1] == ()
    assert res_ok.grill_report is not None and res_ok.grill_report.passed is True


def test_skia_active_band_overlay_compositing_without_scale2ref_stretch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cropped Skia .band.json uses overlay=0:{offset} with ZERO scale2ref distortion."""
    import hawedit.v8.compiler as comp_mod

    clean_mp4 = tmp_path / "clean.mp4"
    clean_mp4.write_bytes(b"clean-mp4")
    overlay_mov = tmp_path / "clip.v8.overlay.mov"
    overlay_mov.write_bytes(b"overlay-mov")
    band_path = overlay_band_metadata_path(overlay_mov)
    band_path.write_text(
        json.dumps(
            {
                "canvas_width": 1080,
                "canvas_height": 1920,
                "overlay_y_offset_px": 1260,
                "band_height_px": 260,
                "cropped": True,
            }
        ),
        encoding="utf-8",
    )

    seen_cmds: list[list[str]] = []

    def _fake_subproc_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(list(cmd))
        out_p = Path(cmd[-1])
        out_p.write_bytes(b"composited-mp4")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(comp_mod, "_resolve_ffmpeg", lambda _ff: Path("ffmpeg"))
    monkeypatch.setattr(comp_mod, "resolve_encoder", lambda _e, _b: Encoder.X264)
    monkeypatch.setattr(comp_mod, "_probe_video_dims", lambda _p, ffmpeg=None: (1080, 1920))
    monkeypatch.setattr("hawedit.v8.compiler.subprocess.run", _fake_subproc_run)

    out_cropped = tmp_path / "out_cropped.mp4"
    composite_subtitle_overlay_onto_clean_base(
        clean_mp4, overlay_mov, out_cropped, encoder="libx264"
    )
    fc_cropped = seen_cmds[-1][seen_cmds[-1].index("-filter_complex") + 1]
    assert "scale2ref" not in fc_cropped
    assert "overlay=0:1260:" in fc_cropped

    # Full-canvas overlay (no .band.json) preserves legacy scale2ref + overlay=0:0 identically.
    band_path.unlink()
    out_full = tmp_path / "out_full.mp4"
    composite_subtitle_overlay_onto_clean_base(clean_mp4, overlay_mov, out_full, encoder="libx264")
    fc_full = seen_cmds[-1][seen_cmds[-1].index("-filter_complex") + 1]
    assert "scale2ref" in fc_full
    assert "overlay=0:0:" in fc_full


def test_render_py_limiter_alphamerge_lut3d_and_hwdecode_strict_fail_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """render.py emits -1.50 dB limiter, alphamerge (no geq), lut3d, and fail-stop hwdecode."""
    import hawedit.render as rnd_mod

    img = tmp_path / "broll.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    _write_provenance(img)

    rgb = np.full((16, 16, 3), 120, dtype=np.uint8)
    broll_cube = generate_reinhard_match_cube_lut([rgb], [rgb], tmp_path / "broll_match.cube")
    brand_cube = generate_reinhard_match_cube_lut([rgb], [rgb], tmp_path / "brand_look.cube")
    _write_provenance(brand_cube)

    # 1. Standalone build_broll_overlay_clause with alpha_mask_input_idx + per-B-roll LUT
    pip_item = BRollItem(
        path=img,
        start_ms=1_000,
        duration_ms=2_000,
        position="top_pip",
        width=840,
        lut_path=broll_cube,
    )
    clause, _ = build_broll_overlay_clause(
        1, pip_item, 0, "[v_cut]", fps=25.0, alpha_mask_input_idx=2
    )
    assert "alphamerge" in clause
    assert "geq=" not in clause
    assert "lut3d=" in clause

    # 2. Full render_clip filtergraph verification (captured command): -1.50dB, alphamerge, lut3d,
    #    cropped .band.json overlay=0:1240, and strict fail-stop hwdecode='cuda'.
    src_mp4 = tmp_path / "source.mp4"
    src_mp4.write_bytes(b"fake-source")
    ass_path = tmp_path / "sub.ass"
    ass_path.write_text(
        "[Script Info]\nScriptType: v4.00+\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:00.00,0:00:02.00,Default,,0,0,0,,سڵاو\n",
        encoding="utf-8",
    )
    ov_mov = tmp_path / "ov.mov"
    ov_mov.write_bytes(b"fake-overlay")
    overlay_band_metadata_path(ov_mov).write_text(
        json.dumps(
            {
                "canvas_width": 1080,
                "canvas_height": 1920,
                "overlay_y_offset_px": 1240,
                "band_height_px": 240,
                "cropped": True,
            }
        ),
        encoding="utf-8",
    )
    words = _kurdish_words()
    clip = _make_stub_clip("rnd-check", hashlib.sha256(src_mp4.read_bytes()).hexdigest(), words)

    captured_cmds: list[list[str]] = []

    def _fake_rnd_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[Any]:
        if "-version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="ffmpeg version 8.1.1\n", stderr="")
        if "-buildconf" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="--enable-libass --enable-libharfbuzz\n", stderr=""
            )
        captured_cmds.append(list(cmd))
        out_target = Path(cmd[-1])
        out_target.write_bytes(b"encoded-mp4")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(rnd_mod, "assert_rtl_stack", lambda *_a, **_kw: None)
    monkeypatch.setattr(rnd_mod, "linked_libraries", lambda *_a, **_kw: frozenset())
    monkeypatch.setattr(rnd_mod, "encoder_available", lambda *_a, **_kw: True)
    monkeypatch.setattr(rnd_mod, "probe_duration_ms", lambda *_a, **_kw: clip.out_ms)
    monkeypatch.setattr(rnd_mod, "frame_duration_ms", lambda *_a, **_kw: 40.0)
    monkeypatch.setattr(rnd_mod, "probe_stream", lambda *_a, **_kw: "vp9")
    monkeypatch.setattr(
        "hawedit.v8.episode_proxy.probe_cuda_hwdecode_supported",
        lambda _ff, codec: codec == "vp9",
    )
    monkeypatch.setattr("hawedit.render.subprocess.run", _fake_rnd_run)

    render_clip(
        clip,
        src_mp4,
        ass_path,
        FONTS_DIR,
        tmp_path / "out_ok.mp4",
        1920,
        1080,
        encoder=Encoder.X264,
        ffmpeg=Path("ffmpeg"),
        fps=25.0,
        deliverable=False,
        for_review=True,
        b_roll=(pip_item,),
        cinema_sfx_events_ms=(1_500,),
        subtitle_overlay_path=ov_mov,
        lut_path=brand_cube,
        hwdecode="auto",
    )
    encode_cmd = captured_cmds[-1]
    assert "-hwaccel" in encode_cmd and "cuda" in encode_cmd
    fc_idx = encode_cmd.index("-filter_complex")
    fc_str = encode_cmd[fc_idx + 1]
    assert "alimiter=limit=-2.10dB" in fc_str
    assert "alimiter=limit=-1.0dB" not in fc_str
    assert "alphamerge" in fc_str
    assert "geq=" not in fc_str
    assert "brand_look.cube" in fc_str
    assert "broll_match.cube" in fc_str
    assert "overlay=0:1240:" in fc_str

    # Multi-span per-span assembly with hwdecode="auto" + CUDA supported injects -hwaccel cuda
    # before each span's -i (guarantees coverage parity on GPU-less Linux CI runners).
    from hawedit.assembly import AssemblySpan
    from hawedit.sentences import Sentence

    span_s0 = Sentence(words=(Word("سڵاو", 2_460, 4_920, 0.99),), complete=True)
    span_s1 = Sentence(words=(Word("باشە", 0, 2_460, 0.99),), complete=True)
    captured_cmds.clear()
    render_clip(
        clip,
        src_mp4,
        ass_path,
        FONTS_DIR,
        tmp_path / "out_per_span_cuda.mp4",
        1920,
        1080,
        encoder=Encoder.X264,
        ffmpeg=Path("ffmpeg"),
        fps=25.0,
        deliverable=False,
        for_review=True,
        subtitle_overlay_path=ov_mov,
        assembly_spans=(
            AssemblySpan(0, 2_460, 4_920, 2_460, (span_s0,)),
            AssemblySpan(1, 0, 2_460, 2_460, (span_s1,)),
        ),
        hwdecode="auto",
    )
    span_cmd = captured_cmds[-1]
    assert span_cmd.count("-hwaccel") == 2

    # hwdecode="auto" when runtime CUDA probe returns False (CPU-only Linux CI) omits -hwaccel
    # cleanly instead of passing a broken CUDA decode flag.
    monkeypatch.setattr(
        "hawedit.v8.episode_proxy.probe_cuda_hwdecode_supported",
        lambda _ff, _codec: False,
    )
    captured_cmds.clear()
    render_clip(
        clip,
        src_mp4,
        ass_path,
        FONTS_DIR,
        tmp_path / "out_auto_cpu.mp4",
        1920,
        1080,
        encoder=Encoder.X264,
        ffmpeg=Path("ffmpeg"),
        fps=25.0,
        deliverable=False,
        for_review=True,
        subtitle_overlay_path=ov_mov,
        hwdecode="auto",
    )
    assert "-hwaccel" not in captured_cmds[-1]

    # Explicit hwdecode="cuda" raises strict RenderError when unsupported (zero silent fallback).
    with pytest.raises(RenderError, match="hwdecode='cuda'"):
        render_clip(
            clip,
            src_mp4,
            ass_path,
            FONTS_DIR,
            tmp_path / "out_cuda_fail.mp4",
            1920,
            1080,
            encoder=Encoder.X264,
            ffmpeg=Path("ffmpeg"),
            fps=25.0,
            deliverable=False,
            for_review=True,
            subtitle_overlay_path=ov_mov,
            hwdecode="cuda",
        )


def test_cli_platform_duration_budgets_and_wave2_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Platform duration budgets bind CLI defaults; explicit --max-duration-ms always wins."""
    # 1. Both episode and single-clip parsers expose Wave-2 flags cleanly.
    lut_p = tmp_path / "look.cube"
    lut_p.write_text("LUT_3D_SIZE 2\n", encoding="utf-8")
    broll_d = tmp_path / "broll_vault"
    broll_d.mkdir()

    ep_args = build_episode_parser().parse_args(
        [
            "ep.mp4",
            "--out-dir",
            str(tmp_path / "out"),
            "--lang",
            "en",
            "--speech-rescue",
            "wpe",
            "--hwdecode",
            "cuda",
            "--lut-path",
            str(lut_p),
            "--broll-dir",
            str(broll_d),
            "--no-defer-split-hook",
            "--pipeline-workers",
            "3",
        ]
    )
    assert ep_args.lang == "en"
    assert ep_args.speech_rescue == "wpe"
    assert ep_args.hwdecode == "cuda"
    assert ep_args.lut_path == lut_p
    assert ep_args.broll_dir == broll_d
    assert ep_args.no_defer_split_hook is True
    assert ep_args.pipeline_workers == 3

    clip_args = build_compile_parser().parse_args(
        [
            "clip.mp4",
            "--transcript",
            "t.json",
            "--sentences",
            "0",
            "--out-dir",
            str(tmp_path / "out"),
            "--lang",
            "auto",
            "--speech-rescue",
            "off",
            "--hwdecode",
            "off",
            "--lut-path",
            str(lut_p),
            "--broll-dir",
            str(broll_d),
            "--no-defer-split-hook",
        ]
    )
    assert clip_args.lang == "auto"
    assert clip_args.speech_rescue == "off"
    assert clip_args.hwdecode == "off"
    assert clip_args.lut_path == lut_p
    assert clip_args.broll_dir == broll_d
    assert clip_args.no_defer_split_hook is True

    # 2. _run_episode_cli resolves platform defaults & honors explicit overrides.
    import hawedit.v8.__main__ as cli_mod

    seen_cfgs: list[V8EpisodeConfig] = []

    def _spy_compile_ep(**kw: Any) -> Any:
        seen_cfgs.append(kw["config"])
        return type("_Res", (), {"to_dict": lambda self: {"ok": True}})()

    monkeypatch.setattr(cli_mod, "compile_v8_episode", _spy_compile_ep)
    src = tmp_path / "ep.mp4"
    src.write_bytes(b"mp4")
    tr = tmp_path / "t.json"
    tr.write_text("[]", encoding="utf-8")

    for prof, exp_min, exp_max in (
        ("reels", 30_000, 58_000),
        ("shorts", 28_000, 58_000),
        ("tiktok", 30_000, 60_000),
        ("generic", 30_000, 68_000),
    ):
        rc = main(
            [
                "episode",
                str(src),
                "--out-dir",
                str(tmp_path / f"out_{prof}"),
                "--transcript",
                str(tr),
                "--platform-profile",
                prof,
            ]
        )
        assert rc == 0
        assert seen_cfgs[-1].min_duration_ms == exp_min
        assert seen_cfgs[-1].max_duration_ms == exp_max

    # Explicit --max-duration-ms 95000 ALWAYS wins over reels 58s default!
    rc_override = main(
        [
            "episode",
            str(src),
            "--out-dir",
            str(tmp_path / "out_override"),
            "--transcript",
            str(tr),
            "--platform-profile",
            "reels",
            "--max-duration-ms",
            "95000",
        ]
    )
    assert rc_override == 0
    assert seen_cfgs[-1].min_duration_ms == 30_000
    assert seen_cfgs[-1].max_duration_ms == 95_000


def test_curiosity_gap_semantic_hook_preserved_not_clobbered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Strong curiosity-gap semantic_hook_title_ckb is preserved verbatim (no verbatim echo)."""
    import hawedit.v8.compiler as comp_mod

    src_mp4 = tmp_path / "src.mp4"
    src_mp4.write_bytes(b"fake-mp4")
    words = _kurdish_words()
    dur_ms = 6_000
    prepared = _fake_prepared(tmp_path, words, dur_ms)
    curiosity_hook = "ئەو نهێنییەی تەکنەلۆژیا کەس باسی ناکات؟"

    monkeypatch.setattr(comp_mod, "_prepare_real_timeline", lambda **_kw: prepared)
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_kw: type(
            "_Sal",
            (),
            {
                "protected_regions": (),
                "reaction_spans": (),
                "to_dict": lambda self: {
                    "backends_used": [],
                    "protected_regions": [],
                    "reaction_spans": [],
                    "emphasis_peaks_ms": [],
                },
            },
        )(),
    )
    monkeypatch.setattr(
        comp_mod.DefaultV8ClipRenderer,
        "render_clip_media",
        lambda _self, **kw: (kw["output_mp4"].write_bytes(b"mp4"), kw["output_mp4"])[1],
    )
    monkeypatch.setattr(
        comp_mod.DefaultV8SubtitleRenderer,
        "render_subtitles",
        lambda _self, **kw: SubtitleArtifact(
            engine="libass", ass_path=kw["out_dir"] / "s.ass", overlay_path=None, chunk_count=1
        ),
    )

    res = compile_v8_clip(
        source_mp4=src_mp4,
        clip_id="curiosity-hook-clip",
        clip_in_ms=0,
        clip_out_ms=dur_ms,
        words=words,
        out_dir=tmp_path / "out",
        config=V8CompileConfig(
            director_backend="offline",
            sub_engine="libass",
            enable_asd=False,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
            enable_broll=False,
            show_hook_banner=True,
        ),
        semantic_hook_title_ckb=curiosity_hook,
    )
    assert res.script.hook_title_ckb == curiosity_hook


def test_multilingual_english_compile_end_to_end_zero_sorani_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--lang en (and auto-detected English) compiles cleanly with zero Sorani script crash."""
    import hawedit.v8.compiler as comp_mod

    src_mp4 = tmp_path / "en_src.mp4"
    src_mp4.write_bytes(b"fake-en-mp4")
    en_tokens = (
        "Why",
        "did",
        "modern",
        "rockets",
        "finally",
        "land",
        "back",
        "on",
        "the",
        "pad",
    )
    en_words = tuple(Word(tok, i * 450, i * 450 + 380, 0.99) for i, tok in enumerate(en_tokens))
    dur_ms = 5_000
    prepared = _fake_prepared(tmp_path, en_words, dur_ms)

    monkeypatch.setattr(comp_mod, "_prepare_real_timeline", lambda **_kw: prepared)
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_kw: type(
            "_Sal",
            (),
            {
                "protected_regions": (),
                "reaction_spans": (),
                "to_dict": lambda self: {
                    "backends_used": [],
                    "protected_regions": [],
                    "reaction_spans": [],
                    "emphasis_peaks_ms": [],
                },
            },
        )(),
    )
    monkeypatch.setattr(
        comp_mod.DefaultV8ClipRenderer,
        "render_clip_media",
        lambda _self, **kw: (kw["output_mp4"].write_bytes(b"mp4"), kw["output_mp4"])[1],
    )
    monkeypatch.setattr(
        comp_mod.DefaultV8SubtitleRenderer,
        "render_subtitles",
        lambda _self, **kw: SubtitleArtifact(
            engine="libass", ass_path=kw["out_dir"] / "s.ass", overlay_path=None, chunk_count=2
        ),
    )

    en_hook = "The hidden trick behind reusable rockets"
    res = compile_v8_clip(
        source_mp4=src_mp4,
        clip_id="en-clip-01",
        clip_in_ms=0,
        clip_out_ms=dur_ms,
        words=en_words,
        out_dir=tmp_path / "out_en",
        config=V8CompileConfig(
            director_backend="offline",
            sub_engine="libass",
            language="auto",
            enable_asd=False,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
            enable_broll=False,
            show_hook_banner=True,
        ),
        semantic_hook_title_ckb=en_hook,
    )
    assert res.script.hook_title_ckb == en_hook
    assert [w.w for w in res.repaired_words] == list(en_tokens)
    wdoc = json.loads((tmp_path / "out_en" / "en-clip-01.words.json").read_text(encoding="utf-8"))
    assert wdoc["language"] == "en"


def test_episode_proxy_mirage_cache_broll_dedup_and_nle_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EpisodeMediaProxy slicing, MirageClipFrameCache hit, episode B-roll dedup & NLE sidecar."""
    import hawedit.v8.compiler as comp_mod
    import hawedit.v8.episode as ep_mod

    # 1. _extract_assembled_proxy_and_wav routes through slice_proxy_spans_fast + 48k WAV slice.
    proxy_vid = tmp_path / "ep_640p.mp4"
    proxy_vid.write_bytes(b"proxy-640p")
    ep_wav = _write_wav(tmp_path / "ep_48k.wav", sr=48_000, ch=2, dur_s=3.0)
    proxy = EpisodeMediaProxy(
        source_video=tmp_path / "src.mp4",
        proxy_video_640p=proxy_vid,
        episode_wav_48k=ep_wav,
        source_width=3840,
        source_height=2160,
        proxy_width=1138,
        proxy_height=640,
        fps=25.0,
        duration_ms=3_000,
        hwaccel_used="cuda",
    )
    slice_calls: list[tuple[Any, ...]] = []

    def _fake_slice(_prx: EpisodeMediaProxy, spans: Any, dest: Path, *, ffmpeg: Path) -> Path:
        _ = ffmpeg
        slice_calls.append(tuple(spans))
        dest.write_bytes(b"sliced-proxy")
        return dest

    monkeypatch.setattr(comp_mod, "slice_proxy_spans_fast", _fake_slice)
    sent = Sentence(words=(Word("سڵاو", 0, 500, 0.99),), complete=True)
    spans = (
        AssemblySpan(0, 0, 1_000, 1_000, (sent,)),
        AssemblySpan(1, 1_500, 2_500, 1_000, (sent,)),
    )
    out_p, out_w = _extract_assembled_proxy_and_wav(
        tmp_path / "src.mp4",
        spans,
        tmp_path / "clip_proxy.mp4",
        tmp_path / "clip_16k.wav",
        ffmpeg=Path("ffmpeg"),
        episode_proxy=proxy,
    )
    assert slice_calls == [spans]
    assert out_p.is_file() and out_w.is_file()
    with wave.open(str(out_w), "rb") as wf:
        assert wf.getframerate() == 16_000
        assert wf.getnchannels() == 1
        assert wf.getnframes() > 25_000

    # 2. MirageClipFrameCache deduplicates awareness + saliency scans (1 miss, 1 hit) with 4K scale
    ff = find_ffmpeg()
    if ff is not None:
        tiny_vid = tmp_path / "mirage_640p.mp4"
        subprocess.run(
            [
                str(ff),
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc=s=640x360:r=10:d=1.0",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-y",
                str(tiny_vid),
            ],
            check=True,
        )

        class _FakeMirage:
            def __init__(self) -> None:
                self.calls = 0

            def describe(self, image: Any, **_s: Any) -> dict[str, Any]:
                self.calls += 1
                assert image.shape[0] > 0 and image.shape[1] > 0
                return {
                    "summary": "podcast studio desk",
                    "objects": [
                        {"label": "screen", "bbox": [0.1, 0.1, 0.4, 0.3], "confidence": 0.9}
                    ],
                    "text": [],
                    "events": [],
                    "relations": [],
                }

            def extract(self, image: Any, form: Any, **_s: Any) -> dict[str, Any]:
                _ = (image, form)
                return {}

        runner = _FakeMirage()
        cache = MirageClipFrameCache()
        crops_4k = ((0, 1_000, 1200, 0, 1215, 2160),)
        vg = run_local_video_awareness(
            tiny_vid,
            1_000,
            backend="cactus-mirage",
            strict=True,
            mirage_runner=runner,
            mirage_cache=cache,
            crop_windows=crops_4k,
            crop_source_size=(3840, 2160),
        )
        assert vg is not None and vg.models_used == ("cactus/mirage",)
        assert cache.misses == 1 and cache.hits == 0
        scan2 = cache.get_or_analyze(
            tiny_vid,
            1_000,
            crop_windows=crops_4k,
            crop_source_size=(3840, 2160),
            runner=runner,
        )
        assert cache.misses == 1 and cache.hits == 1
        assert len(scan2.protected_regions) >= 1

    # 3. Episode B-roll asset ID deduplication across compiled clips
    src_ep = tmp_path / "ep_src.mp4"
    src_ep.write_bytes(b"ep-mp4")
    tr_words = [
        {"w": f"وشە{i}", "start_ms": i * 500, "end_ms": i * 500 + 400, "conf": 0.98}
        for i in range(40)
    ]
    tr_path = tmp_path / "ep.words.json"
    tr_path.write_text(json.dumps({"words": tr_words}), encoding="utf-8")
    ep_wav_16k = _write_wav(tmp_path / "ep16.wav", sr=16_000, ch=1, dur_s=21.0)

    r1 = MultiCutStoryRecipe(
        story_id="s1",
        hook_title_ckb="چیرۆکی یەکەم",
        keep_spans=(WordSpan(0, 14, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="گرنگە",
        viral_score=0.92,
    )
    r2 = MultiCutStoryRecipe(
        story_id="s2",
        hook_title_ckb="چیرۆکی دووەم",
        keep_spans=(WordSpan(20, 34, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="گرنگە",
        viral_score=0.90,
    )

    seen_excluded: list[frozenset[str]] = []

    def _fake_clip_compiler(**kw: Any) -> V8CompileResult:
        cfg_in: V8CompileConfig = kw["config"]
        seen_excluded.append(cfg_in.exclude_broll_asset_ids)
        out_dir: Path = kw["out_dir"]
        cid: str = kw["clip_id"]
        mp4_p = out_dir / f"{cid}.v8.mp4"
        mp4_p.write_bytes(b"mp4")
        sc = DirectorScript(clip_id=cid, hook_title_ckb=kw.get("semantic_hook_title_ckb") or cid)
        sc_p = out_dir / f"{cid}.director.json"
        sc_p.write_text(sc.to_json(), encoding="utf-8")
        ass_p = out_dir / f"{cid}.v8.ass"
        ass_p.write_text("[Script Info]\n", encoding="utf-8")
        return V8CompileResult(
            clip_id=cid,
            output_mp4=mp4_p,
            script=sc,
            script_path=sc_p,
            repaired_words=tuple(kw["words"]),
            camera_filter="",
            camera_jump_cuts_ms=(),
            subtitles=SubtitleArtifact(
                engine="libass", ass_path=ass_p, overlay_path=None, chunk_count=1
            ),
            locked_crops=(),
            critique=None,
            critique_revisions=0,
            director_backend="local-omni",
            sub_engine="libass",
            used_broll_asset_ids=(
                ("pexels:99999",) if len(seen_excluded) == 1 else ("pexels:88888",)
            ),
        )

    monkeypatch.setattr(ep_mod, "probe_duration_ms", lambda _s, _f: 21_000)
    monkeypatch.setattr(ep_mod, "refine_story_pruning", lambda _w, rec, **_kw: rec)
    monkeypatch.setattr(
        ep_mod,
        "verify_story_meaning_preservation",
        lambda _w, rec, **_kw: (
            rec,
            type("_Ver", (), {"restored_drop_indices": ()})(),
        ),
    )

    compile_v8_episode(
        src_ep,
        tmp_path / "ep_out",
        transcript_path=tr_path,
        audio_wav_path=ep_wav_16k,
        story_recipes=(r1, r2),
        config=V8EpisodeConfig(
            director="local-omni",
            sub_engine="libass",
            max_clips=2,
            min_duration_ms=4_000,
            max_duration_ms=12_000,
            enable_asd=False,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
            pipeline_workers=1,
        ),
        clip_compiler=_fake_clip_compiler,
        cover_extractor=lambda _mp4, cov, _t: (cov.write_bytes(b"\x89PNG\r\n\x1a\n"), cov)[1],
    )
    assert seen_excluded[0] == frozenset()
    assert "pexels:99999" in seen_excluded[1]

    # 4. NLE metadata loader reads persisted camera punches, J/L cuts & LUT path from .words.json
    nle_words = tmp_path / "demo.words.json"
    nle_words.write_text(
        json.dumps(
            {
                "nle_camera_punches": [
                    {
                        "start_ms": 2_000,
                        "end_ms": 4_500,
                        "scale_start": 1.0,
                        "scale_end": 1.15,
                        "kind": "punch_cut",
                    }
                ],
                "nle_jl_cut_offsets_ms": [{"cut_ms": 2_000, "offset_ms": -180}],
                "lut_path": str(tmp_path / "brand_look.cube"),
            }
        ),
        encoding="utf-8",
    )
    punches, jl_offs, lut_loaded = _load_nle_metadata_from_words_json(tmp_path / "demo.v8.mp4")
    assert len(punches) == 1 and punches[0].scale_end == 1.15
    assert len(jl_offs) == 1 and jl_offs[0].offset_ms == -180
    assert lut_loaded == tmp_path / "brand_look.cube"


def test_p0_proxy_slice_zero_frame_drift_and_tpad_freeze_parity(tmp_path: Path) -> None:
    """Real FFmpeg proof: 5 non-40ms spans (+280ms tpad head freeze) match 4K to 0 frames."""
    from hawedit.assembly import AssemblySpan, _per_span_input_args, assembled_splice_filter
    from hawedit.captions import find_ffmpeg
    from hawedit.sentences import Sentence
    from hawedit.v8.episode_proxy import build_or_load_episode_proxy, slice_proxy_spans_fast

    ff = find_ffmpeg()
    assert ff is not None, "ffmpeg is required for real-FFmpeg proxy parity regression test"

    # 12s 25fps source with alternating high-contrast colors every 1.0s so every splice/cut is sharp
    src = tmp_path / "src_4k_sim.mp4"
    color_parts = []
    colors = (
        "#101010",
        "#e03030",
        "#20b020",
        "#2040e0",
        "#e0d020",
        "#c020c0",
        "#20c0c0",
        "#f0f0f0",
        "#804010",
        "#108080",
        "#801080",
        "#404040",
    )
    for i, col in enumerate(colors):
        color_parts.append(f"color=c={col}:s=320x180:r=25:d=1[c{i}]")
    cat = "".join(f"[c{i}]" for i in range(len(colors))) + f"concat=n={len(colors)}:v=1:a=0[v]"
    subprocess.run(
        [
            str(ff),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-filter_complex",
            ";".join(color_parts) + ";" + cat,
            "-f",
            "lavfi",
            "-i",
            "sine=f=440:r=48000:d=12",
            "-map",
            "[v]",
            "-map",
            "0:a",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-g",
            "25",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(src),
        ],
        check=True,
    )

    proxy = build_or_load_episode_proxy(
        src, tmp_path / "proxy_cache", ffmpeg=ff, hwdecode="off", fps=25.0
    )

    # 5 adversarial non-40ms-aligned spans; span[1] carries a 280 ms tpad head freeze.
    raw_spans = (
        (1_010, 2_030, 0),
        (3_010, 4_030, 280),
        (5_010, 6_030, 0),
        (7_010, 8_030, 0),
        (9_010, 10_030, 0),
    )
    spans = tuple(
        AssemblySpan(
            span_index=idx,
            source_in_ms=s,
            source_out_ms=e,
            duration_ms=e - s,
            sentences=(Sentence(words=(Word("w", s, e, 1.0),), complete=True),),
            video_head_freeze_ms=h_freeze,
        )
        for idx, (s, e, h_freeze) in enumerate(raw_spans)
    )

    # 1. Proxy slice via slice_proxy_spans_fast (preserving video_head_freeze_ms)
    proxy_sliced = slice_proxy_spans_fast(proxy, spans, tmp_path / "proxy_sliced.mp4", ffmpeg=ff)

    # 2. Exact render_clip 4K splice filter (v=1:a=1 + fps=25)
    render_out = tmp_path / "render_4k_sim.mp4"
    src_args, offs = _per_span_input_args(spans, src)
    splice_fc = (
        assembled_splice_filter(spans, crossfade_ms=0, input_offsets_ms=offs, fps=25.0)
        + ";[a_concat]anullsink;[v_concat]fps=25[vout]"
    )
    subprocess.run(
        [
            str(ff),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            *src_args,
            "-filter_complex",
            splice_fc,
            "-map",
            "[vout]",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(render_out),
        ],
        check=True,
    )

    def _decode_gray_cuts(mp4: Path) -> tuple[int, list[int]]:
        raw = subprocess.check_output(
            [
                str(ff),
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(mp4),
                "-vf",
                "scale=64:36,format=gray",
                "-f",
                "rawvideo",
                "-",
            ]
        )
        n_fr = len(raw) // (64 * 36)
        arr = np.frombuffer(raw[: n_fr * 64 * 36], dtype=np.uint8).reshape(n_fr, 36, 64)
        cuts: list[int] = []
        for fi in range(1, n_fr):
            mad = float(
                np.mean(np.abs(arr[fi].astype(np.float32) - arr[fi - 1].astype(np.float32)))
            )
            if mad >= 12.0:
                cuts.append(fi)
        return n_fr, cuts

    n_prx, cuts_prx = _decode_gray_cuts(proxy_sliced)
    n_rnd, cuts_rnd = _decode_gray_cuts(render_out)
    assert n_prx == n_rnd, f"frame drift: proxy={n_prx} vs render={n_rnd}"
    assert cuts_prx == cuts_rnd, f"cut drift: proxy={cuts_prx} vs render={cuts_rnd}"


def test_p0_tier4_blink_snap_locks_native_studio_cuts_and_snaps_virtual_cuts() -> None:
    """Tier-4 perceptual snapping NEVER shifts native studio cuts/splices; only virtual cuts."""
    from hawedit.v8.compiler import _snap_virtual_camera_crops_to_perceptual_anchors

    crops = (
        LockedCropWindow(0, 4_000, 960, 420, 240, active_track_id=1),
        LockedCropWindow(4_000, 8_000, 500, 420, 240, active_track_id=2),  # native studio cut
        LockedCropWindow(8_000, 12_000, 1400, 420, 240, active_track_id=1),  # span splice
        LockedCropWindow(12_000, 15_850, 960, 420, 240, active_track_id=2),  # virtual cut
        LockedCropWindow(15_850, 20_000, 600, 420, 240, active_track_id=1),  # near native 16000
    )
    snapped = _snap_virtual_camera_crops_to_perceptual_anchors(
        crops,
        duration_ms=20_000,
        hard_visual_cuts_ms=(4_000, 8_000, 16_000),
        blink_windows_ms=((3_960, 4_080), (11_980, 12_080)),
        saccade_peaks_ms=(8_060, 15_920),
        guard_ms=200,
    )
    # Native studio cut (4000) and span splice (8000) remain bit-exact locked!
    assert snapped[1].start_ms == 4_000 and snapped[0].end_ms == 4_000
    assert snapped[2].start_ms == 8_000 and snapped[1].end_ms == 8_000
    # Virtual cut at 12000 (far from native cuts) snaps cleanly to blink-end 12080!
    assert snapped[3].start_ms == 12_080 and snapped[2].end_ms == 12_080
    # Boundary at 15850 (within 200ms of native 16000) stays untouched!
    assert snapped[4].start_ms == 15_850 and snapped[3].end_ms == 15_850


def test_p0_universal_pre_aac_limiter_on_all_audio_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ALL render_clip audio branches (music, sfx, complex speech-only, -af) end with -1.50dB."""
    import hawedit.render as rnd_mod
    from hawedit.render import PRE_AAC_TRUE_PEAK_LIMITER
    from hawedit.v8.tiktok_subs import build_viral_tiktok_ass, pace_viral_captions

    src_mp4 = tmp_path / "src.mp4"
    src_mp4.write_bytes(b"fake-src")
    words = _kurdish_words()
    clip = _make_stub_clip("lim-check", hashlib.sha256(src_mp4.read_bytes()).hexdigest(), words)
    ass_path = tmp_path / "sub.ass"
    ass_path.write_text(
        build_viral_tiktok_ass(
            pace_viral_captions(words, duration_ms=clip.out_ms),
            clip_duration_ms=clip.out_ms,
        ),
        encoding="utf-8",
    )
    ov_mov = tmp_path / "ov.mov"
    ov_mov.write_bytes(b"fake-ov")
    music_wav = _write_wav(tmp_path / "music.wav", sr=48_000, ch=2, dur_s=2.0)
    _write_provenance(music_wav)
    captured_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[Any]:
        if "-version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="ffmpeg version 8.1.1\n", stderr="")
        if "-buildconf" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="--enable-libass --enable-libharfbuzz\n", stderr=""
            )
        captured_cmds.append(list(cmd))
        Path(cmd[-1]).write_bytes(b"encoded-mp4")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(rnd_mod, "assert_rtl_stack", lambda *_a, **_kw: None)
    monkeypatch.setattr(rnd_mod, "linked_libraries", lambda *_a, **_kw: frozenset())
    monkeypatch.setattr(rnd_mod, "encoder_available", lambda *_a, **_kw: True)
    monkeypatch.setattr(rnd_mod, "probe_duration_ms", lambda *_a, **_kw: clip.out_ms)
    monkeypatch.setattr(rnd_mod, "frame_duration_ms", lambda *_a, **_kw: 40.0)
    monkeypatch.setattr("hawedit.render.subprocess.run", _fake_run)

    cases: list[tuple[str, dict[str, Any]]] = [
        ("music", {"music_bed_path": music_wav}),
        ("sfx", {"cinema_sfx_events_ms": (1_200,)}),
        ("complex_speech_only", {"subtitle_overlay_path": ov_mov}),
        ("simple_af_speech_only", {}),
    ]
    for name, extra_kw in cases:
        captured_cmds.clear()
        render_clip(
            clip,
            src_mp4,
            ass_path,
            FONTS_DIR,
            tmp_path / f"out_{name}.mp4",
            1920,
            1080,
            encoder=Encoder.X264,
            ffmpeg=Path("ffmpeg"),
            fps=25.0,
            deliverable=False,
            for_review=True,
            hwdecode="off",
            **extra_kw,
        )
        cmd = captured_cmds[-1]
        if "-filter_complex" in cmd:
            fc = cmd[cmd.index("-filter_complex") + 1]
            assert f"{PRE_AAC_TRUE_PEAK_LIMITER}[a_out]" in fc, (name, fc)
        else:
            af = cmd[cmd.index("-af") + 1]
            assert af.endswith(PRE_AAC_TRUE_PEAK_LIMITER), (name, af)


def test_p1_hook_caption_clearance_pip_card_avoidance_and_upper_right_mirror() -> None:
    """4A hook-vs-caption clearance, 4B top_pip+card+caption separation, 4C upper_right mirror."""
    from hawedit.v8.compiler import _estimate_hook_banner_height_px, _resolve_safe_hook_y_top_px
    from hawedit.v8.face_occlusion import audit_overlay_face_occlusion
    from hawedit.v8.schema import VisualInterrupt
    from hawedit.v8.styles import resolve_client_style_preset
    from hawedit.v8.tiktok_subs import (
        _SkiaHarfBuzzShaper,
        build_viral_tiktok_ass,
        pace_viral_captions,
    )
    from hawedit.visual_saliency import solve_overlay_card_placements

    # 4A. Close-up 2-line chest hook (including 42-char R2 hooks) estimates true Skia height
    #     (~204 px, NOT 305 px), picks chest with >=36 px caption clearance & 0 face IoA on
    #     hairline close-ups (y=130..830), and picks top safe band (110 px) only when top has
    #     strictly lower face IoA (e.g. face sitting lower at y=340..1080).
    hook_2line = "بۆچی مۆدێلە بەهێزەکانی AI سنووردار دەکرێن؟"
    hook_h = _estimate_hook_banner_height_px(hook_2line, 1920)
    assert hook_h == 204
    assert _estimate_hook_banner_height_px("داهاتووی زیرەکی", 1920) == 124
    safe_chest_y = _resolve_safe_hook_y_top_px(
        1030.0,
        hook_text=hook_2line,
        caption_y_center_px=1344,
        face_boxes_ms=((0, 6_000, 130, 830),),
        platform_profile="reels",
        canvas_h=1920,
    )
    assert safe_chest_y + hook_h + 36 <= (1344 - 95)
    assert safe_chest_y >= 830 + 24

    # Huge close-up filling 140..1020 still prefers chest (IoA ~0.01) over forehead 110 (IoA ~0.20).
    huge_face_y = _resolve_safe_hook_y_top_px(
        1030.0,
        hook_text=hook_2line,
        caption_y_center_px=1344,
        face_boxes_ms=((0, 6_000, 140, 1020),),
        platform_profile="reels",
        canvas_h=1920,
    )
    assert huge_face_y > 900.0

    # Face sitting lower (340..1080): top safe band (110..314) has 0.0 face IoA -> wins cleanly!
    low_face_y = _resolve_safe_hook_y_top_px(
        1030.0,
        hook_text=hook_2line,
        caption_y_center_px=1344,
        face_boxes_ms=((0, 6_000, 340, 1080),),
        platform_profile="reels",
        canvas_h=1920,
    )
    assert low_face_y == SPLIT_SCREEN_SAFE_HOOK_Y_TOP_PX

    # audit_overlay_face_occlusion fails on hook-vs-caption collision and passes when cleared.
    occ_clash = audit_overlay_face_occlusion(
        duration_ms=4_000,
        hook_bbox_ms=(0, 2_400, 1030, 1260),
        caption_bboxes_ms=((400, 1_400, 1210, 1380),),
    )
    assert occ_clash.passed is False
    assert any("overlay_hook_caption_overlap" in d for d in occ_clash.defects)

    occ_clear = audit_overlay_face_occlusion(
        duration_ms=4_000,
        hook_bbox_ms=(0, 2_400, int(safe_chest_y), int(safe_chest_y) + hook_h),
        caption_bboxes_ms=((400, 1_400, 1229, 1459),),
    )
    assert occ_clear.passed is True

    # 4B. top_pip B-roll blocks top/upper_left/upper_right cards AND extra_avoid_boxes_ms keeps
    #     escaped captions out of the top_pip vertical band [200..700].
    vi_pip = VisualInterrupt(
        start_ms=11_000, end_ms=13_500, text_ckb="1 | ئیشی سکرتێری", position="upper_left"
    )
    placed_pip, _ = solve_overlay_card_placements(
        (vi_pip,),
        (),
        top_pip_broll_windows_ms=((10_000, 14_000),),
        platform_profile="reels",
    )
    assert all(p.position not in ("top", "upper_left", "upper_right") for p in placed_pip)

    chunks = pace_viral_captions(
        (Word("دانانی", 11_000, 11_700, 0.99), Word("مەوعید", 11_750, 12_500, 0.99)),
        duration_ms=15_000,
    )
    ass_avoid = build_viral_tiktok_ass(
        chunks,
        clip_duration_ms=15_000,
        protected_boxes_ms=((10_000, 14_000, 1200, 1550),),
        extra_avoid_boxes_ms=((10_000, 14_000, 200, 720),),
        platform_profile="reels",
    )
    assert r"\pos(540," in ass_avoid
    pos_y = int(ass_avoid.split(r"\pos(540,")[1].split(")")[0])
    assert pos_y >= 720 + 90 or pos_y <= 200 - 90

    # 4C. Left-shifted closeup face (fx0 < 0.35, ample right clearance) mirrors compact card to
    #     'upper_right' (x = 0.70..0.955) with 0.0 face overlap!
    left_face_crop = LockedCropWindow(
        start_ms=5_000,
        end_ms=12_000,
        focus_x_px=210,
        face_center_y_px=420,
        face_height_px=340,
        active_track_id=1,
    )
    closeup_prof = ShotVisualProfile(
        start_ms=5_000,
        end_ms=12_000,
        shot_scale="closeup",
        track_ids=(1,),
        dual_active_banter=False,
        hand_motion_energy=0.22,
        safe_overlay_zone="top_pip",
    )
    vi_corner = VisualInterrupt(
        start_ms=6_000, end_ms=9_000, text_ckb="20 دۆلار | سەبسکرایب", position="top"
    )
    placed_ur, _ = solve_overlay_card_placements(
        (vi_corner,),
        (),
        shot_profiles=(closeup_prof,),
        locked_crops=(left_face_crop,),
        source_height=1080,
        source_width=1920,
        platform_profile="reels",
    )
    assert len(placed_ur) == 1 and placed_ur[0].position == "upper_right"
    shaper = _SkiaHarfBuzzShaper(FONTS_DIR / "Vazirmatn.ttf")
    lay_ur = shaper.layout_visual_interrupt(
        6_000,
        9_000,
        "20 دۆلار | سەبسکرایب",
        "upper_right",
        width=1080,
        height=1920,
        y_center_px=1344,
        preset=resolve_client_style_preset("viral_gold"),
        platform_profile="reels",
    )
    assert lay_ur.box_right == pytest.approx(0.955 * 1080, abs=1.0)
    assert lay_ur.box_left >= 0.69 * 1080
    occ_ur = audit_overlay_face_occlusion(
        duration_ms=12_000,
        card_bboxes_ms=(
            (
                6_000,
                9_000,
                int(lay_ur.box_left),
                int(lay_ur.box_top),
                int(lay_ur.box_right),
                int(lay_ur.box_bottom),
            ),
        ),
        face_boxes_ms=((5_000, 12_000, 160, 180, 620, 740),),
    )
    assert occ_ur.passed is True
    assert occ_ur.max_face_overlap_ratio == 0.0


def test_p2_story_architect_hook_preserved_when_polish_not_synthesized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mirror c01/c03: polish echoes hook with hook_synthesized=False -> Story hook survives."""
    import hawedit.v8.compiler as comp_mod
    from hawedit.v8.editorial_polish import EditorialPolishResult

    src_mp4 = tmp_path / "src.mp4"
    src_mp4.write_bytes(b"mp4-bytes")
    words = _kurdish_words()
    dur_ms = 6_000
    prepared = _fake_prepared(tmp_path, words, dur_ms)
    strong_hook = "نهێنی کۆنتڕۆڵکردنی بازاڕی ژیری دەستکرد"

    monkeypatch.setattr(comp_mod, "_prepare_real_timeline", lambda **_kw: prepared)
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_kw: type(
            "_Sal",
            (),
            {
                "protected_regions": (),
                "reaction_spans": (),
                "to_dict": lambda self: {
                    "backends_used": ["yunet"],
                    "protected_regions": [],
                    "reaction_spans": [],
                    "emphasis_peaks_ms": [],
                },
            },
        )(),
    )
    monkeypatch.setattr(
        "hawedit.v8.editorial_polish.polish_clip_editorial_ckb",
        lambda *_a, **_kw: EditorialPolishResult(
            hook_title_ckb=strong_hook,
            word_repairs=(),
            insight_interrupts=(),
            visual_cues=(),
            hook_synthesized=False,
        ),
    )
    monkeypatch.setattr(
        comp_mod,
        "create_director_brain",
        lambda *_a, **_kw: type(
            "_FakeGemDir",
            (),
            {
                "direct_clip": lambda self, **_dk: DirectorScript(
                    clip_id="hook-keep",
                    hook_title_ckb="ئەمڕۆ باس لە داهاتووی زیرەکی",
                ),
            },
        )(),
    )
    monkeypatch.setattr(
        comp_mod.DefaultV8ClipRenderer,
        "render_clip_media",
        lambda _self, **kw: (kw["output_mp4"].write_bytes(b"mp4"), kw["output_mp4"])[1],
    )
    monkeypatch.setattr(
        comp_mod.DefaultV8SubtitleRenderer,
        "render_subtitles",
        lambda _self, **kw: SubtitleArtifact(
            engine="libass", ass_path=kw["out_dir"] / "s.ass", overlay_path=None, chunk_count=1
        ),
    )

    res = compile_v8_clip(
        source_mp4=src_mp4,
        clip_id="hook-keep",
        clip_in_ms=0,
        clip_out_ms=dur_ms,
        words=words,
        out_dir=tmp_path / "out_hook",
        semantic_hook_title_ckb=strong_hook,
        config=V8CompileConfig(
            director_backend="gemini",
            sub_engine="libass",
            show_hook_banner=True,
            enable_asd=False,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
            enable_coherence_pass=False,
            enable_broll=False,
        ),
    )
    assert res.script.hook_title_ckb == strong_hook


def test_p2_quarantined_grill_json_always_writes_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even when _enforce_grill raises ReelQualityError, .grill.json carries LUT & rescue fields."""
    src_mp4 = tmp_path / "src.mp4"
    src_mp4.write_bytes(b"mp4")
    words = _kurdish_words()
    dur_ms = 6_000
    rgb = np.full((8, 8, 3), 100, dtype=np.uint8)
    brand_cube = generate_reinhard_match_cube_lut([rgb], [rgb], tmp_path / "q_look.cube")
    _write_provenance(brand_cube)

    class _StubDir:
        def direct_clip(self, **_kw: Any) -> DirectorScript:
            return DirectorScript(clip_id="q-tel", hook_title_ckb="داهاتووی زیرەکی دەستکرد")

        def critique_clip(self, **_kw: Any) -> Any:
            raise AssertionError("critique disabled")

    class _StubSubs:
        def render_subtitles(self, **kw: Any) -> SubtitleArtifact:
            p = kw["out_dir"] / "q.ass"
            p.write_text("[Script Info]\n", encoding="utf-8")
            return SubtitleArtifact(engine="libass", ass_path=p, overlay_path=None, chunk_count=1)

    class _StubRnd:
        def render_clip_media(self, **kw: Any) -> Path:
            out_p: Path = kw["output_mp4"]
            out_p.write_bytes(b"mp4")
            return out_p

    out_dir = tmp_path / "q_out"
    with pytest.raises(ReelQualityError):
        compile_v8_clip(
            source_mp4=src_mp4,
            clip_id="q-tel",
            clip_in_ms=0,
            clip_out_ms=dur_ms,
            words=words,
            out_dir=out_dir,
            config=V8CompileConfig(
                director_backend="offline",
                sub_engine="libass",
                enable_asd=False,
                enable_critique=False,
                enable_grill=True,
                enable_local_vlm=False,
                lut_path=brand_cube,
            ),
            director=_StubDir(),
            subtitle_renderer=_StubSubs(),
            clip_renderer=_StubRnd(),
            video_griller=lambda p: VideoGrillReport(
                mp4_path=p,
                duration_ms=dur_ms,
                fps=25.0,
                frame_count=150,
                cut_times_s=(2.0, 2.12),
                double_cuts=((2.0, 2.12),),
                trailing_cuts=(),
                long_silences=(),
                audio_flat_factor=0.0,
                passed=False,
                defects=("double_cuts: 1 pair(s) <= 0.35s",),
            ),
        )

    grill_doc = json.loads((out_dir / "q-tel.grill.json").read_text(encoding="utf-8"))
    assert grill_doc["passed"] is False
    assert grill_doc["lut_applied"] == "q_look.cube"
    assert "broll_count" in grill_doc and grill_doc["broll_count"] == 0
    assert "speech_rescue" in grill_doc


def test_p98_guard_top_pip_broll_against_faces_promotes_overlapping_pip_to_fullscreen(
    tmp_path: Path,
) -> None:
    """R4 visual audit: top_pip B-roll never clips an active speaker's crown/forehead."""
    from hawedit.render import BRollItem, _top_pip_geometry
    from hawedit.v8.compiler import _guard_top_pip_broll_against_faces

    img = tmp_path / "broll.mp4"
    img.write_bytes(b"fake-broll")
    lut = tmp_path / "match.cube"
    lut.write_text("LUT_3D_SIZE 2\n", encoding="utf-8")

    overlapping_pip = BRollItem(
        path=img,
        start_ms=4_000,
        duration_ms=2_500,
        position="top_pip",
        width=840,
        lut_path=lut,
    )
    clear_wide_pip = BRollItem(
        path=img,
        start_ms=10_000,
        duration_ms=2_500,
        position="top_pip",
        width=840,
    )
    no_face_pip = BRollItem(
        path=img,
        start_ms=18_000,
        duration_ms=2_000,
        position="top_pip",
        width=840,
    )
    already_full = BRollItem(
        path=img,
        start_ms=24_000,
        duration_ms=2_000,
        position="fullscreen",
    )

    _pw, pip_h, _pr, pip_y = _top_pip_geometry(
        overlapping_pip, target_width=1080, target_height=1920
    )
    pip_bottom = pip_y + pip_h

    # Face 1 (during 3..8s) has crown inside pip_bottom + 16px margin -> must promote to fullscreen.
    # Face 2 (during 9..14s) is far below pip_bottom + 16px (wide shot) -> stays top_pip.
    face_boxes = (
        (3_000, 8_000, pip_bottom - 30, pip_bottom + 420),
        (9_000, 14_000, pip_bottom + 80, pip_bottom + 500),
    )

    guarded = _guard_top_pip_broll_against_faces(
        (overlapping_pip, clear_wide_pip, no_face_pip, already_full),
        face_boxes_ms=face_boxes,
        canvas_w=1080,
        canvas_h=1920,
    )
    assert len(guarded) == 4
    assert guarded[0].position == "fullscreen"
    assert guarded[0].lut_path == lut
    assert guarded[0].start_ms == 4_000 and guarded[0].duration_ms == 2_500
    assert guarded[1].position == "top_pip"
    assert guarded[2].position == "top_pip"
    assert guarded[3].position == "fullscreen"


def test_broll_concurrent_identical_hash_dedup_is_deterministic_in_cue_order(
    tmp_path: Path,
) -> None:
    """ThreadPoolExecutor completion order never lets a later cue steal an earlier cue's hash."""
    import time

    from hawedit.v8.broll import resolve_visual_cues_to_broll
    from hawedit.v8.story_editor import VisualCue

    bdir = tmp_path / "vault"
    bdir.mkdir()
    same_png = b"\x89PNG\r\n\x1a\n" + b"identical-content-bytes-for-hash-collision-test"
    (bdir / "kitchen_bread.png").write_bytes(same_png)
    (bdir / "server_rack.png").write_bytes(same_png)
    # Distinct second file for server_rack fallback test.
    alt_dir = tmp_path / "vault_with_alt"
    alt_dir.mkdir()
    (alt_dir / "kitchen_bread.png").write_bytes(same_png)
    (alt_dir / "server_rack_primary.png").write_bytes(same_png)
    (alt_dir / "server_rack_alt.png").write_bytes(same_png + b"-distinct-alt")

    cues = (
        VisualCue(5, 3_000, "broll_fullscreen", "kitchen bread"),
        VisualCue(15, 3_000, "broll_fullscreen", "server rack"),
    )
    word_map = {5: 5_000, 15: 15_000}

    def _skewed_transport(url: str, body: bytes | None, _headers: Any) -> tuple[int, bytes]:
        if url.endswith("/models"):
            return 200, json.dumps({"data": [{"id": "vl-model"}]}).encode()
        txt = (body or b"").decode("utf-8", errors="replace")
        # Deliberately delay cue 0 so cue 1 finishes first in ThreadPoolExecutor every single run.
        if "kitchen bread" in txt:
            time.sleep(0.08)
        return 200, json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "relevant": True,
                                    "score": 0.92,
                                    "has_text_clutter": False,
                                    "reason": "match",
                                }
                            )
                        }
                    }
                ]
            }
        ).encode()

    # 1. Identical hash across cue 0 and cue 1 -> cue 0 (kitchen_bread) ALWAYS wins ownership.
    items_only_dup, _ = resolve_visual_cues_to_broll(
        cues,
        word_map,
        duration_ms=28_000,
        cache_dir=tmp_path / "cache_dup",
        broll_dir=bdir,
        enable_web_stock=False,
        enable_ai_images=False,
        verify_with_gemini=False,
        verify_with_local_vision=True,
        local_vision_url="http://127.0.0.1:1234/v1",
        local_vision_model="vl-model",
        min_local_vision_score=0.80,
        max_broll_items=2,
        max_workers=2,
        transport=_skewed_transport,
    )
    assert len(items_only_dup) == 1
    assert items_only_dup[0].path.name.startswith("kitchen_bread_")

    # 2. When cue 1 has an alternate unclaimed file, cue 0 keeps kitchen_bread and cue 1
    #    deterministically falls through to its distinct alternate instead of racing!
    items_with_alt, _ = resolve_visual_cues_to_broll(
        cues,
        word_map,
        duration_ms=28_000,
        cache_dir=tmp_path / "cache_alt",
        broll_dir=alt_dir,
        enable_web_stock=False,
        enable_ai_images=False,
        verify_with_gemini=False,
        verify_with_local_vision=True,
        local_vision_url="http://127.0.0.1:1234/v1",
        local_vision_model="vl-model",
        min_local_vision_score=0.80,
        max_broll_items=2,
        max_workers=2,
        transport=_skewed_transport,
    )
    assert len(items_with_alt) == 2
    assert items_with_alt[0].path.name.startswith("kitchen_bread_")
    assert items_with_alt[1].path.name.startswith("server_rack_alt_")


def test_ocr_security_broll_id_sanitization_wikimedia_dedup_and_vault_limit(
    tmp_path: Path,
) -> None:
    """OCR High Security #1: path-traversal external IDs, Wikimedia dedup, vault limit."""
    from hawedit.v8.broll import (
        BRollAsset,
        _promote_verified_wikimedia_candidate,
        _sanitize_external_id_token,
        broll_asset_id,
        scan_local_broll_vault,
        search_pexels_broll,
        search_pixabay_broll,
        write_asset_provenance,
    )

    # 1. External ID sanitization blocks path traversal and keeps safe IDs intact.
    assert _sanitize_external_id_token("12345_abc-9") == "12345_abc-9"
    for evil in ("../../escape", "..\\evil\\x", "a/b", "id:with:colons"):
        tok = _sanitize_external_id_token(evil)
        assert len(tok) == 16 and "/" not in tok and "\\" not in tok and ".." not in tok

    # 2. Pexels & Pixabay with malicious external IDs cannot escape staging/cache dirs.
    cache_dir = tmp_path / "stock_cache"
    cache_dir.mkdir()
    fake_mp4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 20_000
    # Pre-seed excluded primary Pexels & Pixabay entries so slot_key uses external ID suffix.
    for prefix, query, prov in (
        ("px", "city", "pexels"),
        ("pb", "ocean", "pixabay"),
    ):
        from hawedit.v8.broll import _cache_key

        ck = _cache_key(prov, query, "broll_fullscreen")
        prim = cache_dir / f"{prefix}_{ck}.mp4"
        prim.write_bytes(fake_mp4)
        write_asset_provenance(
            prim,
            provider=prov,
            license_name="Commercial",
            query_en=query,
            asset_id=f"{prov}:old_primary",
        )

    def _evil_pexels_tx(url: str, _b: bytes | None, _h: Any) -> tuple[int, bytes]:
        if "api.pexels.com" in url:
            return 200, json.dumps(
                {
                    "videos": [
                        {
                            "id": "../../pwn_pexels",
                            "video_files": [
                                {
                                    "file_type": "video/mp4",
                                    "width": 1080,
                                    "size": 1000,
                                    "link": "https://videos.pexels.com/video-files/1/hd.mp4",
                                }
                            ],
                        }
                    ]
                }
            ).encode()
        return 200, fake_mp4

    px_asset = search_pexels_broll(
        "city",
        cache_dir,
        layout="broll_fullscreen",
        api_key="test-key",
        transport=_evil_pexels_tx,
        exclude_asset_ids=frozenset({"pexels:old_primary"}),
    )
    assert px_asset is not None
    assert px_asset.path.resolve().parent == cache_dir.resolve()
    assert "pwn_pexels" not in px_asset.path.name

    def _evil_pixabay_tx(url: str, _b: bytes | None, _h: Any) -> tuple[int, bytes]:
        if "pixabay.com/api" in url:
            return 200, json.dumps(
                {
                    "hits": [
                        {
                            "id": "../..\\pwn_pixabay",
                            "videos": {
                                "medium": {
                                    "width": 1280,
                                    "url": "https://cdn.pixabay.com/video/1/med.mp4",
                                }
                            },
                        }
                    ]
                }
            ).encode()
        return 200, fake_mp4

    pb_asset = search_pixabay_broll(
        "ocean",
        cache_dir,
        layout="broll_fullscreen",
        api_key="test-key",
        transport=_evil_pixabay_tx,
        exclude_asset_ids=frozenset({"pixabay:old_primary"}),
    )
    assert pb_asset is not None
    assert pb_asset.path.resolve().parent == cache_dir.resolve()
    assert "pwn_pixabay" not in pb_asset.path.name

    # 3. Wikimedia dedup promotion assigns a per-candidate key when primary wm_{key} is excluded.
    wm_cache = tmp_path / "wm_cache"
    wm_cache.mkdir()
    prim_wm = wm_cache / "wm_abc123.jpg"
    prim_wm.write_bytes(b"\xff\xd8\xff\xe0primary-jpg-bytes")
    write_asset_provenance(
        prim_wm, provider="wikimedia_commons", license_name="CC-BY", query_en="bridge"
    )
    excl_wm = frozenset({broll_asset_id(prim_wm)})
    cand_wm = tmp_path / "staged_new.jpg"
    cand_wm.write_bytes(b"\xff\xd8\xff\xe0distinct-second-jpg-bytes")
    promoted = _promote_verified_wikimedia_candidate(
        BRollAsset(
            path=cand_wm,
            provider="wikimedia_commons",
            license_name="CC-BY",
            query_en="bridge",
            similarity=0.8,
            is_video=False,
        ),
        cache_dir=wm_cache,
        key="abc123",
        exclude_asset_ids=excl_wm,
    )
    assert promoted.path != prim_wm
    assert promoted.path.name.startswith("wm_abc123_")
    assert broll_asset_id(promoted.path) not in excl_wm

    # 4. scan_local_broll_vault caps eager staging to `limit`.
    vault = tmp_path / "big_vault"
    vault.mkdir()
    for i in range(10):
        (vault / f"studio_scene_{i:02d}.png").write_bytes(b"\x89PNG\r\n\x1a\n" + f"s{i}".encode())
    capped = scan_local_broll_vault(vault, "studio scene", cache_dir=tmp_path / "v_cache", limit=3)
    assert len(capped) == 3


def test_ocr_security_lut3d_escaping_and_png_mask_exact_chunk(tmp_path: Path) -> None:
    """OCR High Security #2: _escape_filter_path (no ' breakout / ctrl chars) & exact tEXt chunk."""
    from hawedit.v8.color_harmony import (
        build_ffmpeg_lut3d_filter,
        ensure_rounded_rect_alpha_mask_png,
    )

    for bad_path in (Path("a\nb.cube"), Path("a\rb.cube"), Path("a\x00b.cube"), Path("   ")):
        with pytest.raises(ValueError):
            build_ffmpeg_lut3d_filter(bad_path)

    quoted_path = Path("/tmp/hawedit's_lut/look.cube")
    flt = build_ffmpeg_lut3d_filter(quoted_path, interp="tetrahedral")
    assert "file='" not in flt  # unquoted _escape_filter_path prevents single-quote breakout
    assert "\\'" in flt

    # Cached r20 PNG mask must NOT match a request for radius=2 (exact framed tEXt chunk check).
    mask_p = tmp_path / "pip_mask.png"
    ensure_rounded_rect_alpha_mask_png(120, 80, 20, mask_p)
    raw_r20 = mask_p.read_bytes()
    ensure_rounded_rect_alpha_mask_png(120, 80, 2, mask_p)
    raw_r2 = mask_p.read_bytes()
    assert raw_r2 != raw_r20


def test_ocr_high_asr_worker_language_fastwhisper_qwen_and_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OCR High #8: registry Kurdish aliases, asr_worker language forward, ASR fail-stops."""
    from hawedit import asr as asr_mod
    from hawedit import asr_worker
    from hawedit.registry import is_kurdish_language

    for ckb_code in ("ckb", "ckb_Arab", "ku-IQ", "ku-IR", "ku-Arab-IQ", "kur", "kmr", "sdh"):
        assert is_kurdish_language(ckb_code) is True, ckb_code
    for non_ckb in ("en", "en-US", "ar", "ar-IQ", "tr", "uk"):
        assert is_kurdish_language(non_ckb) is False, non_ckb

    # asr_worker forwards validated language into OmniAsrBackend and rejects mismatched backends.
    seg_wav = _write_wav(tmp_path / "seg_000.wav", sr=16_000, ch=1, dur_s=0.4)
    req_path = tmp_path / "request.json"
    req_path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "media_id": "ep_en",
                "validate_hard_segments": False,
                "language": "eng_Latn",
                "segments": [{"path": seg_wav.name, "start_ms": 0, "end_ms": 400}],
            }
        ),
        encoding="utf-8",
    )
    captured_langs: list[str] = []

    class _StubOmni:
        adapter_name = None
        llm_device = "cpu"
        ctc_device = "cpu"

        def __init__(self, *, language: str = "ckb_Arab", **_kw: Any) -> None:
            self.language = language
            captured_langs.append(language)

        def transcribe_segment(self, *_a: Any, **_kw: Any) -> Any:
            return asr_mod.SegmentTranscript(
                text_raw="hello",
                ctc_text="hello",
                words=(Word("hello", 0, 300, 0.99),),
                mean_logprob=-0.1,
            )

        def align_segment(self, *_a: Any, **_kw: Any) -> Any:
            return asr_mod.SegmentTranscript(
                text_raw="hello",
                ctc_text="hello",
                words=(Word("hello", 0, 300, 0.99),),
                mean_logprob=-0.1,
            )

        def release_draft_model(self) -> None:
            return None

    import sys
    import types

    monkeypatch.setitem(
        sys.modules,
        "torch",
        types.SimpleNamespace(cuda=types.SimpleNamespace(mem_get_info=lambda *_a, **_kw: (0, 0))),
    )
    monkeypatch.setattr(asr_worker, "assert_gpu_headroom", lambda *_a, **_kw: None)
    monkeypatch.setattr(asr_worker, "OmniAsrBackend", _StubOmni)
    tx = asr_worker._infer_request(req_path, backend=None, validator=None)
    assert captured_langs == ["eng_Latn"]
    assert tx.words[0].w == "hello"

    # Mismatched explicit backend language fails stop.
    wrong_backend = _StubOmni(language="ckb_Arab")
    with pytest.raises(ValueError, match="differs from supplied backend"):
        asr_worker._infer_request(req_path, backend=wrong_backend, validator=None)

    # FastWhisperEnglishAsrBackend fails stop when a non-empty segment omits word timestamps.
    class _SegNoWords:
        text = "hello world"
        avg_logprob = -0.2
        words: tuple[Any, ...] = ()

    class _FakeFwModel:
        def transcribe(self, *_a: Any, **_kw: Any) -> tuple[list[Any], Any]:
            return [_SegNoWords()], None

    fw = asr_mod.FastWhisperEnglishAsrBackend(language="en")
    monkeypatch.setattr(fw, "_load", lambda: _FakeFwModel())
    with pytest.raises(RuntimeError, match="returned no word timestamps"):
        fw._decode_words(seg_wav, effective_lang="en")

    # Qwen3MultilingualAsrBackend handles confidence=None and fails stop on NaN/bool timestamps.
    qwen_dir = tmp_path / "qwen_model"
    qwen_dir.mkdir()
    qb = asr_mod.Qwen3MultilingualAsrBackend(qwen_dir, language="en")
    monkeypatch.setattr(asr_mod, "assert_qwen_runtime", lambda: None)
    monkeypatch.setattr(qb, "_load", lambda: object())
    monkeypatch.setattr(asr_mod, "_qwen_audio_input", lambda _p: "audio")

    class _QwenItem:
        def __init__(self, text: str, words: list[dict[str, Any]]) -> None:
            self.text = text
            self.words = words

    monkeypatch.setattr(
        asr_mod,
        "transcribe_qwen_completed",
        lambda _m, _a: [
            _QwenItem("hello", [{"word": "hello", "start": 0.0, "end": 0.3, "confidence": None}])
        ],
    )
    q_res = qb.transcribe_segment(seg_wav, 0.4)
    assert len(q_res.words) == 1 and q_res.words[0].conf == 0.90

    monkeypatch.setattr(
        asr_mod,
        "transcribe_qwen_completed",
        lambda _m, _a: [_QwenItem("bad", [{"word": "bad", "start": float("nan"), "end": 0.3}])],
    )
    with pytest.raises(RuntimeError, match="non-finite timestamps"):
        qb.transcribe_segment(seg_wav, 0.4)


def test_ocr_high_prosody_22050hz_reframe_explicit_ms_asd_msg_and_fft_resample(
    tmp_path: Path,
) -> None:
    """OCR High #4/#5/#9 + Medium #10b: 22050 Hz prosody, explicit at_ms map, FFT resampler."""
    from hawedit.audio_craft import _resample_1d_bandlimited
    from hawedit.audio_signals import extract_prosody_highlight_peaks
    from hawedit.reframe import extract_blink_and_saccade_anchors
    from hawedit.v8.asd import (
        ActiveSpeakerError,
        FaceDetectionFrame,
        _normalize_supplied_gray_frames,
    )

    # 1. 22,050 Hz WAV prosody extraction uses exact sample timing (never crashes on drift).
    wav_22k = _write_wav(tmp_path / "speech_22k.wav", sr=22_050, ch=1, dur_s=4.5)
    peaks = extract_prosody_highlight_peaks(
        wav_22k, (Word("hello", 200, 700, 0.99), Word("world", 800, 1_400, 0.99))
    )
    assert isinstance(peaks, tuple)

    # 2. reframe.extract_blink_and_saccade_anchors honors explicit at_ms even when
    #    len(detections) == len(frames_gray) by coincidence (2 faces on frame 0, 0 on frame 1).
    f0 = np.full((64, 64), 128, dtype=np.uint8)
    f1 = np.full((64, 64), 128, dtype=np.uint8)
    small_f0 = FaceDetectionFrame(
        at_ms=0,
        track_id=1,
        cx=20.0,
        cy=20.0,
        w=10.0,
        h=10.0,
        landmarks=(17.0, 18.0, 23.0, 18.0, 20.0, 21.0, 18.0, 24.0, 22.0, 24.0),
    )
    big_f0 = FaceDetectionFrame(
        at_ms=0,
        track_id=2,
        cx=36.0,
        cy=32.0,
        w=24.0,
        h=24.0,
        landmarks=(30.0, 28.0, 42.0, 28.0, 36.0, 34.0, 32.0, 38.0, 40.0, 38.0),
    )
    metrics = extract_blink_and_saccade_anchors([f0, f1], [small_f0, big_f0], fps=25.0)
    assert (
        metrics.frames_analyzed == 1
    )  # mapped strictly to frame 0 (NOT falsely assigned to frame 1)

    # 3. asd._normalize_supplied_gray_frames error uses single braces {at_ms: frame}.
    with pytest.raises(ActiveSpeakerError) as exc_info:
        _normalize_supplied_gray_frames([f0], [0, 40], frames_fps=None)
    assert "{at_ms: frame}" in str(exc_info.value)
    assert "{{at_ms: frame}}" not in str(exc_info.value)

    # 4. Bandlimited FFT resampler suppresses 12 kHz out-of-band tone when downsampling 48k -> 16k.
    sr_hi = 48_000
    t = np.arange(sr_hi // 4, dtype=np.float64) / sr_hi
    high_tone = np.sin(2.0 * math.pi * 12_000.0 * t)
    down = _resample_1d_bandlimited(high_tone, sr_hi // 12)  # 16 kHz (Nyquist 8 kHz)
    assert float(np.sqrt(np.mean(down * down))) < 0.02


def test_ocr_story_nle_face_occlusion_and_band_meta_hardening(tmp_path: Path) -> None:
    """OCR #7/#10: EN/AR leaders, clipped punch + J/L map, partial split faces, strict JSON."""
    from hawedit.v8.face_occlusion import _effective_face_spans
    from hawedit.v8.nle_export import (
        NLECameraPunch,
        NLEExportError,
        _clipped_punch_endpoints,
        _compute_audio_frame_bounds,
        _normalize_jl_cut_offsets,
    )
    from hawedit.v8.story_editor import (
        _AR_PRECEDING_BOUND_MODIFIERS,
        _COLD_OPEN_SKIPPABLE_LEADERS_AR,
        _EN_PRECEDING_BOUND_MODIFIERS,
        _cold_open_preceded_by_bound_modifier,
    )
    from hawedit.v8.tiktok_subs import TikTokSubtitleError, read_overlay_band_metadata

    # 1. 'because' removed from EN bound modifiers; AR leaders separated from EN.
    assert "because" not in _EN_PRECEDING_BOUND_MODIFIERS
    assert "so" not in _COLD_OPEN_SKIPPABLE_LEADERS_AR
    assert "بسبب" in _AR_PRECEDING_BOUND_MODIFIERS
    en_w = (Word("because", 0, 200, 0.99), Word("people", 200, 500, 0.99))
    assert not _cold_open_preceded_by_bound_modifier(en_w, 1, language="en")

    # 2. NLE clipped punch interpolation + malformed J/L mapping + boundary-timestamp alignment.
    punch = NLECameraPunch(start_ms=1_000, end_ms=3_000, scale_start=1.0, scale_end=1.20)
    cs, ce, sc0, sc1 = _clipped_punch_endpoints(punch, 2_000, 4_000)
    assert (cs, ce) == (2_000, 3_000)
    assert abs(sc0 - 1.10) < 1e-6 and abs(sc1 - 1.20) < 1e-6
    with pytest.raises(NLEExportError, match="must include segment_index"):
        _normalize_jl_cut_offsets([{"offset_ms": -120}], [(0, 2_000), (2_000, 4_000)])
    # Sub-frame segment (2000..2010) dropped by quantization: J-cut on 5000ms still maps to 5000ms.
    orig_segs = [(0, 2_000), (2_000, 2_010), (2_010, 5_000), (5_000, 8_000)]
    q_segs = [(0, 2_010, 0, 50), (2_010, 5_000, 50, 125), (5_000, 8_000, 125, 200)]
    a_bounds = _compute_audio_frame_bounds(q_segs, {3: -200}, 25.0, 200, orig_segments_ms=orig_segs)
    assert a_bounds[0] == (0, 50)
    assert a_bounds[1] == (50, 120) and a_bounds[2] == (120, 200)

    # 3. face_occlusion synthesizes dual-pane faces for uncovered sub-intervals of merged splits.
    spans = _effective_face_spans(
        duration_ms=10_000,
        canvas_w=1080,
        canvas_h=1920,
        face_boxes_ms=((2_000, 2_200, 1_100, 1_450),),  # tiny 200ms sliver in bottom pane
        split_screen_windows_ms=((2_000, 5_000), (4_500, 7_000)),
    )
    bottom_cov = sorted((s.start_ms, s.end_ms) for s in spans if s.y0 >= 960)
    assert any(s == 2_200 and e == 7_000 for s, e in bottom_cov), bottom_cov

    # 4. read_overlay_band_metadata rejects booleans for ints and non-bool for cropped.
    ov = tmp_path / "ov_strict.mov"
    ov.write_bytes(b"mov")
    overlay_band_metadata_path(ov).write_text(
        json.dumps(
            {
                "canvas_width": True,
                "canvas_height": 1920,
                "overlay_y_offset_px": 1200,
                "band_height_px": 240,
                "cropped": True,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(TikTokSubtitleError, match="must be an integer"):
        read_overlay_band_metadata(ov)


def test_s2_compiler_episode_wiring_limiter_dedup_hooks_and_proxy_failstop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stage-2 wiring: single limiter, <350ms split drop, click dB, gpu_device_id=0, failstop."""
    import hawedit.render as rnd_mod
    from hawedit.v8 import episode as ep_mod
    from hawedit.v8.compiler import (
        DefaultV8ActiveSpeakerTracker,
        DefaultV8SubtitleRenderer,
        _filter_split_soft_breaks,
        _merge_split_hard_breaks,
        measure_audio_seam_clicks_db,
    )
    from hawedit.v8.episode import V8EpisodeConfig, V8EpisodeError, compile_v8_episode
    from hawedit.v8.episode_proxy import EpisodeProxyError

    # 1. Single PRE_AAC_TRUE_PEAK_LIMITER per audio branch (never duplicated in series).
    src_mp4 = tmp_path / "src.mp4"
    src_mp4.write_bytes(b"fake-src")
    words = _kurdish_words()
    clip = _make_stub_clip("lim-once", hashlib.sha256(src_mp4.read_bytes()).hexdigest(), words)
    ass_path = tmp_path / "sub.ass"
    ass_path.write_text("[Script Info]\n", encoding="utf-8")
    ov_mov = tmp_path / "ov.mov"
    ov_mov.write_bytes(b"fake-ov")
    captured_fc: list[str] = []
    sem_entered: list[int] = []

    class _ProbeSem:
        def __enter__(self) -> None:
            sem_entered.append(1)

        def __exit__(self, *_a: Any) -> None:
            return None

    def _fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[Any]:
        if "-version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="ffmpeg version 8.1.1\n", stderr="")
        if "-buildconf" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="--enable-libass --enable-libharfbuzz\n", stderr=""
            )
        if "-filter_complex" in cmd:
            captured_fc.append(cmd[cmd.index("-filter_complex") + 1])
        Path(cmd[-1]).write_bytes(b"encoded")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(rnd_mod, "assert_rtl_stack", lambda *_a, **_kw: None)
    monkeypatch.setattr(rnd_mod, "linked_libraries", lambda *_a, **_kw: frozenset())
    monkeypatch.setattr(rnd_mod, "encoder_available", lambda *_a, **_kw: True)
    monkeypatch.setattr(rnd_mod, "probe_duration_ms", lambda *_a, **_kw: clip.out_ms)
    monkeypatch.setattr(rnd_mod, "frame_duration_ms", lambda *_a, **_kw: 40.0)
    monkeypatch.setattr("hawedit.render.subprocess.run", _fake_run)

    render_clip(
        clip,
        src_mp4,
        ass_path,
        FONTS_DIR,
        tmp_path / "out_lim_once.mp4",
        1920,
        1080,
        encoder=Encoder.X264,
        ffmpeg=Path("ffmpeg"),
        fps=25.0,
        deliverable=False,
        for_review=True,
        subtitle_overlay_path=ov_mov,
        cinema_sfx_events_ms=(1_500,),
        hwdecode="off",
        encode_semaphore=_ProbeSem(),
    )
    assert sem_entered == [1]
    assert captured_fc and captured_fc[-1].count("alimiter=limit=-2.10dB") == 1

    # 2. _merge_split_hard_breaks & _filter_split_soft_breaks drop secondary clusters <350 ms.
    assert _merge_split_hard_breaks((2_424,), ((2_600, 9_960),), 15_000) == (2_424, 9_960)
    assert _filter_split_soft_breaks((2_424,), ((2_600, 9_960),), 15_000) == (9_960,)

    # 3. _refresh_face_boxes trims split windows out of solo face boxes.
    sub_r = DefaultV8SubtitleRenderer(width=1080, height=1920)
    sub_r._solo_face_boxes_ms = ((0, 10_000, 300, 700),)
    sub_r.set_split_screen_windows(((3_000, 6_000),))
    solo_remaining = [(s, e) for s, e, y0, _ in sub_r._face_boxes_ms if y0 == 300]
    assert solo_remaining == [(0, 3_000), (6_000, 10_000)]

    # 4. measure_audio_seam_clicks_db reports 0.0 dB on smooth speech onset (impulse_ratio < 6).
    sr = 48_000
    n = sr * 2
    pcm = np.zeros(n, dtype=np.float64)
    # Smooth onset after silence at 1000 ms (high outer-median SNR, low neighbor impulse ratio).
    t_s = np.arange(sr, dtype=np.float64) / sr
    env = np.minimum(1.0, t_s / 0.010)
    pcm[sr:] = env * 12_000.0 * np.sin(2.0 * math.pi * 250.0 * t_s)
    onset_db, onset_defects = measure_audio_seam_clicks_db(pcm.astype(np.int16), sr, (1_000,))
    assert onset_db == 0.0 and onset_defects == ()

    # 5. DefaultV8ActiveSpeakerTracker defaults to gpu_device_id=0 and exposes last_frames_fps.
    tracker = DefaultV8ActiveSpeakerTracker(onnx_model_path=None, use_gpu=False)
    assert tracker._gpu_device_id == 0
    assert tracker.last_frames_fps == tracker.last_proxy_fps

    # 6. V8EpisodeConfig rejects float pipeline_workers; EpisodeProxyError fails stop.
    with pytest.raises(V8EpisodeError, match="pipeline_workers must be an int"):
        V8EpisodeConfig(pipeline_workers=1.5)  # type: ignore[arg-type]

    tx_path = tmp_path / "ep.words.json"
    tx_path.write_text(
        json.dumps([{"w": w.w, "start_ms": w.start_ms, "end_ms": w.end_ms} for w in words]),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        ep_mod,
        "build_or_load_episode_proxy",
        lambda *_a, **_kw: (_ for _ in ()).throw(EpisodeProxyError("Refusing symlink work_dir")),
    )
    with pytest.raises(V8EpisodeError, match="Episode media proxy failed"):
        compile_v8_episode(
            src_mp4,
            tmp_path / "ep_out",
            transcript_path=tx_path,
            config=V8EpisodeConfig(
                director="offline",
                sub_engine="libass",
                ffmpeg=Path("ffmpeg"),
                enable_local_vlm=False,
            ),
        )


def test_r5_mirage_prop_filter_avoid_priority_and_grill_caption_sync() -> None:
    """R5 Catch #1: filter passive desk props, never shove captions onto faces/hooks, sync Grill."""
    from hawedit.shot_plan import ProtectedContentRegion, ProtectedRegionKind
    from hawedit.v8.compiler import SubtitleArtifact
    from hawedit.v8.tiktok_subs import build_viral_tiktok_ass, pace_viral_captions
    from hawedit.visual_saliency import (
        project_regions_to_vertical_boxes,
        resolve_chunk_safe_y_centers,
    )

    regions = (
        ProtectedContentRegion(
            region_id="mirage_9_6_laptop",
            kind=ProtectedRegionKind.DEMONSTRATION,
            box=(0.04, 0.71, 0.94, 0.99),
            importance=0.75,
            description="Mirage detected laptop",
            start_ms=0,
            end_ms=5_000,
        ),
        ProtectedContentRegion(
            region_id="mirage_2_2_food",
            kind=ProtectedRegionKind.TABLE_OBJECT,
            box=(0.25, 0.55, 0.55, 0.72),
            importance=0.75,
            description="Mirage detected food",
            start_ms=0,
            end_ms=5_000,
        ),
        ProtectedContentRegion(
            region_id="mirage_2_7_plate",
            kind=ProtectedRegionKind.TABLE_OBJECT,
            box=(0.02, 0.70, 0.96, 0.99),
            importance=0.75,
            description="Mirage detected plate",
            start_ms=0,
            end_ms=5_000,
        ),
        ProtectedContentRegion(
            region_id="slide_chart_0",
            kind=ProtectedRegionKind.GRAPHIC_OR_CHART,
            box=(0.08, 0.68, 0.92, 0.92),
            importance=0.95,
            description="Burned-in chart graphic",
            start_ms=0,
            end_ms=5_000,
        ),
    )
    filtered = project_regions_to_vertical_boxes(
        regions, canvas_height=1920, exclude_passive_desk_props=True
    )
    assert len(filtered) == 1
    assert filtered[0] == (0, 5_000, int(round(0.68 * 1920)), int(round(0.92 * 1920)))

    # Strict avoid priority: even when a real bottom chart collides with safe_default_y=1420,
    # if faces+hook occupy the upper canvas, caption stays at safe_default_y (0 face/hook overlap)
    # instead of shoving onto the speaker's chin or hook banner!
    chunk = pace_viral_captions(
        (Word("سڵاو", 1_000, 2_200, 0.99),),
        duration_ms=5_000,
    )[0]
    avoid_faces_and_hook = (
        (0, 5_000, 200, 960),  # face + top zone
        (0, 2_400, 980, 1_240),  # hook banner
    )
    ys = resolve_chunk_safe_y_centers(
        (chunk,),
        y_center_px=1_420,
        height=1_920,
        duration_ms=5_000,
        has_end_card=False,
        protected_boxes_ms=((0, 5_000, 1_300, 1_900),),
        avoid_boxes_ms=avoid_faces_and_hook,
        platform_profile="reels",
    )
    assert len(ys) == 1
    cy = ys[0]
    # Must have 0 overlap with face (200..960) and hook (980..1240).
    for _, _, a_top, a_bot in avoid_faces_and_hook:
        assert min(cy + 115, a_bot) <= max(cy - 115, a_top)

    # build_viral_tiktok_ass exports exact caption_bboxes_ms for SubtitleArtifact/Grill sync.
    recorded: list[tuple[int, int, int, int]] = []
    ass = build_viral_tiktok_ass(
        (chunk,),
        clip_duration_ms=5_000,
        resolved_caption_bboxes_out=recorded,
    )
    assert "سڵاو" in ass
    assert len(recorded) == 1
    assert recorded[0][0] == 1_000 and recorded[0][1] == 2_200
    art = SubtitleArtifact(
        engine="libass",
        ass_path=Path("stub.ass"),
        chunk_count=1,
        chunks=(chunk,),
        caption_bboxes_ms=tuple(recorded),
    )
    assert art.caption_bboxes_ms == tuple(recorded)


def test_r5_aac_encoder_flags_and_episode_over_nomination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5 Catch #2/#3: AAC anti-spike flags on render_clip & 12-story buffer for max_clips=8."""
    import hawedit.render as render_mod
    from hawedit.render import DELIVERY_AAC_ENCODER_ARGS, Encoder, render_clip
    from hawedit.v8 import episode as ep_mod
    from hawedit.v8.episode import V8EpisodeConfig, compile_v8_episode
    from hawedit.v8.story_editor import StoryEditorError

    assert DELIVERY_AAC_ENCODER_ARGS == ("-aac_is", "0", "-aac_pns", "0", "-aac_ms", "0")

    src_mp4 = tmp_path / "src.mp4"
    src_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    ass_path = tmp_path / "s.ass"
    ass_path.write_text("[Script Info]\n", encoding="utf-8")
    ov_mov = tmp_path / "ov.mov"
    ov_mov.write_bytes(b"fake-ov")
    clip = _make_stub_clip(
        "aac-flags", hashlib.sha256(src_mp4.read_bytes()).hexdigest(), _kurdish_words()
    )

    captured_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[Any]:
        if "-version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="ffmpeg version 8.1.1\n", stderr="")
        if "-buildconf" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="--enable-libass --enable-libharfbuzz\n", stderr=""
            )
        captured_cmds.append(list(cmd))
        Path(cmd[-1]).write_bytes(b"\x00\x00\x00\x18ftypmp42out")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(render_mod, "assert_rtl_stack", lambda *_a, **_kw: None)
    monkeypatch.setattr(render_mod, "linked_libraries", lambda *_a, **_kw: frozenset())
    monkeypatch.setattr(render_mod, "encoder_available", lambda *_a, **_kw: True)
    monkeypatch.setattr(render_mod, "frame_duration_ms", lambda *_a, **_kw: 40.0)
    monkeypatch.setattr(render_mod, "probe_duration_ms", lambda *_a, **_kw: clip.out_ms)
    monkeypatch.setattr("hawedit.render.subprocess.run", _fake_run)

    render_clip(
        clip,
        src_mp4,
        ass_path,
        FONTS_DIR,
        tmp_path / "out.mp4",
        1920,
        1080,
        encoder=Encoder.X264,
        ffmpeg=Path("ffmpeg"),
        fps=25.0,
        deliverable=False,
        for_review=True,
        subtitle_overlay_path=ov_mov,
        hwdecode="off",
    )
    assert captured_cmds
    cmd_str = " ".join(captured_cmds[-1])
    assert "-c:a aac -b:a 192k -aac_is 0 -aac_pns 0 -aac_ms 0" in cmd_str

    # Episode over-nomination buffer: max_clips=8 with overgenerate_candidates=True requests 12!
    seen_max_stories: list[int] = []
    words = [Word(f"وشە{i}", i * 500, i * 500 + 420, 0.98) for i in range(60)]
    tx_path = tmp_path / "ep8.words.json"
    tx_path.write_text(
        json.dumps([{"w": w.w, "start_ms": w.start_ms, "end_ms": w.end_ms} for w in words]),
        encoding="utf-8",
    )

    def _fake_plan(*_a: Any, **kw: Any) -> Any:
        seen_max_stories.append(int(kw["max_stories"]))
        raise StoryEditorError("stop_after_capture")

    monkeypatch.setattr(ep_mod, "plan_episode_multicut_stories", _fake_plan)
    monkeypatch.setattr(ep_mod, "_build_episode_pulse_annotations", lambda **_kw: ())
    monkeypatch.setattr(ep_mod, "probe_duration_ms", lambda *_a, **_kw: 30_000)
    ep_wav = _write_wav(tmp_path / "ep8.wav", sr=16_000, ch=1, dur_s=1.0)
    with pytest.raises(ep_mod.V8EpisodeError, match="stop_after_capture"):
        compile_v8_episode(
            src_mp4,
            tmp_path / "ep8_out",
            transcript_path=tx_path,
            audio_wav_path=ep_wav,
            config=V8EpisodeConfig(
                director="gemini",
                sub_engine="libass",
                max_clips=8,
                overgenerate_candidates=True,
                enable_local_vlm=False,
            ),
            clip_compiler=lambda **_kw: None,  # type: ignore[arg-type]
        )
    assert seen_max_stories == [12]


def test_r5_short_shot_merge_broll_card_exclusion_kickers_seam_and_nle_jl(
    tmp_path: Path,
) -> None:
    """R5 Catch #4/#5: <1s shot merge, Bit 4 arc, B-roll/caption card block, kickers, seam, NLE."""
    import importlib.util

    from hawedit.editorial_camera import (
        CameraDecisionRecord,
        CameraPlanResult,
        PlannedCameraShot,
    )
    from hawedit.v8.broll import _derive_kurdish_insight_kicker
    from hawedit.v8.compiler import (
        _SEAM_CLICK_MIN_JUMP,
        _merge_short_camera_shots,
        measure_audio_seam_clicks_db,
    )
    from hawedit.v8.nle_export import _load_clip_nle_model
    from hawedit.v8.schema import VisualInterrupt
    from hawedit.visual_saliency import (
        _platform_compact_card_zone_boxes,
        solve_overlay_card_placements,
    )

    # 1. Opening <1000ms flash shot (r06 0..360ms) merges cleanly into shot#1 keeping log aligned.
    sh0 = PlannedCameraShot(
        shot_index=0,
        camera_id="cam_1",
        track_id="track_1",
        scale="closeup",
        start_ms=0,
        end_ms=360,
        eyeline_dir="right",
        is_reverse_angle=False,
        cut_type="initial",
        av_offset_ms=0,
        handle_ms=0,
        active_speaker_track_id="track_1",
        reaction_captured=False,
        rationale="opening flash",
    )
    sh1 = PlannedCameraShot(
        shot_index=1,
        camera_id="cam_2",
        track_id="track_2",
        scale="medium",
        start_ms=360,
        end_ms=2_120,
        eyeline_dir="right",
        is_reverse_angle=True,
        cut_type="straight",
        av_offset_ms=0,
        handle_ms=0,
        active_speaker_track_id="track_2",
        reaction_captured=False,
        rationale="straight cut",
    )
    sh2 = PlannedCameraShot(
        shot_index=2,
        camera_id="cam_3",
        track_id="track_3",
        scale="closeup",
        start_ms=2_120,
        end_ms=4_400,
        eyeline_dir="left",
        is_reverse_angle=True,
        cut_type="j_cut",
        av_offset_ms=-300,
        handle_ms=300,
        active_speaker_track_id="track_3",
        reaction_captured=True,
        rationale="j-cut",
    )
    logs = tuple(
        CameraDecisionRecord(
            shot_index=s.shot_index,
            start_ms=s.start_ms,
            end_ms=s.end_ms,
            chosen_camera_id=s.camera_id,
            chosen_track_id=s.track_id,
            chosen_scale=s.scale,
            cut_type=s.cut_type,
            av_offset_ms=s.av_offset_ms,
            handle_ms=s.handle_ms,
            shot_score=1.0,
            transition_score=0.0,
            feasible_alternatives=(),
            rationale=s.rationale,
        )
        for s in (sh0, sh1, sh2)
    )
    plan = CameraPlanResult(
        duration_ms=4_400,
        shots=(sh0, sh1, sh2),
        baseline_speaker_locked_shots=(sh0, sh1, sh2),
        decision_log=logs,
        pruned_options=(),
        total_score=10.0,
        baseline_score=8.0,
        l_cut_count=0,
        j_cut_count=1,
        reaction_coverage_ms=1_000,
        baseline_reaction_coverage_ms=0,
        eyeline_violation_count=0,
        allow_anticipatory_cuts=True,
        use_reaction_evidence=True,
    )
    merged = _merge_short_camera_shots(plan, min_shot_ms=1_000)
    assert len(merged.shots) == 2
    assert len(merged.decision_log) == 2
    assert merged.shots[0].start_ms == 0 and merged.shots[0].end_ms == 2_120
    assert merged.shots[0].cut_type == "initial" and merged.shots[0].camera_id == "cam_2"
    assert min(s.duration_ms for s in merged.shots) >= 1_000
    assert merged.j_cut_count == 1

    # 2. Card vs active fullscreen B-roll suppression & active caption vertical-band avoidance.
    vi_broll = VisualInterrupt(12_200, 15_000, "1 | پیشەی وەرگێڕان", "chest")
    placed_br, dec_br = solve_overlay_card_placements(
        (vi_broll,),
        (),
        blocked_broll_windows_ms=((12_787, 15_387),),
    )
    assert placed_br == ()
    assert dec_br[0].action == "suppressed" and dec_br[0].reason == "broll_active"

    vi_cap = VisualInterrupt(8_000, 10_500, "ڕاستی | پیشەی وەرگێڕان", "chest")
    placed_cap, dec_cap = solve_overlay_card_placements(
        (vi_cap,),
        (),
        caption_avoid_boxes_ms=((8_000, 10_500, 920, 1_240),),
    )
    assert len(placed_cap) == 1
    assert placed_cap[0].position != "chest"
    assert dec_cap[0].action == "relocated"

    # Compact upper_left corner zone widened to 37% (400px on 1080p) for broadcast legibility.
    _, ul_box = _platform_compact_card_zone_boxes("reels")
    assert ul_box[0] == pytest.approx(0.045)
    assert ul_box[2] == pytest.approx(0.415)
    assert (ul_box[2] - ul_box[0]) == pytest.approx(0.370)

    # 3. Topical Sorani kickers replace generic 'خاڵی سەرەکی' on real podcast phrases.
    assert _derive_kurdish_insight_kicker(["جاران", "پێویست", "بوو"]) == "مێژوو"
    assert _derive_kurdish_insight_kicker(["دروستکەی", "کەتەکەش"]) == "داهێنان"
    assert _derive_kurdish_insight_kicker(["شۆڕشی", "مۆبایل"]) == "گۆڕانکاری"
    assert _derive_kurdish_insight_kicker(["کەسێکی", "گەورە"]) == "خاڵی سەرەکی"

    # 4. Quiet sub-threshold step (seam_peak <= _SEAM_CLICK_MIN_JUMP) reports 0.0 dB telemetry.
    sr = 48_000
    pcm = np.zeros(sr * 2, dtype=np.int16)
    small_jump = int(_SEAM_CLICK_MIN_JUMP * 0.25)
    pcm[sr] = small_jump
    db_quiet, def_quiet = measure_audio_seam_clicks_db(pcm, sr, (1_000,))
    assert db_quiet == 0.0 and def_quiet == ()

    # 5. NLE auto-load unions seam_cuts_ms WITH camera/split nle_jl_cut_offsets_ms boundaries!
    mp4 = tmp_path / "r09-mc.v8.mp4"
    mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    wjson = tmp_path / "r09-mc.words.json"
    wjson.write_text(
        json.dumps(
            {
                "clip_id": "r09-mc",
                "duration_ms": 30_000,
                "fps": 25.0,
                "width": 1080,
                "height": 1920,
                "seam_cuts_ms": [6_662, 13_417],
                "nle_jl_cut_offsets_ms": [
                    {"cut_ms": 4_100, "offset_ms": -500},
                    {"cut_ms": 6_020, "offset_ms": 600},
                    {"cut_ms": 24_500, "offset_ms": -300},
                    {"cut_ms": 26_500, "offset_ms": 360},
                ],
                "words": [{"w": "سڵاو", "start_ms": 0, "end_ms": 500, "conf": 0.99}],
            }
        ),
        encoding="utf-8",
    )
    model = _load_clip_nle_model(mp4)
    assert len(model.jl_cut_offsets_by_seg) == 4
    assert {off for _, off in model.jl_cut_offsets_by_seg} == {-500, 600, -300, 360}

    # 6. Bit 4 monitor allows complete 'لە <X> بۆ <Y>' arcs while rejecting bare 'لە' fragments.
    mon_path = (
        Path(__file__).resolve().parents[1]
        / ".agents"
        / "skills"
        / "hawedit-zarpodcast-stress-test"
        / "scripts"
        / "hawedit_stress_monitor.py"
    )
    if mon_path.is_file():
        import sys

        spec = importlib.util.spec_from_file_location("_stress_mon_r5", mon_path)
        assert spec is not None and spec.loader is not None
        mon_mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mon_mod
        try:
            spec.loader.exec_module(mon_mod)
            sample_words = [
                Word("کاتێک", 0, 400, 0.99),
                Word("شریتەکە", 420, 900, 0.99),
                Word("بە", 920, 1_100, 0.99),
                Word("مەقەست", 1_120, 1_600, 0.99),
                Word("دەبڕدرا.", 1_620, 2_200, 0.99),
            ]
            res_arc = mon_mod._check_bit_4_story_context_closure(
                "r06",
                sample_words,
                words_data={"hook_title_ckb": "لە بڕینی شریتەوە بۆ شۆڕشی مۆبایل!"},
            )
            assert res_arc.passed is True
            res_frag = mon_mod._check_bit_4_story_context_closure(
                "r06-bad",
                sample_words,
                words_data={"hook_title_ckb": "لە سەر ئەم بابەتە گرنگە"},
            )
            assert res_frag.passed is False
        finally:
            sys.modules.pop(spec.name, None)


def test_r6_limiter_min_duration_opener_referents_outer_flashes_and_clean_cards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6 catches (#491): -2.10 dB limiter, >=31.5s floor, referent cure, outer freeze, cards."""
    from hawedit.assembly import AssemblySpan
    from hawedit.editorial_camera import (
        CameraDecisionRecord,
        CameraPlanResult,
        PlannedCameraShot,
    )
    from hawedit.render import PRE_AAC_TRUE_PEAK_LIMITER
    from hawedit.sentences import Sentence
    from hawedit.story_context_graph import detect_discourse_cues
    from hawedit.v8.broll import _extract_clean_ckb_phrase, extract_kurdish_insight_callouts
    from hawedit.v8.compiler import (
        _detect_in_span_splice_flashes_ms,
        _merge_short_camera_shots,
    )
    from hawedit.v8.story_editor import (
        MultiCutStoryRecipe,
        WordSpan,
        _is_cold_open_weak_start,
        _snap_keep_spans_to_clause_bounds,
        trim_recipe_to_max_duration,
    )

    # 1. Pre-AAC limiter ceiling tightened to -2.10 dB for Ch-2 AAC transient headroom.
    assert "limit=-2.10dB" in PRE_AAC_TRUE_PEAK_LIMITER

    # 2. trim_recipe_to_max_duration respects >= min_duration_ms + 1_500 floor (never 28.9s!).
    clause = ["ئەمڕۆ", "چیرۆکێکی", "گرنگمان", "هەیە", "بۆ", "ئێوە."]
    long_words: list[Word] = []
    t_ms = 0
    for _ in range(18):  # 108 words * 400 ms = 43.2 s
        for tok in clause:
            long_words.append(Word(tok, t_ms, t_ms + 340, 0.99))
            t_ms += 400
    rec_over = MultiCutStoryRecipe(
        story_id="r04-floor",
        hook_title_ckb="چیرۆکێکی گرنگ",
        viral_score=0.9,
        rationale_ckb="گرنگ",
        keep_spans=(WordSpan(0, len(long_words) - 1, role="setup"),),
        drop_ranges=(),
        visual_cues=(),
    )
    trimmed = trim_recipe_to_max_duration(
        long_words, rec_over, max_duration_ms=34_000, min_duration_ms=30_000
    )
    kept_ms = sum(
        long_words[sp.end_word_idx].end_ms - long_words[sp.start_word_idx].start_ms
        for sp in trimmed.keep_spans
    )
    assert kept_ms >= 31_500

    # 3A. Opening unresolved-referent guard cures R6 r02 ('بەس ئەوەی...') & r08 ('لەو کاتە...').
    r02_toks = [
        "بەس",
        "ئەوەی",
        "کە",
        "لە",
        "چەند",
        "ساڵی",
        "ڕابردووایە",
        "سەیرە",
        "تۆ",
        "چاویلکەت",
        "لە",
        "چاوایە",
        "هەموو",
        "شتێک",
        "دەبینیت",
        "لە",
        "بەردەمت",
        "بە",
        "شێوەی",
        "زیرەک",
        "کار",
        "دەکات",
        "بۆ",
        "ژیانی",
        "ڕۆژانە",
        "زۆر",
        "سوودی",
        "هەیە.",
    ]
    r02_words = [Word(w, i * 400, i * 400 + 340, 0.99) for i, w in enumerate(r02_toks)]
    assert _is_cold_open_weak_start(r02_words, 0, 7, language="ckb") is True
    assert _is_cold_open_weak_start(r02_words, 1, 7, language="ckb") is True
    snapped_r02 = _snap_keep_spans_to_clause_bounds(
        r02_words, (WordSpan(0, len(r02_words) - 1, role="hook"),)
    )
    s0_r02 = snapped_r02[0].start_word_idx
    assert s0_r02 > 0 and r02_words[s0_r02].w == "تۆ"
    assert (
        detect_discourse_cues(
            " ".join(w.w for w in r02_words[s0_r02 : s0_r02 + 8]), dialect="ckb"
        ).leading_referent
        is None
    )

    r08_toks = [
        "لەو",
        "کاتە",
        "پێش",
        "هەموو",
        "کەسێکەوە",
        "بووم",
        "کە",
        "ئینتەرنێت",
        "هات",
        "ئێمە",
        "لە",
        "هەندێک",
        "سەنتەرا",
        "ئینتەرنێتمان",
        "وەردەگرت",
        "من",
        "دەچوومە",
        "سەنتەری",
        "یاریکردن",
        "کۆدی",
        "یاریەکانم",
        "دەفرۆشت",
        "بۆ",
        "هاوڕێکانم",
        "پارەی",
        "باشم",
        "پەیداکرد.",
    ]
    r08_words = [Word(w, i * 400, i * 400 + 340, 0.99) for i, w in enumerate(r08_toks)]
    assert _is_cold_open_weak_start(r08_words, 0, 6, language="ckb") is True
    snapped_r08 = _snap_keep_spans_to_clause_bounds(
        r08_words, (WordSpan(0, len(r08_words) - 1, role="hook"),)
    )
    s0_r08 = snapped_r08[0].start_word_idx
    assert s0_r08 > 0
    assert (
        detect_discourse_cues(
            " ".join(w.w for w in r08_words[s0_r08 : s0_r08 + 8]), dialect="ckb"
        ).leading_referent
        is None
    )

    # 3B. Outer head (cand-06 360ms) & outer tail (cand-01 174ms) studio cuts freeze cleanly,
    # and _merge_short_camera_shots refuses to merge across real in-source camera cuts.
    fake_proxy = tmp_path / "outer_proxy.mp4"
    fake_proxy.write_bytes(b"proxy-bytes-12345")
    monkeypatch.setattr("hawedit.v8.compiler._resolve_ffmpeg", lambda _p=None: Path("ffmpeg"))
    monkeypatch.setattr(
        "hawedit.v8.compiler._scan_gray_mad_cuts_ms",
        lambda *_a, **_k: (360, 4_800),
    )
    outer_spans = (
        AssemblySpan(
            0,
            10_000,
            15_000,
            5_000,
            (Sentence((Word("باس", 10_100, 14_800, 0.99),), True),),
        ),
    )
    stabilized = _detect_in_span_splice_flashes_ms(fake_proxy, outer_spans, fps=25.0)
    assert stabilized[0].video_head_freeze_ms == 360
    assert stabilized[0].video_tail_freeze_ms == 200

    sh_a = PlannedCameraShot(
        0, "cam_1", "t1", "closeup", 0, 360, "right", False, "initial", 0, 0, "t1", False, "open"
    )
    sh_b = PlannedCameraShot(
        1, "cam_2", "t2", "medium", 360, 3_000, "left", True, "straight", 0, 0, "t2", False, "cut"
    )
    dec_ab = tuple(
        CameraDecisionRecord(
            s.shot_index,
            s.start_ms,
            s.end_ms,
            s.camera_id,
            s.track_id,
            s.scale,
            s.cut_type,
            0,
            0,
            1.0,
            0.0,
            (),
            s.rationale,
        )
        for s in (sh_a, sh_b)
    )
    cam_plan = CameraPlanResult(
        3_000, (sh_a, sh_b), (sh_a, sh_b), dec_ab, (), 5.0, 5.0, 0, 0, 0, 0, 0, True, True
    )
    kept_split = _merge_short_camera_shots(cam_plan, min_shot_ms=1_000, source_shot_cuts_ms=(360,))
    assert len(kept_split.shots) == 2

    # 4. Raw mid-clause junk & stutter repeats are rejected; forbid_generic_kicker kills generic!
    junk_cases = [
        ["جیاتی", "ئەوەی", "پێویست", "کا"],
        ["بیکات", "چونکە", "حەساسە"],
        ["کەلیمانەم", "ئەنووسی", "ئەمنووسی"],
        ["ئا", "ڕێکوپێک", "نەکراون"],
        ["ئینگلیزی", "و", "ئەمریکیانە"],
    ]
    for toks in junk_cases:
        w_junk = [
            Word(t, 15_000 + i * 300, 15_000 + i * 300 + 250, 0.99) for i, t in enumerate(toks)
        ]
        assert _extract_clean_ckb_phrase(w_junk, 1) == [], toks

    clean_words = [
        Word("سەرەتا", 1_000, 1_400, 0.95),
        Word("بابەتی", 18_000, 18_450, 0.95),
        Word("زانستی", 18_480, 18_950, 0.95),
        Word("پێویستییەکی", 18_980, 19_550, 0.95),
        Word("گرینگە", 19_580, 20_100, 0.95),
    ]
    non_generic = extract_kurdish_insight_callouts(
        clean_words,
        duration_ms=34_000,
        max_cards=1,
        context_text="بۆچی ژیری دەستکرد بە زمانی کوردی گرنگە؟",
        forbid_generic_kicker=True,
    )
    assert len(non_generic) == 1
    assert not non_generic[0].text_ckb.startswith("خاڵی سەرەکی |")
    assert non_generic[0].text_ckb.startswith(("هۆکاری سەرەکی |", "گۆڕانکاری |", "تێبینی گرنگ |"))


def test_bh_cross_track_language_contract_render_eof_and_coverage_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cross-track integration: episode->story_editor language=, render source-EOF cap, coverage."""
    import inspect
    import types

    import hawedit.ingest as ingest_mod
    import hawedit.render as render_mod
    from hawedit.assembly import AssemblySpan
    from hawedit.captions import parse_ass_colour
    from hawedit.reframe import _load_yunet_detector
    from hawedit.render import Encoder, RenderError, render_clip
    from hawedit.sentences import Sentence
    from hawedit.v8 import episode as ep_mod
    from hawedit.v8 import story_editor as se_mod
    from hawedit.v8.story_editor import MultiCutStoryRecipe, WordSpan

    # 1. Track 4 (_call_with_optional_language) x Track 2 (story_editor language= params).
    for fn_name, real_fn in ep_mod._REAL_STORY_EDITOR_FNS.items():
        assert "language" in inspect.signature(real_fn).parameters, fn_name

    seen_calls: list[tuple[str, Any]] = []

    def _stub_no_lang(a: int, b: int = 0) -> str:
        seen_calls.append(("no_lang", (a, b)))
        return "no_lang"

    def _stub_kwargs(a: int, **kw: Any) -> str:
        seen_calls.append(("kwargs", kw))
        return "kwargs"

    def _stub_explicit(a: int, *, language: str = "ckb", **kw: Any) -> str:
        seen_calls.append(("explicit", (language, kw)))
        return "explicit"

    real_compile = ep_mod._REAL_STORY_EDITOR_FNS["compile_story_to_assembly_spans"]
    assert (
        ep_mod._call_with_optional_language(
            _stub_no_lang, 1, language="en", real_fn=real_compile, b=2
        )
        == "no_lang"
    )
    assert (
        ep_mod._call_with_optional_language(
            _stub_kwargs, 1, language="en", real_fn=real_compile, b=2
        )
        == "kwargs"
    )
    assert (
        ep_mod._call_with_optional_language(
            _stub_explicit, 1, language="ar", real_fn=real_compile, b=2
        )
        == "explicit"
    )
    assert seen_calls == [
        ("no_lang", (1, 2)),
        ("kwargs", {"b": 2, "language": "en"}),
        ("explicit", ("ar", {"b": 2})),
    ]

    # Real compile_story_to_assembly_spans through _call_with_optional_language preserves EN payoff.
    en_tokens = [
        "Today",
        "we",
        "discuss",
        "how",
        "AI",
        "works.",
        "Many",
        "engineers",
        "use",
        "it",
        "daily.",
        "The",
        "real",
        "secret",
        "is",
        "testing",
        "every",
        "single",
        "edge",
        "case",
    ]
    en_words: list[Word] = []
    cur_t = 0
    for idx_w, tok in enumerate(en_tokens):
        if idx_w in (6, 11):
            cur_t += 1_200
        en_words.append(Word(tok, cur_t, cur_t + 300, 0.99))
        cur_t += 320
    en_recipe = MultiCutStoryRecipe(
        story_id="en-xtrack",
        hook_title_ckb="The real secret of testing",
        keep_spans=(WordSpan(0, len(en_words) - 1, "payoff"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="Complete English closing payoff",
        viral_score=8.5,
        cold_open_span=None,
    )
    compiled_en = ep_mod._call_with_optional_language(
        se_mod.compile_story_to_assembly_spans,
        en_words,
        en_recipe,
        language="en",
        real_fn=real_compile,
    )
    kept_en_tokens = [w.w for w in compiled_en.remapped_words]
    assert kept_en_tokens[-1] == "case" and len(kept_en_tokens) == len(en_tokens)

    # 2. Render source-EOF video-duration cap (both single-span and assembly_spans) + fail-stop.
    src_mp4 = tmp_path / "eof_src.mp4"
    src_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    ass_path = tmp_path / "eof.ass"
    ass_path.write_text("[Script Info]\n", encoding="utf-8")
    ov_mov = tmp_path / "eof_ov.mov"
    ov_mov.write_bytes(b"fake-ov")
    src_sha = hashlib.sha256(src_mp4.read_bytes()).hexdigest()
    eof_clip = _make_stub_clip(
        "eof-single",
        src_sha,
        (Word("سڵاو", 0, 2_000, 0.99), Word("کوردستان.", 2_100, 4_162, 0.99)),
    )

    def _fake_encode(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[Any]:
        if "-version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="ffmpeg version 8.1.1\n", stderr="")
        if "-buildconf" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="--enable-libass --enable-libharfbuzz\n", stderr=""
            )
        Path(cmd[-1]).write_bytes(b"\x00\x00\x00\x18ftypmp42out")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    out_video_dur_s = "4.120000"

    def _fake_probe_stream(
        path: Path, entry: str, _ffmpeg: Path | None = None, *, video_only: bool = False
    ) -> str:
        if entry == "format=duration":
            return "4.162000"
        if entry == "stream=duration" and video_only:
            return "4.120000" if path == src_mp4 else out_video_dur_s
        return "25/1"

    monkeypatch.setattr(render_mod, "assert_rtl_stack", lambda *_a, **_kw: None)
    monkeypatch.setattr(render_mod, "linked_libraries", lambda *_a, **_kw: frozenset())
    monkeypatch.setattr(render_mod, "encoder_available", lambda *_a, **_kw: True)
    monkeypatch.setattr(render_mod, "frame_duration_ms", lambda *_a, **_kw: 40)
    monkeypatch.setattr(ingest_mod, "probe_stream", _fake_probe_stream)
    monkeypatch.setattr(render_mod, "probe_stream", _fake_probe_stream)
    monkeypatch.setattr("hawedit.render.subprocess.run", _fake_encode)

    # Single-span clip reaching source EOF (4120ms video vs 4162ms container) succeeds.
    render_clip(
        eof_clip,
        src_mp4,
        ass_path,
        FONTS_DIR,
        tmp_path / "eof_single_out.mp4",
        1920,
        1080,
        encoder=Encoder.X264,
        ffmpeg=Path("ffmpeg"),
        fps=25.0,
        deliverable=False,
        for_review=True,
        subtitle_overlay_path=ov_mov,
        hwdecode="off",
    )

    # Multi-span assembly_spans reaching source EOF also computes eof_shortfall cleanly.
    spans_eof = (
        AssemblySpan(0, 0, 2_000, 2_000, (Sentence((Word("سڵاو", 0, 1_900, 0.99),), True),)),
        AssemblySpan(
            1, 2_000, 4_162, 2_162, (Sentence((Word("کوردستان.", 2_100, 4_100, 0.99),), True),)
        ),
    )
    render_clip(
        eof_clip,
        src_mp4,
        ass_path,
        FONTS_DIR,
        tmp_path / "eof_multi_out.mp4",
        1920,
        1080,
        encoder=Encoder.X264,
        ffmpeg=Path("ffmpeg"),
        fps=25.0,
        deliverable=False,
        for_review=True,
        subtitle_overlay_path=ov_mov,
        assembly_spans=spans_eof,
        hwdecode="off",
    )

    # Real truncation below source-EOF-adjusted video duration (3900ms < 4120-40) still fails-stop!
    out_video_dur_s = "3.900000"
    with pytest.raises(RenderError, match="encoded video stream is 3900 ms, shorter than"):
        render_clip(
            eof_clip,
            src_mp4,
            ass_path,
            FONTS_DIR,
            tmp_path / "eof_trunc_out.mp4",
            1920,
            1080,
            encoder=Encoder.X264,
            ffmpeg=Path("ffmpeg"),
            fps=25.0,
            deliverable=False,
            for_review=True,
            subtitle_overlay_path=ov_mov,
            hwdecode="off",
        )

    # 3. CPU-only coverage guards for TARGET_COVERAGE_MODULES (captions.py & reframe.py).
    assert parse_ass_colour("&H123") == (255, 255, 255)
    assert parse_ass_colour("&H00112233") == (0x33, 0x22, 0x11)
    fake_onnx = tmp_path / "fake_yunet.onnx"
    fake_onnx.write_bytes(b"onnx")
    sentinel_det = object()
    fake_cv2 = types.SimpleNamespace(
        FaceDetectorYN=types.SimpleNamespace(create=lambda *_a, **_kw: sentinel_det)
    )
    assert _load_yunet_detector(fake_cv2, "yunet", fake_onnx) is sentinel_det
