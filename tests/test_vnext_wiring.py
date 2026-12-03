"""Wave-2 integration wiring tests for HawEdit vNext (Ballium Specification)."""

from __future__ import annotations

import json
import math
import struct
import wave
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from hawedit.editorial import EditorialPlan, verify_editorial_plan, verify_otio_roundtrip
from hawedit.editorial_camera import ContemporaneousReaction
from hawedit.silence import SilencePlan, plan_silence_tightening
from hawedit.transcripts import Word
from hawedit.v8.__main__ import (
    build_episode_parser,
    build_otio_export_parser,
    build_parser,
    main,
)
from hawedit.v8.asd import ActiveSpeakerScore, FaceDetectionFrame
from hawedit.v8.compiler import (
    LockedCropWindow,
    SubtitleArtifact,
    SubtitleEngine,
    V8CompileConfig,
    V8CompileError,
    V8CompileResult,
    _absorb_crop_micro_slivers,
    _plan_semi_markov_camera_for_clip,
    _project_crops_to_intervals,
    _snap_silence_plan_with_cut_picker,
    _snap_sub_intervals_with_cut_picker,
    _unproject_crops_from_intervals,
    compile_v8_clip,
    export_v8_editorial_artifacts,
)
from hawedit.v8.episode import (
    V8EpisodeConfig,
    V8EpisodeError,
    _build_compile_config,
    compile_v8_episode,
)
from hawedit.v8.schema import (
    CameraMove,
    CaptionBeat,
    CritiqueVerdict,
    CutRegion,
    DirectorScript,
    VisualInterrupt,
    WordRepair,
)
from hawedit.v8.story_editor import (
    MeaningVerificationResult,
    MultiCutStoryRecipe,
    WordSpan,
    compile_story_to_assembly_spans,
)
from hawedit.visual_saliency import LandmarkReactionSpan
from test_web import _handle_request


def _sample_words() -> tuple[Word, ...]:
    return (
        Word("ئەزانی", 200, 700, 0.96),
        Word("مۆدەی", 900, 1_400, 0.72),
        Word("لە", 2_000, 2_300, 0.98),
        Word("ناو", 2_400, 2_750, 0.97),
        Word("ماڵ", 2_850, 3_300, 0.99),
        Word("کوردییەکەیان.", 5_000, 5_900, 0.95),
    )


def _sample_script(clip_id: str = "wire-clip-01") -> DirectorScript:
    return DirectorScript(
        clip_id=clip_id,
        hook_title_ckb="ئەزانی مۆدێلی کوردی چۆنە؟",
        word_repairs=(
            WordRepair(
                word_index=1,
                original="مۆدەی",
                repaired="مۆدێل",
                reason="Audio clearly pronounces loanword",
            ),
        ),
        cuts=(
            CutRegion(
                start_ms=1_450,
                end_ms=1_950,
                kind="silence",
                reason="Trim 500 ms silence gap",
            ),
        ),
        camera_moves=(
            CameraMove(
                start_ms=4_000,
                end_ms=6_000,
                kind="slow_push",
                scale_start=1.00,
                scale_end=1.08,
                reason="Build emphasis into payoff",
            ),
        ),
        caption_beats=(
            CaptionBeat(word_indices=(0, 1), power_word_index=1, accent_color="#B8FF2E"),
            CaptionBeat(word_indices=(2, 3, 4)),
            CaptionBeat(word_indices=(5,), power_word_index=5),
        ),
        visual_interrupts=(
            VisualInterrupt(
                start_ms=5_000,
                end_ms=6_800,
                text_ckb="داهاتووی زیرەکی دەستکرد",
                position="top",
            ),
        ),
        cold_open_span_ms=(5_000, 5_900),
    )


class _StubDirector:
    def __init__(self, script: DirectorScript) -> None:
        self._script = script

    def direct_clip(
        self,
        *,
        source_mp4: Path,
        clip_in_ms: int,
        clip_out_ms: int,
        clip_id: str,
        words: Sequence[Word],
        shot_cuts_ms: Sequence[int] = (),
        jump_cuts_ms: Sequence[int] = (),
    ) -> DirectorScript:
        _ = (source_mp4, clip_in_ms, clip_out_ms, clip_id, words, shot_cuts_ms, jump_cuts_ms)
        return self._script

    def critique_clip(
        self, *, rendered_mp4: Path, script: DirectorScript, words: Sequence[Word]
    ) -> CritiqueVerdict:
        _ = (rendered_mp4, script, words)
        return CritiqueVerdict(approved=True, score=9.5)


class _StubSubtitles:
    def render_subtitles(
        self,
        *,
        words: Sequence[Word],
        script: DirectorScript,
        clip_duration_ms: int,
        out_dir: Path,
        engine: SubtitleEngine,
    ) -> SubtitleArtifact:
        _ = (words, clip_duration_ms)
        ass_path = out_dir / f"{script.clip_id}.v8.ass"
        ass_path.write_text("[Script Info]\nTitle: Stub\n", encoding="utf-8")
        return SubtitleArtifact(engine=engine, ass_path=ass_path, chunk_count=3)


class _StubTracker:
    def __init__(self, crops: Sequence[LockedCropWindow]) -> None:
        self._crops = tuple(crops)

    def plan_locked_crops(
        self,
        *,
        source_mp4: Path,
        clip_in_ms: int,
        clip_out_ms: int,
        shot_cuts_ms: Sequence[int] = (),
    ) -> tuple[LockedCropWindow, ...]:
        _ = (source_mp4, clip_in_ms, clip_out_ms, shot_cuts_ms)
        return self._crops


class _StubRenderer:
    def __init__(self) -> None:
        self.last_locked_crops: tuple[LockedCropWindow, ...] = ()
        self.last_config: V8CompileConfig | None = None

    def render_clip_media(
        self,
        *,
        source_mp4: Path,
        clip_in_ms: int,
        clip_out_ms: int,
        script: DirectorScript,
        words: Sequence[Word],
        camera_filter: str,
        camera_jump_cuts_ms: tuple[int, ...],
        subtitles: SubtitleArtifact,
        locked_crops: tuple[LockedCropWindow, ...],
        output_mp4: Path,
        config: V8CompileConfig,
    ) -> Path:
        _ = (
            source_mp4,
            clip_in_ms,
            clip_out_ms,
            script,
            words,
            camera_filter,
            camera_jump_cuts_ms,
            subtitles,
        )
        self.last_locked_crops = locked_crops
        self.last_config = config
        output_mp4.write_bytes(b"ftypmp42-stub-rendered-mp4")
        return output_mp4


def _write_test_wav(path: Path, samples: Sequence[int], sample_rate: int = 16_000) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))


# ---------------------------------------------------------------------------
# 1. Single-clip, episode & otio-export CLI parser flags
# ---------------------------------------------------------------------------


def test_single_and_episode_parsers_preserve_defaults_and_parse_vnext_flags() -> None:
    single_default = build_parser().parse_args(
        ["in.mp4", "--transcript", "t.json", "--sentences", "0", "--out-dir", "out"]
    )
    assert single_default.cut_picker_mode == "stock"
    assert single_default.camera_planner == "locked"
    assert single_default.export_otio is False
    assert single_default.platform_profile == "reels"

    single_vnext = build_parser().parse_args(
        [
            "in.mp4",
            "--transcript",
            "t.json",
            "--sentences",
            "0",
            "--out-dir",
            "out",
            "--cut-picker-mode",
            "guarded",
            "--camera-planner",
            "semi-markov",
            "--export-otio",
            "--platform-profile",
            "tiktok",
        ]
    )
    assert single_vnext.cut_picker_mode == "guarded"
    assert single_vnext.camera_planner == "semi-markov"
    assert single_vnext.export_otio is True
    assert single_vnext.platform_profile == "tiktok"

    ep_default = build_episode_parser().parse_args(["ep.mp4", "--out-dir", "out"])
    assert ep_default.cut_picker_mode == "stock"
    assert ep_default.camera_planner == "locked"
    assert ep_default.export_otio is False
    assert ep_default.platform_profile == "reels"

    ep_vnext = build_episode_parser().parse_args(
        [
            "ep.mp4",
            "--out-dir",
            "out",
            "--cut-picker-mode",
            "unrestricted",
            "--camera-planner",
            "semi-markov",
            "--export-otio",
            "--platform-profile",
            "shorts",
        ]
    )
    assert ep_vnext.cut_picker_mode == "unrestricted"
    assert ep_vnext.camera_planner == "semi-markov"
    assert ep_vnext.export_otio is True
    assert ep_vnext.platform_profile == "shorts"

    otio_args = build_otio_export_parser().parse_args(
        [
            "clip.director.json",
            "--source-mp4",
            "src.mp4",
            "--out-otio",
            "custom.otio",
            "--out-plan",
            "custom.plan.json",
        ]
    )
    assert otio_args.target == Path("clip.director.json")
    assert otio_args.source_mp4 == Path("src.mp4")
    assert otio_args.out_otio == Path("custom.otio")
    assert otio_args.out_plan == Path("custom.plan.json")

    with pytest.raises(SystemExit) as exc_info:
        build_parser().parse_args(
            [
                "in.mp4",
                "--transcript",
                "t.json",
                "--sentences",
                "0",
                "--out-dir",
                "out",
                "--cut-picker-mode",
                "bogus",
            ]
        )
    assert exc_info.value.code == 2


# ---------------------------------------------------------------------------
# 2. Strict fail-stop config validation & V8EpisodeConfig forwarding
# ---------------------------------------------------------------------------


def test_compile_and_episode_config_fail_fast_validation() -> None:
    cfg = V8CompileConfig()
    assert cfg.cut_picker_mode == "stock"
    assert cfg.camera_planner == "locked"
    assert cfg.export_otio is False
    assert cfg.editorial_plan_out is None
    assert cfg.platform_profile == "reels"

    with pytest.raises(V8CompileError, match="cut_picker_mode"):
        V8CompileConfig(cut_picker_mode="invalid")  # type: ignore[arg-type]
    with pytest.raises(V8CompileError, match="camera_planner"):
        V8CompileConfig(camera_planner="viterbi")  # type: ignore[arg-type]
    with pytest.raises(V8CompileError, match="export_otio"):
        V8CompileConfig(export_otio=1)  # type: ignore[arg-type]
    with pytest.raises(V8CompileError, match="editorial_plan_out"):
        V8CompileConfig(editorial_plan_out="not_a_path")  # type: ignore[arg-type]
    with pytest.raises(V8CompileError, match="platform_profile"):
        V8CompileConfig(platform_profile="vimeo")  # type: ignore[arg-type]

    ep_default = V8EpisodeConfig()
    assert ep_default.cut_picker_mode == "stock"
    assert ep_default.camera_planner == "locked"
    assert ep_default.export_otio is False
    assert ep_default.platform_profile == "reels"
    d = ep_default.to_dict()
    assert d["cut_picker_mode"] == "stock"
    assert d["camera_planner"] == "locked"
    assert d["export_otio"] is False
    assert d["platform_profile"] == "reels"

    with pytest.raises(V8EpisodeError, match="cut_picker_mode"):
        V8EpisodeConfig(cut_picker_mode="bad")  # type: ignore[arg-type]
    with pytest.raises(V8EpisodeError, match="camera_planner"):
        V8EpisodeConfig(camera_planner="bad")  # type: ignore[arg-type]
    with pytest.raises(V8EpisodeError, match="export_otio"):
        V8EpisodeConfig(export_otio="yes")  # type: ignore[arg-type]
    with pytest.raises(V8EpisodeError, match="platform_profile"):
        V8EpisodeConfig(platform_profile="bad")  # type: ignore[arg-type]


def test_episode_config_forwards_all_vnext_fields_to_compile_config_and_story_compiler(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ep_cfg = V8EpisodeConfig(
        director="local-omni",
        story_mode="semantic-multicut",
        max_clips=1,
        min_duration_ms=4_000,
        max_duration_ms=12_000,
        overgenerate_candidates=False,
        enable_local_vlm=False,
        cut_picker_mode="guarded",
        camera_planner="semi-markov",
        export_otio=True,
        platform_profile="shorts",
    )
    ccfg = _build_compile_config(ep_cfg)
    assert ccfg.cut_picker_mode == "guarded"
    assert ccfg.camera_planner == "semi-markov"
    assert ccfg.export_otio is True
    assert ccfg.platform_profile == "shorts"

    # Verify compile_v8_episode forwards cut_picker_mode into compile_story_to_assembly_spans
    # and forwards all 4 options in V8CompileConfig to clip_compiler.
    import hawedit.v8.episode as ep_mod

    src = tmp_path / "ep.mp4"
    src.write_bytes(b"ftypmp42-episode-source")
    words = _sample_words()
    tr_path = tmp_path / "ep.words.json"
    tr_path.write_text(
        json.dumps(
            {
                "words": [
                    {"w": w.w, "start_ms": w.start_ms, "end_ms": w.end_ms, "conf": w.conf}
                    for w in words
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    wav_path = tmp_path / "ep.wav"
    _write_test_wav(wav_path, [0] * (16_000 * 7))

    recipe = MultiCutStoryRecipe(
        story_id="story-wire-1",
        hook_title_ckb="ئەزانی مۆدێلی کوردی چۆنە؟",
        keep_spans=(WordSpan(start_word_idx=0, end_word_idx=5, role="hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="Complete story",
        viral_score=8.9,
    )

    seen_cut_modes: list[str] = []

    def _spy_compile_story(*args: Any, **kwargs: Any) -> Any:
        seen_cut_modes.append(str(kwargs.get("cut_picker_mode")))
        return compile_story_to_assembly_spans(*args, **kwargs)

    seen_compile_cfgs: list[V8CompileConfig] = []

    def _fake_clip_compiler(**kwargs: Any) -> V8CompileResult:
        cfg_passed: V8CompileConfig = kwargs["config"]
        seen_compile_cfgs.append(cfg_passed)
        out_dir = Path(kwargs["out_dir"])
        cid = str(kwargs["clip_id"])
        return compile_v8_clip(
            source_mp4=src,
            clip_id=cid,
            clip_in_ms=0,
            clip_out_ms=10_000,
            words=words,
            out_dir=out_dir,
            config=V8CompileConfig(
                director_backend="offline",
                enable_asd=True,
                enable_critique=False,
                enable_grill=False,
                enable_local_vlm=False,
                cut_picker_mode=cfg_passed.cut_picker_mode,
                camera_planner=cfg_passed.camera_planner,
                export_otio=cfg_passed.export_otio,
                platform_profile=cfg_passed.platform_profile,
            ),
            director=_StubDirector(_sample_script(cid)),
            subtitle_renderer=_StubSubtitles(),
            speaker_tracker=_StubTracker(
                [LockedCropWindow(0, 10_000, 960, 420, 220, active_track_id=1)]
            ),
            clip_renderer=_StubRenderer(),
        )

    def _fake_cover(mp4: Path, out_png: Path, at_s: float) -> Path:
        _ = (mp4, at_s)
        out_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
        return out_png

    monkeypatch.setattr(ep_mod, "probe_duration_ms", lambda *_a, **_kw: 10_000)
    monkeypatch.setattr(ep_mod, "compile_story_to_assembly_spans", _spy_compile_story)
    monkeypatch.setattr(ep_mod, "refine_story_pruning", lambda _w, r, **_kw: r)
    monkeypatch.setattr(
        ep_mod,
        "verify_story_meaning_preservation",
        lambda _w, r, **_kw: (
            r,
            MeaningVerificationResult(
                approved=True,
                restored_drop_indices=(),
                reason_ckb="ok",
                model_id="stub",
            ),
        ),
    )

    ep_result = compile_v8_episode(
        source=src,
        out_dir=tmp_path / "ep_out",
        transcript_path=tr_path,
        audio_wav_path=wav_path,
        config=ep_cfg,
        story_recipes=(recipe,),
        clip_compiler=_fake_clip_compiler,
        cover_extractor=_fake_cover,
    )
    assert seen_cut_modes == ["guarded"]
    assert len(seen_compile_cfgs) == 1
    assert seen_compile_cfgs[0].cut_picker_mode == "guarded"
    assert seen_compile_cfgs[0].camera_planner == "semi-markov"
    assert seen_compile_cfgs[0].export_otio is True
    assert seen_compile_cfgs[0].platform_profile == "shorts"
    # Verify episode preserved vNext OTIO 0.18.1 metadata on disk.
    otio_doc = json.loads(ep_result.clips[0].delivery_pack.otio_path.read_text(encoding="utf-8"))
    assert otio_doc["OTIO_SCHEMA"] == "Timeline.1"
    assert otio_doc["metadata"]["hawedit"]["otio_target_version"] == "0.18.1"
    assert otio_doc["metadata"]["hawedit"]["target_profile"]["platform"] == "shorts"


# ---------------------------------------------------------------------------
# 3. Compiler opt-in export_otio, editorial_plan_out & cut_picker_mode
# ---------------------------------------------------------------------------


def test_compile_v8_clip_opt_in_editorial_plan_and_otio_export(tmp_path: Path) -> None:
    src = tmp_path / "src.mp4"
    src.write_bytes(b"ftypmp42-vnext-wire-source")
    words = _sample_words()

    # Default behavior: neither editorial_plan nor otio written.
    out_default = tmp_path / "default_out"
    res_default = compile_v8_clip(
        source_mp4=src,
        clip_id="wire-def-01",
        clip_in_ms=0,
        clip_out_ms=10_000,
        words=words,
        out_dir=out_default,
        config=V8CompileConfig(
            enable_asd=False, enable_critique=False, enable_grill=False, enable_local_vlm=False
        ),
        director=_StubDirector(_sample_script("wire-def-01")),
        subtitle_renderer=_StubSubtitles(),
        clip_renderer=_StubRenderer(),
    )
    assert res_default.editorial_plan_path is None
    assert res_default.otio_path is None
    assert not (out_default / "wire-def-01.editorial_plan.json").exists()
    assert not (out_default / "wire-def-01.v8.otio").exists()

    # Opt-in export_otio + custom editorial_plan_out + platform_profile="tiktok".
    out_vnext = tmp_path / "vnext_out"
    custom_plan = tmp_path / "plans" / "signed_plan.json"
    res_vnext = compile_v8_clip(
        source_mp4=src,
        clip_id="wire-otio-01",
        clip_in_ms=0,
        clip_out_ms=10_000,
        words=words,
        out_dir=out_vnext,
        config=V8CompileConfig(
            enable_asd=False,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
            export_otio=True,
            editorial_plan_out=custom_plan,
            platform_profile="tiktok",
        ),
        director=_StubDirector(_sample_script("wire-otio-01")),
        subtitle_renderer=_StubSubtitles(),
        clip_renderer=_StubRenderer(),
    )
    assert res_vnext.editorial_plan_path == custom_plan
    assert res_vnext.otio_path == out_vnext / "wire-otio-01.v8.otio"
    assert custom_plan.is_file()
    assert res_vnext.otio_path.is_file()

    loaded_plan = EditorialPlan.from_json(custom_plan.read_text(encoding="utf-8"))
    assert loaded_plan.signature == f"sha256:{loaded_plan.plan_digest()}"
    assert loaded_plan.target_profile["platform"] == "tiktok"
    assert verify_editorial_plan(loaded_plan).passed is True
    rt = verify_otio_roundtrip(loaded_plan, res_vnext.otio_path, raise_on_failure=True)
    assert rt.passed is True
    assert rt.source_hashes_preserved is True


def test_snap_sub_intervals_with_cut_picker_preserves_stock_and_guards_cuts(
    tmp_path: Path,
) -> None:
    sr = 16_000
    # 2.0 s waveform with speech in [0.1, 0.5] and [1.4, 1.8] and a low-RMS valley near 0.9 s.
    samples: list[int] = []
    for n in range(sr * 2):
        t = n / float(sr)
        if 0.1 <= t <= 0.5 or 1.4 <= t <= 1.8:
            amp = 12_000.0
        elif 0.85 <= t <= 1.05:
            amp = 120.0
        else:
            amp = 2_500.0
        samples.append(int(round(amp * math.sin(2.0 * math.pi * 220.0 * t))))
    wav_path = tmp_path / "cut_test.wav"
    _write_test_wav(wav_path, samples, sample_rate=sr)

    words = (
        Word("یەکەم", 100, 500, 0.99),
        Word("دووەم", 1_400, 1_800, 0.99),
    )
    intervals = ((0, 750), (1_150, 2_000))
    assert (
        _snap_sub_intervals_with_cut_picker(
            intervals,
            words,
            wav_path,
            sp_offset_ms=0,
            sp_duration_ms=2_000,
            cut_picker_mode="stock",
        )
        == intervals
    )
    guarded = _snap_sub_intervals_with_cut_picker(
        intervals,
        words,
        wav_path,
        sp_offset_ms=0,
        sp_duration_ms=2_000,
        cut_picker_mode="guarded",
    )
    # Guarded snapping stays strictly outside spoken words [100, 500] and [1400, 1800].
    assert guarded[0][0] == 0
    assert 500 <= guarded[0][1] <= 1_150
    assert guarded[0][1] <= guarded[1][0] <= 1_400
    assert guarded[1][1] == 2_000


# ---------------------------------------------------------------------------
# 4. Opt-in camera_planner="semi-markov" & strict fail-stop on bad reactions
# ---------------------------------------------------------------------------


def test_semi_markov_camera_planner_logs_counterfactuals_and_refuses_invalid_reactions(
    tmp_path: Path,
) -> None:
    src = tmp_path / "cam_src.mp4"
    src.write_bytes(b"ftypmp42-camera-src")
    words = _sample_words()
    crops = (
        LockedCropWindow(0, 5_000, 500, 420, 240, active_track_id=1),
        LockedCropWindow(5_000, 10_000, 1_420, 420, 240, active_track_id=2),
    )
    renderer = _StubRenderer()
    out_dir = tmp_path / "cam_out"

    res = compile_v8_clip(
        source_mp4=src,
        clip_id="wire-cam-01",
        clip_in_ms=0,
        clip_out_ms=10_000,
        words=words,
        out_dir=out_dir,
        config=V8CompileConfig(
            enable_asd=True,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
            camera_planner="semi-markov",
        ),
        director=_StubDirector(_sample_script("wire-cam-01")),
        subtitle_renderer=_StubSubtitles(),
        speaker_tracker=_StubTracker(crops),
        clip_renderer=renderer,
    )
    cam_log_path = out_dir / "wire-cam-01.camera_plan.json"
    assert cam_log_path.is_file()
    cam_doc = json.loads(cam_log_path.read_text(encoding="utf-8"))
    assert cam_doc["duration_ms"] == 10_000
    assert len(cam_doc["shots"]) >= 1
    assert len(cam_doc["decision_log"]) == len(cam_doc["shots"])
    assert res.locked_crops == renderer.last_locked_crops
    assert res.locked_crops[0].start_ms == 0
    assert res.locked_crops[-1].end_ms == 10_000

    # Strict fail-stop when camera_planner="semi-markov" has zero camera evidence.
    with pytest.raises(V8CompileError, match="Semi-Markov camera planning failed"):
        compile_v8_clip(
            source_mp4=src,
            clip_id="wire-cam-fail",
            clip_in_ms=0,
            clip_out_ms=10_000,
            words=words,
            out_dir=tmp_path / "cam_fail",
            config=V8CompileConfig(
                enable_asd=False,
                enable_critique=False,
                enable_grill=False,
                enable_local_vlm=False,
                camera_planner="semi-markov",
            ),
            director=_StubDirector(_sample_script("wire-cam-fail")),
            subtitle_renderer=_StubSubtitles(),
            clip_renderer=_StubRenderer(),
        )

    # Multi-track simultaneous detections + valid contemporaneous reaction succeeds,
    # whereas shifted non-contemporaneous reaction strictly fail-stops!
    detections = tuple(
        d
        for t in range(0, 10_000, 500)
        for d in (
            FaceDetectionFrame(at_ms=t, track_id=1, cx=500.0, cy=420.0, w=200.0, h=240.0),
            FaceDetectionFrame(at_ms=t, track_id=2, cx=1_420.0, cy=420.0, w=200.0, h=240.0),
        )
    )
    scores = tuple(
        ActiveSpeakerScore(
            at_ms=t,
            track_id=1 if t < 5_000 else 2,
            score=0.92,
            is_speaking=True,
            backend="mouth_av_corr",
        )
        for t in range(0, 10_000, 500)
    )
    valid_rx = ContemporaneousReaction(
        start_ms=2_500,
        end_ms=4_000,
        source_start_ms=2_500,
        source_end_ms=4_000,
        listener_track_id="track_2",
        energy=0.9,
        kind="smile_reaction",
    )
    plan_ok, planned_crops = _plan_semi_markov_camera_for_clip(
        duration_ms=10_000,
        locked_crops=crops,
        detections=detections,
        scores=scores,
        explicit_reactions=(valid_rx,),
    )
    assert plan_ok.reaction_coverage_ms > 0
    assert any(dec.feasible_alternatives for dec in plan_ok.decision_log)
    assert planned_crops[0].start_ms == 0 and planned_crops[-1].end_ms == 10_000

    fabricated_rx = ContemporaneousReaction(
        start_ms=2_500,
        end_ms=4_000,
        source_start_ms=7_500,
        source_end_ms=9_000,
        listener_track_id="track_2",
        energy=0.9,
        kind="smile_reaction",
    )
    with pytest.raises(V8CompileError, match="non-contemporaneous reaction refused"):
        _plan_semi_markov_camera_for_clip(
            duration_ms=10_000,
            locked_crops=crops,
            detections=detections,
            scores=scores,
            explicit_reactions=(fabricated_rx,),
        )


# ---------------------------------------------------------------------------
# 5. CLI subcommand `python -m hawedit.v8 otio-export` & D-119 stdout discipline
# ---------------------------------------------------------------------------


def test_cli_otio_export_end_to_end_and_d119_stdout_discipline(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    src = tmp_path / "episode_src.mp4"
    src.write_bytes(b"ftypmp42-otio-cli-source-media")
    out_dir = tmp_path / "clip_out"
    res = compile_v8_clip(
        source_mp4=src,
        clip_id="cli-otio-01",
        clip_in_ms=0,
        clip_out_ms=10_000,
        words=_sample_words(),
        out_dir=out_dir,
        config=V8CompileConfig(
            enable_asd=False,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
            platform_profile="reels",
        ),
        director=_StubDirector(_sample_script("cli-otio-01")),
        subtitle_renderer=_StubSubtitles(),
        clip_renderer=_StubRenderer(),
    )

    # 1. Invoke via .v8.mp4 target using default sibling output paths.
    rc = main(["otio-export", str(res.output_mp4)])
    assert rc == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["clip_id"] == "cli-otio-01"
    assert payload["otio_schema"] == "Timeline.1"
    assert payload["verification_passed"] is True
    assert payload["roundtrip_passed"] is True
    assert payload["source_hashes_preserved"] is True
    assert payload["signature"] == f"sha256:{payload['plan_digest']}"
    plan_file = Path(payload["editorial_plan_path"])
    otio_file = Path(payload["otio_path"])
    assert plan_file.is_file()
    assert otio_file.is_file()
    loaded = EditorialPlan.from_json(plan_file.read_text(encoding="utf-8"))
    rt = verify_otio_roundtrip(loaded, otio_file, raise_on_failure=True)
    assert rt.passed is True

    # 2. Invoke via .director.json with explicit --source-mp4, --out-otio, and --out-plan.
    custom_otio = tmp_path / "exports" / "custom.otio"
    custom_plan = tmp_path / "exports" / "custom.editorial_plan.json"
    rc2 = main(
        [
            "otio-export",
            str(res.script_path),
            "--source-mp4",
            str(src),
            "--out-otio",
            str(custom_otio),
            "--out-plan",
            str(custom_plan),
        ]
    )
    assert rc2 == 0
    payload2 = json.loads(capsys.readouterr().out)
    assert Path(payload2["otio_path"]) == custom_otio
    assert Path(payload2["editorial_plan_path"]) == custom_plan
    assert custom_otio.is_file()
    assert custom_plan.is_file()

    # 3. Missing sidecars fail-stop cleanly with exit code 2.
    rc_bad = main(["otio-export", str(tmp_path / "does_not_exist.director.json")])
    assert rc_bad == 2
    err_capture = capsys.readouterr()
    assert "otio-export error" in err_capture.err

    # 4. D-119 invariant on src/hawedit/v8/__main__.py: zero bare print(json.dumps(...)).
    main_src = Path("src/hawedit/v8/__main__.py").read_text(encoding="utf-8")
    for line_no, line in enumerate(main_src.splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith("print(") and ("json.dumps" in stripped or "payload" in stripped):
            assert "file=" in stripped, f"D-119 violation at __main__.py:{line_no}: {stripped}"


def test_single_clip_main_forwards_vnext_flags_into_compile_config(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    src = tmp_path / "clip_in.mp4"
    src.write_bytes(b"ftypmp42-single-cli")
    words = _sample_words()
    tr = tmp_path / "tr.json"
    tr.write_text(
        json.dumps(
            {
                "words": [
                    {"w": w.w, "start_ms": w.start_ms, "end_ms": w.end_ms, "conf": w.conf}
                    for w in words
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    renderer = _StubRenderer()
    out_dir = tmp_path / "single_out"
    single_script = DirectorScript(
        clip_id="single-vnext-01",
        hook_title_ckb="ئەزانی مۆدێلی کوردی چۆنە؟",
        word_repairs=(),
        cuts=(),
        camera_moves=(),
        caption_beats=(CaptionBeat(word_indices=(0, 1), power_word_index=1),),
        visual_interrupts=(),
    )
    rc = main(
        [
            str(src),
            "--transcript",
            str(tr),
            "--sentences",
            "0-2",
            "--out-dir",
            str(out_dir),
            "--clip-id",
            "single-vnext-01",
            "--no-critique",
            "--no-local-vlm",
            "--cut-picker-mode",
            "guarded",
            "--camera-planner",
            "semi-markov",
            "--export-otio",
            "--platform-profile",
            "generic",
        ],
        director=_StubDirector(single_script),
        subtitle_renderer=_StubSubtitles(),
        speaker_tracker=_StubTracker(
            [LockedCropWindow(0, 6_000, 540, 420, 220, active_track_id=1)]
        ),
        clip_renderer=renderer,
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert renderer.last_config is not None
    assert renderer.last_config.cut_picker_mode == "guarded"
    assert renderer.last_config.camera_planner == "semi-markov"
    assert renderer.last_config.export_otio is True
    assert renderer.last_config.platform_profile == "generic"
    assert Path(payload["editorial_plan_path"]).is_file()
    assert Path(payload["otio_path"]).is_file()


def test_episode_cli_forwards_vnext_flags_into_episode_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import hawedit.v8.__main__ as v8_main_mod

    captured_cfgs: list[V8EpisodeConfig] = []

    class _FakeEpResult:
        def to_dict(self) -> dict[str, Any]:
            return {"clip_count": 0, "all_grills_passed": True}

    def _fake_compile_episode(**kwargs: Any) -> _FakeEpResult:
        captured_cfgs.append(kwargs["config"])
        return _FakeEpResult()

    monkeypatch.setattr(v8_main_mod, "compile_v8_episode", _fake_compile_episode)
    rc = main(
        [
            "episode",
            str(tmp_path / "ep.mp4"),
            "--out-dir",
            str(tmp_path / "out"),
            "--cut-picker-mode",
            "guarded",
            "--camera-planner",
            "semi-markov",
            "--export-otio",
            "--platform-profile",
            "tiktok",
        ]
    )
    assert rc == 0
    out_doc = json.loads(capsys.readouterr().out)
    assert out_doc["all_grills_passed"] is True
    assert len(captured_cfgs) == 1
    assert captured_cfgs[0].cut_picker_mode == "guarded"
    assert captured_cfgs[0].camera_planner == "semi-markov"
    assert captured_cfgs[0].export_otio is True
    assert captured_cfgs[0].platform_profile == "tiktok"


# ---------------------------------------------------------------------------
# 6. Read-only GET /api/v8/vnext/capabilities (zero network)
# ---------------------------------------------------------------------------


def test_web_api_vnext_capabilities_route_headers_and_security() -> None:
    status, headers, body = _handle_request(
        b"GET /api/v8/vnext/capabilities HTTP/1.1\r\nHost: localhost:8080\r\n\r\n"
    )
    assert status == 200
    assert headers.get("content-type") == "application/json; charset=utf-8"
    assert headers.get("cache-control") == "no-store"
    assert headers.get("x-content-type-options") == "nosniff"
    data = json.loads(body.decode("utf-8"))
    assert data["cut_picker_modes"] == ["stock", "guarded", "unrestricted"]
    assert data["camera_planners"] == ["locked", "semi-markov"]
    assert data["platform_profiles"] == ["reels", "tiktok", "shorts", "generic"]
    assert data["otio_schema"] == "Timeline.1"
    assert data["otio_target_version"] == "0.18.1"
    assert data["gpu_reserve_mib"] == 3072

    # HEAD succeeds with empty body.
    head_status, _head_headers, head_body = _handle_request(
        b"HEAD /api/v8/vnext/capabilities HTTP/1.1\r\nHost: 127.0.0.1:8080\r\n\r\n"
    )
    assert head_status == 200
    assert head_body == b""

    # Security checks: non-loopback host and cross-origin are refused with 403.
    bad_host_status, _, _ = _handle_request(
        b"GET /api/v8/vnext/capabilities HTTP/1.1\r\nHost: evil.example:8080\r\n\r\n"
    )
    assert bad_host_status == 403

    bad_origin_status, _, _ = _handle_request(
        b"GET /api/v8/vnext/capabilities HTTP/1.1\r\n"
        b"Host: localhost:8080\r\n"
        b"Origin: https://evil.example\r\n\r\n"
    )
    assert bad_origin_status == 403

    # Read-only: POST to capabilities is rejected.
    post_status, _, _ = _handle_request(
        b"POST /api/v8/vnext/capabilities HTTP/1.1\r\n"
        b"Host: localhost:8080\r\n"
        b"Content-Length: 2\r\n\r\n{}"
    )
    assert post_status in (404, 405)


# ---------------------------------------------------------------------------
# 7. Verifier audit regressions (#240 findings 1-6)
# ---------------------------------------------------------------------------


def test_silence_plan_cut_picker_applies_in_single_clip_mode_and_preserves_stock(
    tmp_path: Path,
) -> None:
    """Finding #1: single-clip silence tightening honors guarded cut_picker_mode."""
    sr = 16_000
    # 2.5 s waveform: speech in [100, 500] and [1700, 2100]; loud bump right at 570ms,
    # quiet valley at 605ms; loud bump at 1630ms, quiet valley at 1595ms.
    samples: list[int] = []
    for n in range(int(sr * 2.5)):
        t_ms = (n * 1000.0) / sr
        if 100 <= t_ms <= 500 or 1700 <= t_ms <= 2100:
            amp = 14_000.0
        elif 595 <= t_ms <= 620 or 1580 <= t_ms <= 1610:
            amp = 40.0
        else:
            amp = 3_000.0
        samples.append(int(round(amp * math.sin(2.0 * math.pi * 240.0 * (n / sr)))))
    wav_path = tmp_path / "silence_cut.wav"
    _write_test_wav(wav_path, samples, sample_rate=sr)

    words = (
        Word("یەکەم", 100, 500, 0.99),
        Word("دووەم", 1_700, 2_100, 0.99),
    )
    base_plan = plan_silence_tightening(words, 0, 2_500, threshold_ms=420, target_gap_ms=140)
    assert base_plan.total_removed_ms > 0
    assert len(base_plan.retained_intervals_ms) == 2

    # Stock mode leaves the plan untouched bit-for-bit.
    assert (
        _snap_silence_plan_with_cut_picker(base_plan, words, wav_path, cut_picker_mode="stock")
        == base_plan
    )

    # Guarded mode snaps cut boundaries toward the low-RMS valleys without clipping speech.
    snapped_plan = _snap_silence_plan_with_cut_picker(
        base_plan, words, wav_path, cut_picker_mode="guarded"
    )
    assert isinstance(snapped_plan, SilencePlan)
    assert snapped_plan.retained_intervals_ms != base_plan.retained_intervals_ms
    assert snapped_plan.retained_intervals_ms[0][1] >= 500
    assert snapped_plan.retained_intervals_ms[1][0] <= 1_700
    assert snapped_plan.total_removed_ms == sum(
        re_ - rs for rs, re_ in snapped_plan.removed_intervals_ms
    )
    # Reconciles full clip duration: retained + removed == 2500 ms.
    retained_ms = sum(e - s for s, e in snapped_plan.retained_intervals_ms)
    assert retained_ms + snapped_plan.total_removed_ms == 2_500


def test_unproject_crops_from_intervals_keeps_render_and_effective_clocks_synced() -> None:
    """Finding #2: semi-markov planned crops project cleanly back to pre-trim render clock."""
    retained = ((0, 2_000), (3_000, 6_000))  # 1_000 ms silence removed -> 5_000 ms post-trim
    planned_post = (
        LockedCropWindow(0, 3_500, 420, 400, 220, active_track_id=1),
        LockedCropWindow(3_500, 5_000, 1_480, 410, 230, active_track_id=2),
    )
    pre_crops = _unproject_crops_from_intervals(planned_post, retained, total_pre_duration_ms=6_000)
    assert pre_crops[0].start_ms == 0
    assert pre_crops[-1].end_ms == 6_000
    # Forward projection of pre_crops through the same silence intervals matches planned_post.
    reprojected = _project_crops_to_intervals(pre_crops, retained)
    assert reprojected[0].start_ms == 0
    assert reprojected[-1].end_ms == 5_000
    for post_ms, expected_x in ((500, 420), (2_500, 420), (4_200, 1_480)):
        hit = next(c for c in reprojected if c.start_ms <= post_ms < c.end_ms)
        assert hit.focus_x_px == expected_x


def test_semi_markov_preserves_per_shot_geometry_for_same_track_and_none_tracks() -> None:
    """Finding #3: per-shot geometry is never overwritten by the last crop of a track_id."""
    moved_same_track = (
        LockedCropWindow(0, 5_000, 400, 400, 220, active_track_id=1),
        LockedCropWindow(5_000, 10_000, 1_500, 400, 220, active_track_id=1),
    )
    plan1, out1 = _plan_semi_markov_camera_for_clip(
        duration_ms=10_000, locked_crops=moved_same_track
    )
    assert plan1.duration_ms == 10_000
    assert len(out1) == 2
    assert (out1[0].start_ms, out1[0].end_ms, out1[0].focus_x_px) == (0, 5_000, 400)
    assert (out1[1].start_ms, out1[1].end_ms, out1[1].focus_x_px) == (5_000, 10_000, 1_500)

    # Same-side slight framing shift on the same track also preserves both segments.
    shifted_same_side = (
        LockedCropWindow(0, 5_000, 380, 400, 220, active_track_id=1),
        LockedCropWindow(5_000, 10_000, 520, 410, 220, active_track_id=1),
    )
    _plan2, out2 = _plan_semi_markov_camera_for_clip(
        duration_ms=10_000, locked_crops=shifted_same_side
    )
    assert (out2[0].start_ms, out2[0].end_ms, out2[0].focus_x_px) == (0, 5_000, 380)
    assert (out2[1].start_ms, out2[1].end_ms, out2[1].focus_x_px) == (5_000, 10_000, 520)

    # Multiple active_track_id=None crops never clobber one another either.
    none_crops = (
        LockedCropWindow(0, 5_000, 400, 400, 0, active_track_id=None),
        LockedCropWindow(5_000, 10_000, 1_500, 400, 0, active_track_id=None),
    )
    _plan3, out3 = _plan_semi_markov_camera_for_clip(duration_ms=10_000, locked_crops=none_crops)
    assert (out3[0].start_ms, out3[0].end_ms, out3[0].focus_x_px) == (0, 5_000, 400)
    assert (out3[1].start_ms, out3[1].end_ms, out3[1].focus_x_px) == (5_000, 10_000, 1_500)


def test_semi_markov_clamps_yunet_saliency_reactions_and_refuses_shifted() -> None:
    """Finding #4: YuNet reaction tails clamp to duration & simultaneous camera coverage."""
    crops = (
        LockedCropWindow(0, 8_768, 500, 420, 240, active_track_id=1),
        LockedCropWindow(8_768, 10_000, 500, 420, 240, active_track_id=1),
    )
    # Track 2 is detected simultaneously during [0, 8768], NOT during [8768, 10000].
    dets_partial = tuple(
        d
        for t in range(0, 8_768, 500)
        for d in (
            FaceDetectionFrame(at_ms=t, track_id=1, cx=500.0, cy=420.0, w=200.0, h=240.0),
            FaceDetectionFrame(at_ms=t, track_id=2, cx=1_420.0, cy=420.0, w=200.0, h=240.0),
        )
    ) + tuple(
        FaceDetectionFrame(at_ms=t, track_id=1, cx=500.0, cy=420.0, w=200.0, h=240.0)
        for t in range(8_768, 10_000, 500)
    )
    # Repro A (tail exceeds duration_ms=10000) & Repro B (spans past simultaneous coverage 8768).
    late_rx = LandmarkReactionSpan(
        start_ms=9_200, end_ms=10_100, track_id=1, peak_energy=0.85, kind="smile_reaction"
    )
    crossing_rx = LandmarkReactionSpan(
        start_ms=0, end_ms=9_099, track_id=2, peak_energy=0.90, kind="head_nod"
    )
    plan, planned_crops = _plan_semi_markov_camera_for_clip(
        duration_ms=10_000,
        locked_crops=crops,
        detections=dets_partial,
        saliency_reactions=(late_rx, crossing_rx),
    )
    assert plan.duration_ms == 10_000
    assert plan.reaction_coverage_ms > 0
    assert planned_crops[0].start_ms == 0 and planned_crops[-1].end_ms == 10_000

    # Shifted explicit_reactions MUST still fail-stop (zero silent clamping).
    shifted = ContemporaneousReaction(
        start_ms=1_000,
        end_ms=2_500,
        source_start_ms=4_000,
        source_end_ms=5_500,
        listener_track_id="track_2",
        energy=0.9,
        kind="head_nod",
    )
    with pytest.raises(V8CompileError, match="non-contemporaneous reaction refused"):
        _plan_semi_markov_camera_for_clip(
            duration_ms=10_000,
            locked_crops=crops,
            detections=dets_partial,
            explicit_reactions=(shifted,),
        )


def test_single_clip_export_otio_with_client_pack_preserves_vnext_otio(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Finding #5: --export-otio --client-pack must not clobber verified vNext OTIO 0.18.1."""
    import hawedit.v8.__main__ as v8_main_mod

    src = tmp_path / "clip_cp.mp4"
    src.write_bytes(b"ftypmp42-client-pack-otio")
    words = _sample_words()
    tr = tmp_path / "tr.json"
    tr.write_text(
        json.dumps(
            {
                "words": [
                    {"w": w.w, "start_ms": w.start_ms, "end_ms": w.end_ms, "conf": w.conf}
                    for w in words
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    out_dir = tmp_path / "cp_out"
    single_script = DirectorScript(
        clip_id="cp-vnext-01",
        hook_title_ckb="ئەزانی مۆدێلی کوردی چۆنە؟",
        word_repairs=(),
        cuts=(),
        camera_moves=(),
        caption_beats=(CaptionBeat(word_indices=(0, 1), power_word_index=1),),
        visual_interrupts=(),
    )

    class _FakePack:
        def __init__(self, otio_path: Path) -> None:
            self.otio_path = otio_path

        def to_dict(self) -> dict[str, Any]:
            return {"otio_path": str(self.otio_path)}

    def _stub_write_pack(res: V8CompileResult, **_kwargs: Any) -> _FakePack:
        otio_p = res.output_mp4.parent / f"{res.clip_id}.v8.otio"
        # Simulate legacy delivery_pack overwriting .v8.otio without vNext metadata.
        otio_p.write_text(
            json.dumps({"OTIO_SCHEMA": "Timeline.1", "metadata": {}}), encoding="utf-8"
        )
        return _FakePack(otio_p)

    monkeypatch.setattr(v8_main_mod, "write_client_delivery_pack", _stub_write_pack)
    monkeypatch.setattr(
        v8_main_mod,
        "write_client_review_html",
        lambda _packs, dest, **_kw: dest,
    )

    rc = main(
        [
            str(src),
            "--transcript",
            str(tr),
            "--sentences",
            "0-2",
            "--out-dir",
            str(out_dir),
            "--clip-id",
            "cp-vnext-01",
            "--no-asd",
            "--no-critique",
            "--no-local-vlm",
            "--export-otio",
            "--client-pack",
            "--platform-profile",
            "tiktok",
        ],
        director=_StubDirector(single_script),
        subtitle_renderer=_StubSubtitles(),
        clip_renderer=_StubRenderer(),
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    otio_path = Path(payload["otio_path"])
    plan_path = Path(payload["editorial_plan_path"])
    otio_doc = json.loads(otio_path.read_text(encoding="utf-8"))
    assert otio_doc["metadata"]["hawedit"]["otio_target_version"] == "0.18.1"
    assert otio_doc["metadata"]["hawedit"]["target_profile"]["platform"] == "tiktok"
    loaded_plan = EditorialPlan.from_json(plan_path.read_text(encoding="utf-8"))
    assert verify_otio_roundtrip(loaded_plan, otio_path, raise_on_failure=True).passed is True


def test_export_v8_editorial_artifacts_refuses_invalid_platform_profile_in_words_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Finding #6: invalid platform_profile in .words.json must fail-stop, never fall back."""
    src = tmp_path / "src.mp4"
    src.write_bytes(b"ftypmp42-bad-platform")
    out_dir = tmp_path / "bad_plat_out"
    res = compile_v8_clip(
        source_mp4=src,
        clip_id="bad-plat-01",
        clip_in_ms=0,
        clip_out_ms=10_000,
        words=_sample_words(),
        out_dir=out_dir,
        config=V8CompileConfig(
            enable_asd=False, enable_critique=False, enable_grill=False, enable_local_vlm=False
        ),
        director=_StubDirector(_sample_script("bad-plat-01")),
        subtitle_renderer=_StubSubtitles(),
        clip_renderer=_StubRenderer(),
    )
    words_path = out_dir / "bad-plat-01.words.json"
    words_doc = json.loads(words_path.read_text(encoding="utf-8"))
    words_doc["platform_profile"] = "invalid_platform_xyz"
    words_path.write_text(json.dumps(words_doc, ensure_ascii=False, indent=2), encoding="utf-8")

    with pytest.raises(V8CompileError, match="Unsupported platform_profile"):
        export_v8_editorial_artifacts(
            director_json_path=res.script_path,
            words_json_path=words_path,
            source_mp4=src,
            out_plan_path=out_dir / "bad-plat-01.editorial_plan.json",
            out_otio_path=out_dir / "bad-plat-01.v8.otio",
        )

    rc = main(["otio-export", str(res.output_mp4)])
    assert rc == 2
    assert "Unsupported platform_profile" in capsys.readouterr().err


def test_semi_markov_micro_sliver_absorption_preserves_min_hold_and_zero_flash_cuts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live 4K QA regression (#251/#253): 39 ms silence-trim sliver must never collapse
    eff_min_hold or emit <= 250 ms flash-cuts."""
    import hawedit.editorial_camera as ec_mod

    # 39 ms micro-sliver sandwiched between 3.5 s and 4.5 s segments on two same-side right-eyeline
    # speakers + an opposing left-eyeline listener (exact geometry that triggered 46 ms bridge
    # flashes when eff_min_hold collapsed to 39 ms).
    crops = (
        LockedCropWindow(0, 3_500, 480, 420, 220, active_track_id=1),
        LockedCropWindow(3_500, 3_539, 1_450, 420, 120, active_track_id=2),
        LockedCropWindow(3_539, 8_039, 500, 420, 280, active_track_id=3),
    )
    absorbed = _absorb_crop_micro_slivers(crops)
    assert len(absorbed) == 2
    assert absorbed[0].start_ms == 0
    assert absorbed[-1].end_ms == 8_039
    assert absorbed[0].end_ms == absorbed[1].start_ms
    assert all((c.end_ms - c.start_ms) >= 300 for c in absorbed)

    # Leading & trailing micro-slivers are also absorbed cleanly while >= 300 ms cuts survive.
    edge_crops = (
        LockedCropWindow(0, 45, 500, 420, 220, active_track_id=1),
        LockedCropWindow(45, 3_045, 500, 420, 220, active_track_id=1),
        LockedCropWindow(3_045, 6_000, 500, 420, 220, active_track_id=1),
        LockedCropWindow(6_000, 6_040, 1_400, 420, 220, active_track_id=2),
    )
    edge_absorbed = _absorb_crop_micro_slivers(edge_crops)
    assert len(edge_absorbed) == 2
    assert (edge_absorbed[0].start_ms, edge_absorbed[0].end_ms) == (0, 3_045)
    assert (edge_absorbed[1].start_ms, edge_absorbed[1].end_ms) == (3_045, 6_040)

    # Spy on plan_camera_semi_markov to confirm min_hold_ms stays anchored at 1500 ms.
    seen_min_holds: list[int] = []
    real_planner = ec_mod.plan_camera_semi_markov

    def _spy_planner(*args: Any, **kwargs: Any) -> Any:
        seen_min_holds.append(int(kwargs["min_hold_ms"]))
        return real_planner(*args, **kwargs)

    monkeypatch.setattr(ec_mod, "plan_camera_semi_markov", _spy_planner)

    detections = tuple(
        d
        for t in range(0, 8_039, 250)
        for d in (
            FaceDetectionFrame(
                at_ms=t,
                track_id=1 if t < 3_539 else 3,
                cx=490.0,
                cy=420.0,
                w=200.0,
                h=220.0 if t < 3_539 else 280.0,
            ),
            FaceDetectionFrame(at_ms=t, track_id=2, cx=1_450.0, cy=420.0, w=120.0, h=120.0),
        )
    )
    scores = tuple(
        ActiveSpeakerScore(
            at_ms=t,
            track_id=1 if t < 3_539 else 3,
            score=0.92,
            is_speaking=True,
            backend="mouth_av_corr",
        )
        for t in range(0, 8_039, 250)
    )
    plan, planned_crops = _plan_semi_markov_camera_for_clip(
        duration_ms=8_039,
        locked_crops=crops,
        detections=detections,
        scores=scores,
    )
    assert seen_min_holds == [1_500]
    assert all(shot.duration_ms > 250 for shot in plan.shots)
    assert all(shot.duration_ms >= 1_500 for shot in plan.shots)
    assert planned_crops[0].start_ms == 0
    assert planned_crops[-1].end_ms == 8_039
    assert all((c.end_ms - c.start_ms) > 250 for c in planned_crops)

    # Forced short (>= 300 ms, < 1500 ms) exclusive availability segment succeeds cleanly at
    # global min_hold_ms=1500 without collapsing global min_hold or emitting <= 250 ms flashes.
    forced_crops = (
        LockedCropWindow(0, 3_000, 480, 420, 220, active_track_id=1),
        LockedCropWindow(3_000, 3_600, 1_450, 420, 220, active_track_id=2),
        LockedCropWindow(3_600, 7_600, 480, 420, 220, active_track_id=1),
    )
    forced_plan, forced_out = _plan_semi_markov_camera_for_clip(
        duration_ms=7_600,
        locked_crops=forced_crops,
    )
    assert seen_min_holds == [1_500, 1_500]
    assert [(s.start_ms, s.end_ms) for s in forced_plan.shots] == [
        (0, 3_000),
        (3_000, 3_600),
        (3_600, 7_600),
    ]
    assert all((c.end_ms - c.start_ms) >= 600 for c in forced_out)

    # Finding #4 (#258): an isolated < 300 ms window across a coverage gap must NOT stop
    # absorption of later contiguous < 300 ms slivers.
    gapped_crops = (
        LockedCropWindow(0, 100, 500, 420, 220, active_track_id=1),
        LockedCropWindow(500, 2_500, 500, 420, 220, active_track_id=1),
        LockedCropWindow(2_500, 2_650, 1_400, 420, 220, active_track_id=2),
        LockedCropWindow(2_650, 6_000, 500, 420, 220, active_track_id=1),
    )
    gapped_absorbed = _absorb_crop_micro_slivers(gapped_crops)
    assert [(c.start_ms, c.end_ms, c.active_track_id) for c in gapped_absorbed] == [
        (0, 100, 1),
        (500, 2_500, 1),
        (2_500, 6_000, 1),
    ]
