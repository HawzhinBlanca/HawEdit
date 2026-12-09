"""Wave-2 end-to-end integration tests for HawEdit 9.8 craft tracks (Tracks A-D wired)."""

from __future__ import annotations

import hashlib
import json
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
    """render.py emits -1.35 dB limiter, alphamerge (no geq), lut3d, and fail-stop hwdecode."""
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

    # 2. Full render_clip filtergraph verification (captured command): -1.35dB, alphamerge, lut3d,
    #    cropped .band.json overlay=0:1240, and strict fail-stop hwdecode='cuda'.
    src_mp4 = tmp_path / "source.mp4"
    src_mp4.write_bytes(b"fake-source")
    ass_path = tmp_path / "sub.ass"
    ass_path.write_text("[Script Info]\n", encoding="utf-8")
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
    assert "alimiter=limit=-1.35dB" in fc_str
    assert "alimiter=limit=-1.0dB" not in fc_str
    assert "alphamerge" in fc_str
    assert "geq=" not in fc_str
    assert "brand_look.cube" in fc_str
    assert "broll_match.cube" in fc_str
    assert "overlay=0:1240:" in fc_str

    # Explicit hwdecode="cuda" raises strict RenderError when unsupported (zero silent fallback).
    monkeypatch.setattr(
        "hawedit.v8.episode_proxy.probe_cuda_hwdecode_supported",
        lambda _ff, _codec: False,
    )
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
    slice_calls: list[tuple[tuple[int, int], ...]] = []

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
    assert slice_calls == [((0, 1_000), (1_500, 2_500))]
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
