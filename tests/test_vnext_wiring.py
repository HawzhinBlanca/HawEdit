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


# ---------------------------------------------------------------------------
# 6. Audit #270 & #280 Deep Wiring Regression Tests
# ---------------------------------------------------------------------------


def test_platform_profile_produces_distinct_safe_zones_and_rendered_layout() -> None:
    """#270 #1: --platform-profile drives real distinct Y centers, ASS MarginV, hook Y,
    Skia pixels, and HyperFrames JS shift (zero metadata-only no-ops)."""
    from hawedit.v8.compiler import DefaultV8SubtitleRenderer, _platform_clamp_hook_y_top_px
    from hawedit.v8.hyperframes_subs import build_hyperframes_overlay_html
    from hawedit.v8.tiktok_subs import (
        build_viral_tiktok_ass,
        pace_viral_captions,
        render_tiktok_frame_rgba,
    )

    y_by_profile: dict[str, int] = {}
    for prof in ("reels", "tiktok", "shorts", "generic"):
        sub = DefaultV8SubtitleRenderer(platform_profile=prof)
        y_by_profile[prof] = sub._y_center_px
    assert y_by_profile["reels"] == 1380
    assert y_by_profile["tiktok"] < y_by_profile["reels"] < y_by_profile["shorts"]
    assert y_by_profile["shorts"] < y_by_profile["generic"]
    assert len(set(y_by_profile.values())) == 4

    sub_mut = DefaultV8SubtitleRenderer(platform_profile="reels")
    sub_mut.set_platform_profile("tiktok")
    assert sub_mut._y_center_px == y_by_profile["tiktok"]

    # Hook banner top Y respects PLATFORM_UI_EXCLUSIONS top bar.
    hook_tiktok = _platform_clamp_hook_y_top_px(140.0, "tiktok", 1920)
    hook_reels = _platform_clamp_hook_y_top_px(140.0, "reels", 1920)
    hook_shorts = _platform_clamp_hook_y_top_px(140.0, "shorts", 1920)
    hook_generic = _platform_clamp_hook_y_top_px(140.0, "generic", 1920)
    assert hook_tiktok > hook_reels > hook_shorts > hook_generic

    words = _sample_words()
    chunks = pace_viral_captions(words, duration_ms=6_000)
    ass_reels = build_viral_tiktok_ass(chunks, clip_duration_ms=6_000, platform_profile="reels")
    ass_tiktok = build_viral_tiktok_ass(chunks, clip_duration_ms=6_000, platform_profile="tiktok")
    ass_shorts = build_viral_tiktok_ass(chunks, clip_duration_ms=6_000, platform_profile="shorts")
    assert ass_reels != ass_tiktok
    assert ass_reels != ass_shorts
    assert ass_tiktok != ass_shorts

    hf_reels = build_hyperframes_overlay_html(chunks, duration_ms=6_000, platform_profile="reels")
    hf_tiktok = build_hyperframes_overlay_html(chunks, duration_ms=6_000, platform_profile="tiktok")
    assert '"platform_y_shift_px": 0' in hf_reels
    assert '"platform_y_shift_px": -38' in hf_tiktok

    font_path = Path("fonts/Vazirmatn.ttf")
    if font_path.is_file():
        px_reels = render_tiktok_frame_rgba(
            chunks, t_ms=400, font_path=font_path, duration_ms=6_000, platform_profile="reels"
        )
        px_tiktok = render_tiktok_frame_rgba(
            chunks, t_ms=400, font_path=font_path, duration_ms=6_000, platform_profile="tiktok"
        )
        assert px_reels != px_tiktok


def test_remux_subs_refreshes_editorial_plan_otio_chains_revisions_and_fixes_grill_and_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#270 #2 + #280 #3: remux-subs atomically refreshes .editorial_plan.json & .v8.otio,
    chains TokenRevisions (v8_director -> remux_subs), fixes grill mp4_path + seam cuts,
    syncs hook_title_ckb, and preserves platform_profile."""
    from hawedit.v8.compiler import (
        DefaultV8SubtitleRenderer,
        VideoGrillReport,
        remux_v8_clip_subtitles,
    )

    src = tmp_path / "episode_master.mp4"
    src.write_bytes(b"ftypmp42-remux-ir-refresh")
    out_dir = tmp_path / "remux_out"
    words = (
        Word("ئەزانی", 200, 700, 0.96),
        Word("مۆدەی", 900, 1_400, 0.72),
        Word("کوردییە", 1_600, 2_200, 0.98),
        Word("زۆر", 2_300, 2_700, 0.99),
        Word("جوانە.", 2_800, 3_400, 0.99),
    )
    script = DirectorScript(
        clip_id="remux-ir-01",
        hook_title_ckb="ئەزانی کوردییە چۆنە؟",
        word_repairs=(WordRepair(1, "مۆدەی", "مۆدێل", "asr_fix"),),
        caption_beats=(
            CaptionBeat(word_indices=(0, 1), power_word_index=1),
            CaptionBeat(word_indices=(2, 3), power_word_index=2),
            CaptionBeat(word_indices=(4,)),
        ),
    )
    res = compile_v8_clip(
        source_mp4=src,
        clip_id="remux-ir-01",
        clip_in_ms=0,
        clip_out_ms=4_000,
        words=words,
        out_dir=out_dir,
        config=V8CompileConfig(
            enable_asd=False,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
            export_otio=True,
            platform_profile="tiktok",
        ),
        director=_StubDirector(script),
        subtitle_renderer=_StubSubtitles(),
        clip_renderer=_StubRenderer(),
    )
    assert res.editorial_plan_path is not None and res.editorial_plan_path.is_file()
    assert res.otio_path is not None and res.otio_path.is_file()
    clean_base = out_dir / "remux-ir-01.v8.clean.mp4"
    clean_base.write_bytes(b"ftypmp42-clean-base")

    # Persist non-empty seam_cuts_ms to verify remux-subs forwards them to grill.
    words_path = out_dir / "remux-ir-01.words.json"
    wdoc = json.loads(words_path.read_text(encoding="utf-8"))
    wdoc["seam_cuts_ms"] = [1_500]
    words_path.write_text(json.dumps(wdoc, ensure_ascii=False, indent=2), encoding="utf-8")

    old_plan = EditorialPlan.from_json(res.editorial_plan_path.read_text(encoding="utf-8"))
    old_digest = old_plan.plan_digest()
    old_otio_text = res.otio_path.read_text(encoding="utf-8")

    seen_platforms: list[str] = []
    seen_grill_cuts: list[tuple[int, ...]] = []

    def _spy_render(
        self: DefaultV8SubtitleRenderer,
        *,
        words: Any,
        script: DirectorScript,
        clip_duration_ms: int,
        out_dir: Path,
        engine: Any,
    ) -> SubtitleArtifact:
        _ = (words, clip_duration_ms)
        seen_platforms.append(self._platform_profile)
        ov = out_dir / f"{script.clip_id}.v8.overlay.mov"
        ov.write_bytes(b"overlay")
        ass = out_dir / f"{script.clip_id}.v8.ass"
        ass.write_text("[Script Info]\n", encoding="utf-8")
        return SubtitleArtifact(engine=engine, ass_path=ass, overlay_path=ov, chunk_count=2)

    def _fake_grill(mp4_path: Path, **kwargs: Any) -> VideoGrillReport:
        seen_grill_cuts.append(tuple(kwargs.get("cut_times_ms") or ()))
        return VideoGrillReport(
            mp4_path=mp4_path,
            duration_ms=4_000,
            fps=25.0,
            frame_count=100,
            cut_times_s=(),
            double_cuts=(),
            trailing_cuts=(),
            long_silences=(),
            audio_flat_factor=0.0,
            passed=True,
            defects=(),
            max_seam_click_db=4.2,
            audio_true_peak_dbtp=-2.1,
        )

    monkeypatch.setattr(DefaultV8SubtitleRenderer, "render_subtitles", _spy_render)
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
    monkeypatch.setattr("hawedit.v8.compiler.grill_rendered_v8_video", _fake_grill)

    remux_res = remux_v8_clip_subtitles(
        res.output_mp4,
        [WordRepair(2, "کوردییە", "کوردستانە", "human_fix")],
        enable_grill=True,
    )
    assert seen_platforms == ["tiktok"]
    assert seen_grill_cuts == [(1_500,)]
    assert remux_res.editorial_plan_path == res.editorial_plan_path
    assert remux_res.otio_path == res.otio_path

    # Grill JSON points to promoted .v8.mp4 (never deleted .remux_stage.<hex>.mp4).
    grill_doc = json.loads((out_dir / "remux-ir-01.grill.json").read_text(encoding="utf-8"))
    assert grill_doc["mp4_path"] == str(res.output_mp4)
    assert "remux_stage" not in grill_doc["mp4_path"]
    assert grill_doc["max_seam_click_db"] == 4.2
    assert grill_doc["audio_true_peak_dbtp"] == -2.1

    # Hook title synced to repaired word.
    updated_dir = DirectorScript.from_json(res.script_path.read_text(encoding="utf-8"))
    assert "کوردستانە" in updated_dir.hook_title_ckb
    assert "کوردییە" not in updated_dir.hook_title_ckb

    # EditorialPlan & OTIO atomically refreshed with chained TokenRevisions.
    new_plan = EditorialPlan.from_json(res.editorial_plan_path.read_text(encoding="utf-8"))
    assert new_plan.plan_digest() != old_digest
    assert new_plan.signature == f"sha256:{new_plan.plan_digest()}"
    assert verify_editorial_plan(new_plan).passed is True
    assert [rev.author for rev in new_plan.revisions] == ["v8_director", "remux_subs"]
    assert new_plan.revisions[0].token_map == {"tok_1": "مۆدێل"}
    assert new_plan.revisions[1].token_map == {"tok_2": "کوردستانە"}
    assert new_plan.tokens[2].text == "کوردییە"  # Invariant #1 immutable base text preserved
    assert res.otio_path.read_text(encoding="utf-8") != old_otio_text
    assert verify_otio_roundtrip(new_plan, res.otio_path, raise_on_failure=True).passed is True


def test_conformed_retained_intervals_and_confidential_source_uri_in_otio(tmp_path: Path) -> None:
    """#270 #3 + #11 + #280 #3: .words.json persists real conformed intervals and
    --confidential redacts host paths out of .editorial_plan.json and .v8.otio."""
    secret_dir = tmp_path / "top_secret_client_vault"
    secret_dir.mkdir()
    src = secret_dir / "podcast_raw.mp4"
    src.write_bytes(b"ftypmp42-conformed-confidential-src")
    out_dir = tmp_path / "conf_out"

    res = compile_v8_clip(
        source_mp4=src,
        clip_id="conf-otio-01",
        clip_in_ms=60_000,
        clip_out_ms=66_000,
        words=_sample_words(),
        out_dir=out_dir,
        config=V8CompileConfig(
            director_backend="offline",
            enable_asd=False,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
            export_otio=True,
            confidential=True,
        ),
        director=_StubDirector(
            DirectorScript(
                clip_id="conf-otio-01",
                hook_title_ckb="ئەزانی مۆدێلی کوردی چۆنە؟",
                caption_beats=(CaptionBeat(word_indices=(0, 1)),),
            )
        ),
        subtitle_renderer=_StubSubtitles(),
        clip_renderer=_StubRenderer(),
    )
    words_doc = json.loads((out_dir / "conf-otio-01.words.json").read_text(encoding="utf-8"))
    assert words_doc["clip_in_ms"] == 60_000
    assert words_doc["clip_out_ms"] == 66_000
    assert words_doc["retained_intervals_ms"] == [[60_000, 66_000]]
    assert words_doc["source_name"] == "podcast_raw.mp4"
    assert words_doc["confidential"] is True

    assert res.editorial_plan_path is not None and res.otio_path is not None
    plan_txt = res.editorial_plan_path.read_text(encoding="utf-8")
    otio_txt = res.otio_path.read_text(encoding="utf-8")
    assert "top_secret_client_vault" not in plan_txt
    assert "top_secret_client_vault" not in otio_txt

    plan = EditorialPlan.from_json(plan_txt)
    assert verify_editorial_plan(plan).passed is True
    assert verify_otio_roundtrip(plan, res.otio_path, raise_on_failure=True).passed is True
    body_v = next(su for su in plan.span_uses if su.track == "video" and not su.is_repeat)
    assert body_v.src_range.start.to_float() == pytest.approx(60.0)
    assert body_v.src_range.end.to_float() == pytest.approx(66.0)
    assert body_v.dst_range.start.to_float() == pytest.approx(0.0)


def test_semi_markov_runs_before_cropped_saliency_deletes_stale_and_enforces_placement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#270 #4/#5/#6/#9 + #288: Semi-Markov runs BEFORE analyze_visual_saliency with
    EditorialBeatMarkers & seat speaker_id, deletes stale .camera_plan.json when locked,
    and verify_editorial_plan runs with real placement_envelopes."""
    import hawedit.v8.compiler as comp
    from hawedit.editorial import PlacementEnvelope, RationalInterval
    from hawedit.editorial_camera import CameraPlanResult, PlannedCameraShot

    src = tmp_path / "src.mp4"
    src.write_bytes(b"ftypmp42-order-check")
    proxy = tmp_path / "proxy.mp4"
    proxy.write_bytes(b"ftypmp42-proxy")
    wav_path = tmp_path / "clip.wav"
    _write_test_wav(wav_path, [500] * 16_000)

    call_order: list[str] = []
    seen_sal_crops: list[tuple[tuple[int, int, int, int, int, int], ...]] = []
    seen_beats_count: list[int] = []

    pre_crops = (
        LockedCropWindow(0, 3_000, 400, 360, 220, active_track_id=1),
        LockedCropWindow(3_000, 6_000, 400, 360, 220, active_track_id=1),
    )
    post_crops = (
        LockedCropWindow(0, 3_000, 400, 360, 220, active_track_id=1),
        LockedCropWindow(3_000, 6_000, 1_500, 360, 220, active_track_id=2),
    )

    def _spy_sm(**kwargs: Any) -> tuple[Any, tuple[LockedCropWindow, ...]]:
        call_order.append("semi_markov")
        seen_beats_count.append(len(kwargs.get("editorial_beats") or ()))
        plan = CameraPlanResult(
            duration_ms=6_000,
            shots=(
                PlannedCameraShot(
                    shot_index=0,
                    camera_id="cam_track_1_closeup_right",
                    track_id="track_1",
                    scale="closeup",
                    start_ms=0,
                    end_ms=3_000,
                    eyeline_dir="right",
                    is_reverse_angle=False,
                    cut_type="initial",
                    av_offset_ms=0,
                    handle_ms=0,
                    active_speaker_track_id="track_1",
                    reaction_captured=False,
                    rationale="initial",
                ),
                PlannedCameraShot(
                    shot_index=1,
                    camera_id="cam_track_2_closeup_left",
                    track_id="track_2",
                    scale="closeup",
                    start_ms=3_000,
                    end_ms=6_000,
                    eyeline_dir="left",
                    is_reverse_angle=False,
                    cut_type="straight",
                    av_offset_ms=0,
                    handle_ms=0,
                    active_speaker_track_id="track_2",
                    reaction_captured=False,
                    rationale="speaker_switch",
                ),
            ),
            baseline_speaker_locked_shots=(),
            decision_log=(),
            pruned_options=(),
            total_score=7.3,
            baseline_score=6.0,
            l_cut_count=0,
            j_cut_count=0,
            reaction_coverage_ms=0,
            baseline_reaction_coverage_ms=0,
            eyeline_violation_count=0,
            allow_anticipatory_cuts=True,
            use_reaction_evidence=True,
        )
        return plan, post_crops

    def _spy_sal(*_a: Any, **kwargs: Any) -> Any:
        call_order.append("saliency")
        seen_sal_crops.append(tuple(kwargs.get("crop_windows") or ()))
        return type(
            "_SalStub",
            (),
            {
                "protected_regions": (),
                "reaction_spans": (),
                "to_dict": lambda self: {
                    "protected_regions": [],
                    "reaction_spans": [],
                    "backends_used": ["tier0"],
                },
            },
        )()

    prep = comp._PreparedTimeline(
        source_width=1920,
        source_height=1080,
        source_fps=25.0,
        effective_duration_ms=6_000,
        effective_words=_sample_words(),
        raw_shot_cuts_ms=(),
        effective_shot_cuts_ms=(),
        effective_jump_cuts_ms=(),
        silence_plan=None,
        assembly_spans=None,
        clip_wav_path=wav_path,
        proxy_mp4_path=proxy,
        director_proxy_mp4=None,
    )
    monkeypatch.setattr(comp, "_prepare_real_timeline", lambda **_kw: prep)
    monkeypatch.setattr(comp, "_plan_semi_markov_camera_for_clip", _spy_sm)
    monkeypatch.setattr(
        comp.DefaultV8ClipRenderer,
        "render_clip_media",
        lambda _self, **kw: _StubRenderer().render_clip_media(**kw),
    )
    monkeypatch.setattr("hawedit.visual_saliency.analyze_visual_saliency", _spy_sal)

    order_script = DirectorScript(
        clip_id="order-01",
        hook_title_ckb="ئەزانی مۆدێلی کوردی چۆنە؟",
        caption_beats=(
            CaptionBeat(word_indices=(0, 1), power_word_index=1),
            CaptionBeat(word_indices=(2, 3)),
        ),
    )
    out_dir = tmp_path / "sm_order_out"
    res_sm = compile_v8_clip(
        source_mp4=src,
        clip_id="order-01",
        clip_in_ms=0,
        clip_out_ms=6_000,
        words=_sample_words(),
        out_dir=out_dir,
        config=V8CompileConfig(
            director_backend="offline",
            camera_planner="semi-markov",
            export_otio=True,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
        ),
        director=_StubDirector(order_script),
        subtitle_renderer=_StubSubtitles(),
        speaker_tracker=_StubTracker(pre_crops),
        clip_renderer=None,
    )
    assert call_order == ["semi_markov", "saliency"]
    assert seen_beats_count and seen_beats_count[0] >= 1
    assert len(seen_sal_crops) == 1 and len(seen_sal_crops[0]) == 2
    # Second saliency crop window reflects post-Semi-Markov x_focus=1500 (not pre-planner 400).
    assert seen_sal_crops[0][1][2] > seen_sal_crops[0][0][2] + 500
    assert res_sm.camera_plan_path == out_dir / "order-01.camera_plan.json"
    assert res_sm.camera_plan_path.is_file()

    # Recompile with camera_planner="locked" -> stale .camera_plan.json is deleted!
    res_locked = compile_v8_clip(
        source_mp4=src,
        clip_id="order-01",
        clip_in_ms=0,
        clip_out_ms=6_000,
        words=_sample_words(),
        out_dir=out_dir,
        config=V8CompileConfig(
            director_backend="offline",
            camera_planner="locked",
            export_otio=True,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
        ),
        director=_StubDirector(order_script),
        subtitle_renderer=_StubSubtitles(),
        speaker_tracker=_StubTracker(pre_crops),
        clip_renderer=_StubRenderer(),
    )
    assert res_locked.camera_plan_path is None
    assert not (out_dir / "order-01.camera_plan.json").exists()

    # Explicit placement envelope colliding with a saliency observation fails export strictly.
    sal_path = out_dir / "order-01.saliency.json"
    sal_path.write_text(
        json.dumps(
            {
                "backends_used": ["tier0"],
                "protected_regions": [
                    {
                        "region_id": "slide_0",
                        "kind": "graphic",
                        "box": [0.1, 0.65, 0.9, 0.80],
                        "start_ms": 0,
                        "end_ms": 6_000,
                        "importance": 1.0,
                    }
                ],
                "reaction_spans": [],
            }
        ),
        encoding="utf-8",
    )
    bad_env = PlacementEnvelope(
        envelope_id="forced_collision",
        kind="subtitle",
        dst_interval=RationalInterval.from_ms(0, 2_000),
        box_norm=(0.2, 0.68, 0.8, 0.76),
        mandatory=True,
    )
    with pytest.raises(V8CompileError, match="placement_collision"):
        export_v8_editorial_artifacts(
            director_json_path=res_locked.script_path,
            words_json_path=out_dir / "order-01.words.json",
            source_mp4=src,
            out_plan_path=out_dir / "coll.editorial_plan.json",
            saliency_json_path=sal_path,
            placement_envelopes=(bad_env,),
        )

    # Auto-built safe envelopes avoid slide_0 and pass with placement_checked_count > 0.
    ok_summary = export_v8_editorial_artifacts(
        director_json_path=res_locked.script_path,
        words_json_path=out_dir / "order-01.words.json",
        source_mp4=src,
        out_plan_path=out_dir / "safe.editorial_plan.json",
        saliency_json_path=sal_path,
    )
    assert ok_summary["verification_passed"] is True
    assert ok_summary["placement_checked_count"] > 0

    # #288: Same-speaker multi-cam scale cut (both left seat -> eyeline="right") has 0 violations.
    same_spk_crops = (
        LockedCropWindow(0, 3_000, 420, 400, 260, active_track_id=1),
        LockedCropWindow(3_000, 6_000, 430, 400, 150, active_track_id=2),
    )
    same_plan, _ = _plan_semi_markov_camera_for_clip(
        duration_ms=6_000,
        locked_crops=same_spk_crops,
    )
    assert same_plan.eyeline_violation_count == 0


def test_delivery_pack_preserves_vnext_otio_and_surfaces_vnext_artifacts(tmp_path: Path) -> None:
    """#270 #6: write_client_delivery_pack preserves verified vNext OTIO 0.18.1 instead of
    clobbering it and exposes editorial_plan_path, camera_plan_path, platform_profile."""
    from hawedit.v8.delivery_pack import (
        verify_client_pack_complete,
        write_client_delivery_pack,
        write_client_review_html,
    )

    src = tmp_path / "src.mp4"
    src.write_bytes(b"ftypmp42-delivery-vnext")
    out_dir = tmp_path / "pack_out"
    res = compile_v8_clip(
        source_mp4=src,
        clip_id="pack-vnext-01",
        clip_in_ms=0,
        clip_out_ms=6_000,
        words=_sample_words(),
        out_dir=out_dir,
        config=V8CompileConfig(
            director_backend="offline",
            camera_planner="semi-markov",
            export_otio=True,
            platform_profile="shorts",
            enable_asd=True,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
        ),
        director=_StubDirector(
            DirectorScript(
                clip_id="pack-vnext-01",
                hook_title_ckb="ئەزانی مۆدێلی کوردی چۆنە؟",
                caption_beats=(CaptionBeat(word_indices=(0, 1)),),
            )
        ),
        subtitle_renderer=_StubSubtitles(),
        speaker_tracker=_StubTracker((LockedCropWindow(0, 6_000, 500, 400, 220, 1),)),
        clip_renderer=_StubRenderer(),
    )
    pack = write_client_delivery_pack(
        res,
        source_mp4=src,
        clip_in_ms=0,
        clip_out_ms=6_000,
        fps=25.0,
        media_id="ep1",
        cover_extractor=lambda _m, dst, _s: (
            dst.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16),
            dst,
        )[1],
    )
    verify_client_pack_complete(pack)
    otio_doc = json.loads(pack.otio_path.read_text(encoding="utf-8"))
    assert otio_doc["metadata"]["hawedit"]["otio_target_version"] == "0.18.1"
    assert pack.editorial_plan_path == res.editorial_plan_path
    assert pack.camera_plan_path == res.camera_plan_path
    assert pack.platform_profile == "shorts"
    pdict = pack.to_dict()
    assert pdict["editorial_plan_path"] == str(res.editorial_plan_path)
    assert pdict["camera_plan_path"] == str(res.camera_plan_path)
    assert pdict["platform_profile"] == "shorts"

    html_path = write_client_review_html([pack], out_dir / "client-review.html")
    html_txt = html_path.read_text(encoding="utf-8")
    assert "Editorial Plan" in html_txt
    assert "Camera Plan" in html_txt
    assert "shorts" in html_txt


def test_episode_quarantine_catches_audio_craft_and_cleans_saliency_and_context_closure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#270 #5/#8/#10/#11: episode quarantine catches AudioCraftError, moves .saliency.json
    & .visual.json, discover_viral_arcs_offline penalizes meaning-reversal spans, and
    confidential mode validates HAWEDIT_OMNI_URL when subtitle_languages is set."""
    from hawedit.audio_craft import AudioCraftError
    from hawedit.sentences import Sentence
    from hawedit.v8.episode import discover_viral_arcs_offline

    # 1. Confidential URL check with offline director + subtitle_languages=('ar',).
    monkeypatch.setenv("HAWEDIT_OMNI_URL", "https://remote-exfil.example.com/v1")
    with pytest.raises(V8EpisodeError, match="loopback"):
        V8EpisodeConfig(
            director="offline",
            confidential=True,
            subtitle_languages=("ar",),
        )
    monkeypatch.delenv("HAWEDIT_OMNI_URL", raising=False)

    # 2. discover_viral_arcs_offline penalizes meaning-reversal span vs context-closed span.
    wav = tmp_path / "ep.wav"
    sr = 16_000
    _write_test_wav(wav, [1200] * (sr * 70), sample_rate=sr)
    sentences = (
        Sentence(
            words=(Word("خەڵک", 0, 1_500, 0.99), Word("ئەڵێن", 1_600, 3_000, 0.99)),
            complete=True,
        ),
        Sentence(
            words=(
                Word("بەڵام", 3_200, 5_000, 0.99),
                Word("ئەوە", 5_100, 15_000, 0.99),
                Word("ڕاست", 15_100, 25_000, 0.99),
                Word("نییە.", 25_100, 34_000, 0.99),
            ),
            complete=True,
        ),
        Sentence(
            words=(
                Word("داهاتووی", 36_000, 42_000, 0.99),
                Word("زیرەکی", 42_100, 52_000, 0.99),
                Word("دەستکرد", 52_100, 62_000, 0.99),
                Word("گرنگە.", 62_100, 68_000, 0.99),
            ),
            complete=True,
        ),
    )
    arcs = discover_viral_arcs_offline(
        sentences, wav, max_clips=1, min_duration_ms=28_000, max_duration_ms=34_000
    )
    # Context-closed span (sentence 2) wins over meaning-reversing contrastive span (sentence 1).
    assert arcs[0][0] == (2,)

    # 3. AudioCraftError quarantined cleanly & moves .saliency.json + .visual.json.
    src = tmp_path / "ep.mp4"
    src.write_bytes(b"ftypmp42-ep-quarantine")
    out_dir = tmp_path / "ep_q_out"
    tr = tmp_path / "tr.json"
    tr.write_text(
        json.dumps(
            {
                "words": [
                    {"w": w.w, "start_ms": w.start_ms, "end_ms": w.end_ms, "conf": w.conf}
                    for s in sentences
                    for w in s.words
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    recipe_1 = MultiCutStoryRecipe(
        story_id="arc-bad-audio",
        hook_title_ckb="هەڵەی دەنگ",
        rationale_ckb="test",
        keep_spans=(WordSpan(0, 5, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        viral_score=0.95,
    )
    monkeypatch.setattr(
        "hawedit.v8.episode.plan_episode_multicut_stories",
        lambda *_a, **_kw: (recipe_1,),
    )
    monkeypatch.setattr(
        "hawedit.v8.episode.plan_local_block_multicut_stories",
        lambda *_a, **_kw: (recipe_1,),
    )
    monkeypatch.setattr("hawedit.v8.episode.refine_story_pruning", lambda _w, r, **_kw: r)
    monkeypatch.setattr(
        "hawedit.v8.episode.verify_story_meaning_preservation",
        lambda _w, r, **_kw: (r, MeaningVerificationResult(True, (), "ok", "test-model")),
    )
    monkeypatch.setattr("hawedit.v8.episode.extract_audio", lambda _s, dst, **_kw: (wav, dst)[0])

    def _boom_audio(*_a: Any, **_kw: Any) -> Any:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "ep-r01-mc.saliency.json").write_text("{}", encoding="utf-8")
        (out_dir / "ep-r01-mc.visual.json").write_text("{}", encoding="utf-8")
        raise AudioCraftError("simulated audio craft cut refusal")

    monkeypatch.setattr("hawedit.v8.episode.compute_block_visual_motion", lambda *_a, **_kw: {})
    monkeypatch.setattr("hawedit.v8.episode.compile_story_to_assembly_spans", _boom_audio)
    monkeypatch.setattr("hawedit.v8.episode.find_ffmpeg", lambda: Path("ffmpeg"))
    monkeypatch.setattr("hawedit.v8.episode.probe_duration_ms", lambda *_a, **_kw: 70_000)

    with pytest.raises(V8EpisodeError, match="quarantined"):
        compile_v8_episode(
            src,
            out_dir,
            transcript_path=tr,
            config=V8EpisodeConfig(
                director="local-omni",
                story_mode="semantic-multicut",
                overgenerate_candidates=True,
                enable_local_vlm=False,
                enable_asd=False,
                ffmpeg=Path("ffmpeg"),
            ),
        )
    assert not (out_dir / "ep-r01-mc.saliency.json").exists()
    assert not (out_dir / "ep-r01-mc.visual.json").exists()
    assert (out_dir / "quarantine" / "cand-01-arc-bad-audio.saliency.json").is_file()
    assert (out_dir / "quarantine" / "cand-01-arc-bad-audio.visual.json").is_file()


def test_web_api_accepts_vnext_repurpose_flags_and_serves_vnext_artifacts() -> None:
    """#270 #7: web.py accepts all advertised vNext flags & serves vNext JSON artifacts."""
    import hawedit.web as web

    payload = {
        "schema": 1,
        "source_id": "a" * 32,
        "client_token": "client-token-vnext-0001",
        "options": {
            "director": "offline",
            "cut_picker_mode": "guarded",
            "camera_planner": "semi-markov",
            "platform_profile": "tiktok",
            "export_otio": True,
            "confidential": True,
        },
    }
    _sid, _tok, opts = web._parse_v8_repurpose_payload(payload)
    assert opts["cut_picker_mode"] == "guarded"
    assert opts["camera_planner"] == "semi-markov"
    assert opts["platform_profile"] == "tiktok"
    assert opts["export_otio"] is True
    assert opts["confidential"] is True

    ep_cfg = web._build_v8_episode_config(V8EpisodeConfig, opts)
    assert ep_cfg.cut_picker_mode == "guarded"
    assert ep_cfg.camera_planner == "semi-markov"
    assert ep_cfg.platform_profile == "tiktok"
    assert ep_cfg.export_otio is True
    assert ep_cfg.confidential is True

    # Confidential refuses Gemini cloud director at request boundary.
    bad_conf = {
        **payload,
        "options": {
            "director": "gemini",
            "cloud_consent_token": "client-token-vnext-0001",
            "confidential": True,
        },
    }
    with pytest.raises(ValueError, match="confidential"):
        web._parse_v8_repurpose_payload(bad_conf)

    # Artifact kinds and allowed suffixes expose editorial_plan, camera_plan, saliency.
    for key in ("editorial_plan", "camera_plan", "saliency"):
        assert key in web._V8_ARTIFACT_KINDS
    suffixes = {s for s, _mime in web._V8_ALLOWED_FILE_SUFFIXES}
    assert ".editorial_plan.json" in suffixes
    assert ".camera_plan.json" in suffixes
    assert ".saliency.json" in suffixes


def test_cli_bom_audit_audio_craft_exit2_otio_suffix_strip_and_doctor_gpu_schedule(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#270 #8/#10/#11: bom-audit CLI (D-119), AudioCraftError -> exit 2,
    _resolve_otio_export_paths suffix stripping, and doctor gpu_schedule summary."""
    from hawedit.audio_craft import AudioCraftError
    from hawedit.v8.__main__ import _resolve_otio_export_paths
    from hawedit.v8.doctor import _check_vram_headroom

    # 1. bom-audit CLI under studio-installation (exit 0) and redistributed (exit 2).
    rc_studio = main(["bom-audit", "--profile", "studio-installation"])
    assert rc_studio == 0
    doc_studio = json.loads(capsys.readouterr().out)
    assert doc_studio["profile"] == "studio-installation"
    assert doc_studio["release_allowed"] is True
    assert doc_studio["documented_obligations"]

    rc_redist = main(["bom-audit", "--profile", "redistributed"])
    assert rc_redist == 2
    doc_redist = json.loads(capsys.readouterr().out)
    assert doc_redist["profile"] == "redistributed-software"
    assert doc_redist["release_allowed"] is False
    assert doc_redist["blocking_conflicts"]

    # Strict-allowlist custom manifest passes under redistributed profile (exit 0).
    clean_bom = tmp_path / "clean_bom.json"
    clean_bom.write_text(
        json.dumps(
            {
                "release_id": "test-redist-1",
                "assets": [
                    {
                        "name": "hawedit",
                        "version": "1.1.0",
                        "category": "code",
                        "license_spdx": "Apache-2.0",
                        "sha256": "a" * 64,
                        "source_commit": "abc1234",
                        "training_data_cleared": True,
                        "redistribution_profile": "redistributed-software",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    rc_clean = main(["bom-audit", "--profile", "redistributed", "--manifest", str(clean_bom)])
    assert rc_clean == 0
    assert json.loads(capsys.readouterr().out)["release_allowed"] is True

    # 2. _resolve_otio_export_paths strips .editorial_plan.json, .camera_plan.json, .v8.otio.
    for suf in (".editorial_plan.json", ".camera_plan.json", ".v8.otio"):
        cid, *_ = _resolve_otio_export_paths(
            tmp_path / f"my-clip-01{suf}", source_mp4=None, out_otio=None, out_plan=None
        )
        assert cid == "my-clip-01"

    # 3. AudioCraftError exits cleanly with code 2 from CLI.
    monkeypatch.setattr(
        "hawedit.v8.__main__.export_v8_editorial_artifacts",
        lambda **_kw: (_ for _ in ()).throw(AudioCraftError("bad audio craft")),
    )
    rc_ac = main(["otio-export", str(tmp_path / "c1.v8.mp4")])
    assert rc_ac == 2
    assert "bad audio craft" in capsys.readouterr().err

    # 4. doctor _check_vram_headroom exposes gpu_schedule with 3072 MiB reserve.
    vram_check = _check_vram_headroom(
        [
            {
                "index": 0,
                "name": "RTX 3090 Ti",
                "memory_total_mib": 24576,
                "memory_free_mib": 14000,
            },
            {"index": 1, "name": "RTX 3090", "memory_total_mib": 24576, "memory_free_mib": 12000},
        ]
    )
    sched = vram_check.details["gpu_schedule"]
    assert sched["reserve_mib"] == 3072
    assert sched["schedulable"] is True
    assert sched["device_usable_mib"]["0"] == 14000 - 3072


def test_grounded_cards_cut_picker_fail_stop_confidential_and_wiring_helpers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#270 #10/#11: grounded_graphics card gate, zero silent fallback in cut pickers,
    URL/local_files_only hardening, and causal_taste / blind_eval_protocol helpers."""
    from hawedit.audio_craft import AudioCraftError
    from hawedit.blind_eval_protocol import BlindOutcome
    from hawedit.causal_taste import EditorialExposureLog
    from hawedit.v8.blind_review import score_blind_review_outcomes
    from hawedit.v8.compiler import _validate_grounded_cards
    from hawedit.v8.localization import translate_sidecar
    from hawedit.v8.retention_loop import evaluate_retention_policy_dr
    from hawedit.v8.story_editor import (
        StoryEditorError,
        _call_structured_llm,
        _split_span_on_pcm_silences,
        snap_cut_to_rms_valley,
    )
    from hawedit.v8.styles import get_client_style_preset

    # 1. Grounded graphics card validation: rejects unsafe BiDi override, drops ungrounded numbers.
    style = get_client_style_preset("viral_gold")
    src_words = (Word("ڕێژەی", 0, 500, 0.99), Word("80%", 600, 1_200, 0.99))
    with pytest.raises(V8CompileError, match="Unsafe RTL BiDi"):
        _validate_grounded_cards(
            (VisualInterrupt(3_000, 4_500, "تێست \u202e خراپ", "top"),),
            style=style,
            source_words=src_words,
        )
    kept = _validate_grounded_cards(
        (
            VisualInterrupt(3_000, 4_500, "80% سەرکەوتن", "top"),
            VisualInterrupt(5_000, 6_500, "999% خەیاڵی", "top"),
        ),
        style=style,
        source_words=src_words,
    )
    assert len(kept) == 1 and "80%" in kept[0].text_ckb

    # 2. Zero silent fallback in cut pickers when WAV/samples missing under non-stock mode.
    missing_wav = tmp_path / "does_not_exist.wav"
    with pytest.raises(V8CompileError, match="zero silent fallback"):
        _snap_sub_intervals_with_cut_picker(
            ((0, 1_000), (1_500, 3_000)),
            _sample_words(),
            missing_wav,
            sp_offset_ms=0,
            sp_duration_ms=3_000,
            cut_picker_mode="guarded",
        )
    dummy_plan = SilencePlan(
        clip_in_ms=0,
        clip_out_ms=3_000,
        threshold_ms=350,
        target_gap_ms=150,
        retained_intervals_ms=((0, 1_000), (1_500, 3_000)),
        removed_intervals_ms=((1_000, 1_500),),
        total_removed_ms=500,
    )
    with pytest.raises(V8CompileError, match="zero silent fallback"):
        _snap_silence_plan_with_cut_picker(
            dummy_plan, _sample_words(), missing_wav, cut_picker_mode="guarded"
        )
    with pytest.raises(AudioCraftError, match="zero silent fallback"):
        snap_cut_to_rms_valley((), 16_000, 500, min_ms=0, max_ms=1_000, cut_picker_mode="guarded")
    with pytest.raises(AudioCraftError, match="zero silent fallback"):
        _split_span_on_pcm_silences(0, 2_000, (), 16_000, cut_picker_mode="guarded")

    # 3. URL & local_files_only security hardening.
    with pytest.raises(StoryEditorError):
        _call_structured_llm(
            backend="local-omni",
            model_id="m",
            base_url="http://user:pass@127.0.0.1:1234/v1",
            default_gemini_model="",
            api_key=None,
            transport=lambda *_a: (200, "{}"),
            schema={},
            schema_name="test",
            system_prompt="sys",
            user_prompt="usr",
        )
    srt_path = tmp_path / "clip.v8.srt"
    srt_path.write_text("1\n00:00:00,000 --> 00:00:01,000\nسڵاو\n", encoding="utf-8")
    monkeypatch.setenv("HAWEDIT_OMNI_URL", "http://user:pass@127.0.0.1:1234/v1?leak=1")
    with pytest.raises(ValueError):
        translate_sidecar(srt_path, "en", "local-model")
    monkeypatch.delenv("HAWEDIT_OMNI_URL", raising=False)

    va_src = Path("src/hawedit/v8/visual_aware.py").read_text(encoding="utf-8")
    assert "AutoProcessor.from_pretrained(tl_dir, local_files_only=True)" in va_src
    assert (
        "AutoConfig.from_pretrained(vc_dir, trust_remote_code=True, local_files_only=True)"
        in va_src
    )

    # 4. Wiring helpers for causal_taste and blind_eval_protocol.
    logs = [
        EditorialExposureLog(
            plan_hash=f"p{i}",
            chosen_arm_id="a" if i % 2 == 0 else "b",
            feasible_arm_ids=("a", "b"),
            propensities={"a": 0.5, "b": 0.5},
            episode_id=f"ep{i % 4}",
            show_id=f"sh{i % 3}",
            channel_id="ch0",
            language="ckb",
            dialect="sorani",
            brief_id="b0",
            duration_ms=40_000,
            traffic_source="reels",
            outcome_value=0.8 if i % 2 == 0 else 0.4,
            telemetry_unit="watch_ratio",
        )
        for i in range(40)
    ]
    dr = evaluate_retention_policy_dr(
        logs,
        {"a": 0.8, "b": 0.2},
        {"a": 0.75, "b": 0.45},
        train_show_ids=("sh_train",),
        holdout_show_ids=("sh0", "sh1", "sh2"),
        bootstrap_rounds=50,
    )
    assert dr.num_logs == 40
    assert math.isfinite(dr.dr_estimate)

    outcomes = [
        BlindOutcome(
            episode_id=f"ep_{i}",
            show_id=f"sh_{i % 3}",
            language="ckb",
            rater_id=f"r_{i % 2}",
            winner="candidate",
            competitor_id="primary",
            left_system="candidate" if i % 2 == 0 else "baseline",
            right_system="baseline" if i % 2 == 0 else "candidate",
            is_identical_control=False,
        )
        for i in range(12)
    ]
    eval_rep = score_blind_review_outcomes(outcomes, bootstrap_rounds=50)
    assert eval_rep.primary.wins == 12
    assert eval_rep.overall_passed is True
