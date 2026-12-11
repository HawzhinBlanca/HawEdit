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

    # Forced short (>= 1000 ms, < 1500 ms) exclusive availability segment succeeds cleanly at
    # global min_hold_ms=1500 without collapsing global min_hold or emitting < 1000 ms shots.
    forced_crops = (
        LockedCropWindow(0, 3_000, 480, 420, 220, active_track_id=1),
        LockedCropWindow(3_000, 4_100, 1_450, 420, 220, active_track_id=2),
        LockedCropWindow(4_100, 7_600, 480, 420, 220, active_track_id=1),
    )
    forced_plan, forced_out = _plan_semi_markov_camera_for_clip(
        duration_ms=7_600,
        locked_crops=forced_crops,
    )
    assert seen_min_holds == [1_500, 1_500]
    assert [(s.start_ms, s.end_ms) for s in forced_plan.shots] == [
        (0, 3_000),
        (3_000, 4_100),
        (4_100, 7_600),
    ]
    assert all((c.end_ms - c.start_ms) >= 1_000 for c in forced_out)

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


def _make_timed_sorani_words(
    count: int, *, word_ms: int = 320, gap_ms: int = 40
) -> tuple[Word, ...]:
    out: list[Word] = []
    t = 0
    for i in range(count):
        tok = "گۆڕی." if i % 16 == 15 else f"وشە{i}"
        out.append(Word(w=tok, start_ms=t, end_ms=t + word_ms, conf=0.95))
        t += word_ms + gap_ms
    return tuple(out)


def test_r1_defect1_gemini_bounded_thinking_budget_across_v8(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect 1: Gemini v8 calls send bounded thinkingConfig.thinkingBudget (no thinkingLevel)."""
    from hawedit.v8 import editorial_polish
    from hawedit.v8.director import DEFAULT_GEMINI_THINKING_BUDGET, GeminiVideoDirector
    from hawedit.v8.story_editor import (
        DEFAULT_GEMINI_STORY_THINKING_BUDGET,
        DEFAULT_GEMINI_VERIFY_THINKING_BUDGET,
        DropRange,
        plan_episode_multicut_stories,
        refine_story_pruning,
        verify_story_meaning_preservation,
    )

    words = _make_timed_sorani_words(120)
    story_bodies: list[dict[str, Any]] = []

    story_resp = json.dumps(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "stories": [
                                            {
                                                "story_id": "s1",
                                                "hook_title_ckb": "نهێنی سەرکەوتنی زیرەکی دەستکرد",
                                                "viral_score": 0.92,
                                                "rationale_ckb": "چیرۆکێکی تەواوە",
                                                "keep_spans": [
                                                    {
                                                        "start_word_idx": 0,
                                                        "end_word_idx": 45,
                                                        "role": "hook",
                                                    },
                                                    {
                                                        "start_word_idx": 60,
                                                        "end_word_idx": 115,
                                                        "role": "payoff",
                                                    },
                                                ],
                                                "drop_ranges": [
                                                    {
                                                        "start_word_idx": 5,
                                                        "end_word_idx": 5,
                                                        "kind": "filler",
                                                        "reason": "filler",
                                                    }
                                                ],
                                                "visual_cues": [],
                                            }
                                        ]
                                    },
                                    ensure_ascii=False,
                                )
                            }
                        ]
                    }
                }
            ]
        }
    )

    def _plan_tx(_url: str, body: bytes | None, _headers: Any) -> tuple[int, str]:
        assert body is not None
        story_bodies.append(json.loads(body.decode("utf-8")))
        return 200, story_resp

    recipes = plan_episode_multicut_stories(
        words,
        backend="gemini",
        max_stories=1,
        min_duration_ms=20_000,
        max_duration_ms=60_000,
        api_key="test-key",
        transport=_plan_tx,
    )
    assert len(recipes) == 1
    plan_tc = story_bodies[-1]["generationConfig"]["thinkingConfig"]
    assert plan_tc == {"thinkingBudget": DEFAULT_GEMINI_STORY_THINKING_BUDGET}
    assert "thinkingLevel" not in plan_tc

    refine_bodies: list[dict[str, Any]] = []
    refine_resp = json.dumps(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "hook_title_ckb": "نهێنی سەرکەوتنی زیرەکی دەستکرد",
                                        "cold_open_start_word_idx": -1,
                                        "cold_open_end_word_idx": -1,
                                        "drop_ranges": [],
                                        "visual_cues": [],
                                    },
                                    ensure_ascii=False,
                                )
                            }
                        ]
                    }
                }
            ]
        }
    )

    def _refine_tx(_url: str, body: bytes | None, _headers: Any) -> tuple[int, str]:
        assert body is not None
        refine_bodies.append(json.loads(body.decode("utf-8")))
        return 200, refine_resp

    refine_story_pruning(
        words, recipes[0], backend="gemini", api_key="test-key", transport=_refine_tx
    )
    assert refine_bodies[-1]["generationConfig"]["thinkingConfig"] == {
        "thinkingBudget": DEFAULT_GEMINI_STORY_THINKING_BUDGET
    }

    verify_bodies: list[dict[str, Any]] = []
    verify_resp = json.dumps(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "approved": True,
                                        "restore_drop_indices": [],
                                        "reason_ckb": "تەواوە",
                                    },
                                    ensure_ascii=False,
                                )
                            }
                        ]
                    }
                }
            ]
        }
    )

    def _verify_tx(_url: str, body: bytes | None, _headers: Any) -> tuple[int, str]:
        assert body is not None
        verify_bodies.append(json.loads(body.decode("utf-8")))
        return 200, verify_resp

    rec_with_drop = MultiCutStoryRecipe(
        story_id="s1",
        hook_title_ckb="نهێنی سەرکەوتن",
        keep_spans=(WordSpan(0, 45, "hook"),),
        drop_ranges=(DropRange(5, 5, "filler", "filler"),),
        visual_cues=(),
        rationale_ckb="تاقیکردنەوە",
        viral_score=0.9,
    )
    verify_story_meaning_preservation(
        words, rec_with_drop, backend="gemini", api_key="test-key", transport=_verify_tx
    )
    assert verify_bodies[-1]["generationConfig"]["thinkingConfig"] == {
        "thinkingBudget": DEFAULT_GEMINI_VERIFY_THINKING_BUDGET
    }

    # GeminiVideoDirector direct_clip + critique_clip send bounded thinkingBudget=1024.
    proxy = tmp_path / "proxy.mp4"
    proxy.write_bytes(b"\x00\x00\x00\x18ftypmp42synthetic")
    dir_bodies: list[dict[str, Any]] = []
    dir_payload = {
        "hook_title_ckb": "نهێنی سەرکەوتنی زیرەکی دەستکرد",
        "word_repairs": [],
        "cuts": [],
        "camera_moves": [],
        "caption_beats": [{"word_indices": [0], "power_word_index": 0, "accent_color": "#B8FF2E"}],
        "visual_interrupts": [],
        "cold_open_span_ms": None,
    }
    crit_payload = {"approved": True, "score": 92.0, "issues": [], "patch": None}

    def _dir_tx(_url: str, body: bytes | None, _headers: Any) -> tuple[int, str]:
        assert body is not None
        req = json.loads(body.decode("utf-8"))
        dir_bodies.append(req)
        out_p = dir_payload if len(dir_bodies) == 1 else crit_payload
        return (
            200,
            json.dumps({"candidates": [{"content": {"parts": [{"text": json.dumps(out_p)}]}}]}),
        )

    director = GeminiVideoDirector(api_key="test-key", transport=_dir_tx)
    script = director.direct_clip(
        source_mp4=proxy,
        clip_in_ms=0,
        clip_out_ms=words[-1].end_ms,
        clip_id="r1-clip",
        words=words,
        video_proxy=proxy,
    )
    director.critique_clip(
        rendered_mp4=proxy,
        script=script,
        words=words,
        duration_ms=words[-1].end_ms,
        preview_mp4=proxy,
    )
    assert len(dir_bodies) == 2
    for req in dir_bodies:
        tc = req["generationConfig"]["thinkingConfig"]
        assert tc == {"thinkingBudget": DEFAULT_GEMINI_THINKING_BUDGET}
        assert "thinkingLevel" not in tc

    # Legacy non-thinking gemini-2.0-flash omits thinkingConfig cleanly.
    legacy_bodies: list[dict[str, Any]] = []

    def _legacy_tx(_url: str, body: bytes | None, _headers: Any) -> tuple[int, str]:
        assert body is not None
        legacy_bodies.append(json.loads(body.decode("utf-8")))
        return (
            200,
            json.dumps(
                {"candidates": [{"content": {"parts": [{"text": json.dumps(dir_payload)}]}}]}
            ),
        )

    GeminiVideoDirector(
        api_key="test-key", model_id="gemini-2.0-flash", transport=_legacy_tx
    ).direct_clip(
        source_mp4=proxy,
        clip_in_ms=0,
        clip_out_ms=words[-1].end_ms,
        clip_id="r1-legacy",
        words=words,
        video_proxy=proxy,
    )
    assert "thinkingConfig" not in legacy_bodies[0]["generationConfig"]

    # editorial_polish Gemini path also sets thinkingBudget=1024 without clamping maxOutputTokens.
    polish_bodies: list[dict[str, Any]] = []
    monkeypatch.setattr(editorial_polish, "read_credential", lambda _k: "test-key")

    def _polish_tx(_url: str, body: bytes | None, _headers: Any) -> tuple[int, bytes]:
        assert body is not None
        polish_bodies.append(json.loads(body.decode("utf-8")))
        return (
            200,
            json.dumps(
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "text": json.dumps(
                                            {
                                                "hook_title_ckb": "نهێنی سەرکەوتنی زیرەکی دەستکرد",
                                                "word_repairs": [],
                                            },
                                            ensure_ascii=False,
                                        )
                                    }
                                ]
                            }
                        }
                    ]
                }
            ).encode("utf-8"),
        )

    editorial_polish.polish_clip_editorial_ckb(
        words[:12],
        duration_ms=4_500,
        backend="gemini",
        include_cards=False,
        include_visual_cues=False,
        transport=_polish_tx,
    )
    assert polish_bodies[0]["generationConfig"]["thinkingConfig"] == {
        "thinkingBudget": DEFAULT_GEMINI_THINKING_BUDGET
    }
    assert "maxOutputTokens" not in polish_bodies[0]["generationConfig"]


def test_r1_defect2_holistic_gemini_window_vs_local_omni_chunking() -> None:
    """Defect 2: 5,951-word episode runs in 1 Gemini call vs 6 serial local-omni windows."""
    from hawedit.v8.story_editor import plan_episode_multicut_stories

    words = _make_timed_sorani_words(5_951)
    story_payload = {
        "stories": [
            {
                "story_id": "s1",
                "hook_title_ckb": "نهێنی زیرەکی دەستکرد لە کوردستان",
                "viral_score": 0.91,
                "rationale_ckb": "چیرۆکێکی گشتگیرە",
                "keep_spans": [
                    {"start_word_idx": 10, "end_word_idx": 65, "role": "hook"},
                    {"start_word_idx": 90, "end_word_idx": 145, "role": "payoff"},
                ],
                "drop_ranges": [],
                "visual_cues": [],
            }
        ]
    }
    gemini_prompts: list[str] = []

    def _gemini_tx(_url: str, body: bytes | None, _headers: Any) -> tuple[int, str]:
        assert body is not None
        req = json.loads(body.decode("utf-8"))
        gemini_prompts.append(req["contents"][0]["parts"][0]["text"])
        return (
            200,
            json.dumps(
                {"candidates": [{"content": {"parts": [{"text": json.dumps(story_payload)}]}}]}
            ),
        )

    gemini_recipes = plan_episode_multicut_stories(
        words,
        backend="gemini",
        max_stories=1,
        min_duration_ms=30_000,
        max_duration_ms=180_000,
        api_key="test-key",
        transport=_gemini_tx,
    )
    assert len(gemini_prompts) == 1
    assert "5951 total words, indices 0..5950" in gemini_prompts[0]
    assert len(gemini_recipes) == 1

    local_prompts: list[str] = []

    def _local_tx(_url: str, body: bytes | None, _headers: Any) -> tuple[int, str]:
        assert body is not None
        req = json.loads(body.decode("utf-8"))
        local_prompts.append(req["messages"][-1]["content"])
        return (
            200,
            json.dumps({"choices": [{"message": {"content": json.dumps(story_payload)}}]}),
        )

    plan_episode_multicut_stories(
        words,
        backend="local-omni",
        model_id="local-4b",
        max_stories=1,
        min_duration_ms=30_000,
        max_duration_ms=180_000,
        transport=_local_tx,
    )
    assert len(local_prompts) == 6
    assert "1200 total words" in local_prompts[0]
    assert "951 total words" in local_prompts[-1]


def test_r1_defect3_gemini_nomination_checkpoint_resume_and_invalidation(tmp_path: Path) -> None:
    """Defect 3: Gemini nomination checkpoints save, resume, and invalidate on config drift."""
    from hawedit.v8.story_editor import plan_episode_multicut_stories

    words = _make_timed_sorani_words(240)
    ckpt_dir = tmp_path / "story-nominations"
    calls = 0

    def _make_resp(title: str) -> str:
        payload = {
            "stories": [
                {
                    "story_id": "g1",
                    "hook_title_ckb": title,
                    "viral_score": 0.93,
                    "rationale_ckb": "چیرۆکێکی گرنگە",
                    "keep_spans": [
                        {"start_word_idx": 0, "end_word_idx": 55, "role": "hook"},
                        {"start_word_idx": 80, "end_word_idx": 135, "role": "payoff"},
                    ],
                    "drop_ranges": [],
                    "visual_cues": [],
                }
            ]
        }
        return json.dumps({"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]})

    def _tx(url: str, body: bytes | None, _headers: Any) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        assert body is not None
        return 200, _make_resp(f"ناونیشانی ژمارە {calls}")

    first = plan_episode_multicut_stories(
        words,
        backend="gemini",
        model_id="gemini-4-neon",
        max_stories=1,
        min_duration_ms=30_000,
        max_duration_ms=180_000,
        api_key="test-key",
        transport=_tx,
        checkpoint_dir=ckpt_dir,
    )
    assert calls == 1
    saved_files = list(ckpt_dir.glob("gemini-*.json"))
    assert len(saved_files) == 1

    # Identical config resumes from checkpoint with ZERO network calls (even if transport fails).
    def _fail_tx(_url: str, _body: bytes | None, _headers: Any) -> tuple[int, str]:
        raise AssertionError("checkpoint should have prevented network call")

    resumed = plan_episode_multicut_stories(
        words,
        backend="gemini",
        model_id="gemini-4-neon",
        max_stories=1,
        min_duration_ms=30_000,
        max_duration_ms=180_000,
        api_key="test-key",
        transport=_fail_tx,
        checkpoint_dir=ckpt_dir,
    )
    assert resumed == first

    # Changing max_duration_ms invalidates the cache and triggers a fresh call.
    changed_dur = plan_episode_multicut_stories(
        words,
        backend="gemini",
        model_id="gemini-4-neon",
        max_stories=1,
        min_duration_ms=30_000,
        max_duration_ms=60_000,
        api_key="test-key",
        transport=_tx,
        checkpoint_dir=ckpt_dir,
    )
    assert calls == 2
    assert changed_dur[0].hook_title_ckb == "ناونیشانی ژمارە 2"

    # Changing model_id invalidates the cache and triggers a fresh call.
    changed_model = plan_episode_multicut_stories(
        words,
        backend="gemini",
        model_id="gemini-3.8-flash",
        max_stories=1,
        min_duration_ms=30_000,
        max_duration_ms=180_000,
        api_key="test-key",
        transport=_tx,
        checkpoint_dir=ckpt_dir,
    )
    assert calls == 3
    assert changed_model[0].hook_title_ckb == "ناونیشانی ژمارە 3"
    assert len(list(ckpt_dir.glob("gemini-*.json"))) == 3


def test_r1_defect4_adaptive_30s_to_180s_story_discovery_blocks_and_compile(
    tmp_path: Path,
) -> None:
    """Defect 4: Adaptive 30s-180s story (120s / 330 words) passes discovery, DOM, and compile."""
    from hawedit.v8.story_editor import (
        compile_story_to_assembly_spans,
        format_episode_transcript_dom,
        plan_episode_multicut_stories,
        plan_local_block_multicut_stories,
    )

    # 450 words @ 360 ms/word (~162 s episode); select 330 kept words (~118.8 s) across 3 beats.
    words = _make_timed_sorani_words(450, word_ms=320, gap_ms=40)
    captured_prompt: list[str] = []
    story_payload = {
        "stories": [
            {
                "story_id": "deep-arc-120s",
                "hook_title_ckb": "چیرۆکی تەواوی گەشەی زیرەکی دەستکرد",
                "viral_score": 0.95,
                "rationale_ckb": "چیرۆکێکی قووڵی دوو خولەکییە",
                "keep_spans": [
                    {"start_word_idx": 0, "end_word_idx": 109, "role": "hook"},
                    {"start_word_idx": 140, "end_word_idx": 249, "role": "escalation"},
                    {"start_word_idx": 290, "end_word_idx": 399, "role": "payoff"},
                ],
                "drop_ranges": [],
                "visual_cues": [],
            }
        ]
    }

    def _gemini_tx(_url: str, body: bytes | None, _headers: Any) -> tuple[int, str]:
        assert body is not None
        req = json.loads(body.decode("utf-8"))
        captured_prompt.append(req["contents"][0]["parts"][0]["text"])
        return (
            200,
            json.dumps(
                {"candidates": [{"content": {"parts": [{"text": json.dumps(story_payload)}]}}]}
            ),
        )

    recipes = plan_episode_multicut_stories(
        words,
        backend="gemini",
        max_stories=1,
        min_duration_ms=30_000,
        max_duration_ms=180_000,
        api_key="test-key",
        transport=_gemini_tx,
    )
    assert len(recipes) == 1
    assert "90-165 kept words" not in captured_prompt[0]
    assert "75-540 kept words" in captured_prompt[0]
    assert "30s to 180s" in captured_prompt[0]
    assert "adaptively" in captured_prompt[0]

    compiled_story = compile_story_to_assembly_spans(words, recipes[0])
    assert 110_000 <= compiled_story.total_duration_ms <= 130_000
    assert len(compiled_story.remapped_words) >= 320

    # Local DOM block planner also honors max_duration_ms=180_000 (no hardcoded 66s ceiling).
    _dom_txt, dom_blocks = format_episode_transcript_dom(words)
    assert len(dom_blocks) >= 12
    chosen_block_ids = [b.block_id for b in dom_blocks if b.end_ms <= 125_000 and b.start_ms >= 0]
    assert words[dom_blocks[chosen_block_ids[-1]].end_word_idx].end_ms > 100_000

    dom_prompts: list[str] = []

    def _dom_tx(_url: str, body: bytes | None, _headers: Any) -> tuple[int, str]:
        assert body is not None
        req = json.loads(body.decode("utf-8"))
        prompt = req["messages"][-1]["content"]
        dom_prompts.append(prompt)
        if "WORD-INDEXED STORY WINDOW" in prompt:
            s_i = dom_blocks[chosen_block_ids[0]].start_word_idx
            e_i = dom_blocks[chosen_block_ids[-1]].end_word_idx
            return (
                200,
                json.dumps(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": json.dumps(
                                        {
                                            "start_word_idx": s_i,
                                            "end_word_idx": e_i,
                                            "cold_open_start_idx": -1,
                                            "cold_open_end_idx": -1,
                                            "hook_title_ckb": "چیرۆکی قووڵی دوو خولەکی کوردی",
                                            "stat_cues": [],
                                        },
                                        ensure_ascii=False,
                                    )
                                }
                            }
                        ]
                    }
                ),
            )
        return (
            200,
            json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "stories": [
                                            {
                                                "edit_plan_en": "Complete 2-minute story arc.",
                                                "story_id": "dom-120s",
                                                "hook_title_ckb": "چیرۆکی قووڵی دوو خولەکی کوردی",
                                                "keep_block_ids": chosen_block_ids,
                                                "cold_open_block_id": -1,
                                                "stat_cues": [],
                                                "viral_score": 0.94,
                                                "rationale_ckb": "چیرۆکێکی تەواوە",
                                            }
                                        ]
                                    },
                                    ensure_ascii=False,
                                )
                            }
                        }
                    ]
                }
            ),
        )

    dom_recipes = plan_local_block_multicut_stories(
        words,
        max_stories=1,
        min_duration_ms=30_000,
        max_duration_ms=180_000,
        model_id="local-test",
        transport=_dom_tx,
    )
    assert len(dom_recipes) == 1
    assert "66s raw block duration" not in dom_prompts[0]
    assert "207s raw block duration" in dom_prompts[0]
    dom_est_ms = (
        words[dom_recipes[0].keep_spans[-1].end_word_idx].end_ms
        - words[dom_recipes[0].keep_spans[0].start_word_idx].start_ms
    )
    assert dom_est_ms > 100_000

    # End-to-end compile_v8_clip with 120s / 330-word story succeeds cleanly with zero 60s refusal.
    src_mp4 = tmp_path / "src.mp4"
    src_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    out_dir = tmp_path / "out_120s"
    clip_dur = compiled_story.total_duration_ms

    class _FakeDir:
        def direct_clip(self, **kw: Any) -> DirectorScript:
            assert kw["clip_out_ms"] - kw["clip_in_ms"] == clip_dur
            return DirectorScript(
                clip_id=kw["clip_id"],
                hook_title_ckb="چیرۆکی تەواوی گەشەی زیرەکی دەستکرد",
                camera_moves=(
                    CameraMove(10_000, 14_000, "punch_cut", 1.08, 1.08, "beat 1"),
                    CameraMove(65_000, 69_000, "slow_push", 1.00, 1.06, "beat 2"),
                    CameraMove(105_000, 109_000, "punch_cut", 1.08, 1.08, "payoff"),
                ),
                caption_beats=(
                    CaptionBeat((5,), 5, "#B8FF2E"),
                    CaptionBeat((150,), 150, "#B8FF2E"),
                    CaptionBeat((300,), 300, "#B8FF2E"),
                ),
                visual_interrupts=(
                    VisualInterrupt(15_000, 18_000, "خاڵی یەکەم", "top"),
                    VisualInterrupt(55_000, 58_000, "خاڵی دووەم", "chest"),
                    VisualInterrupt(95_000, 98_000, "خاڵی سێیەم", "top"),
                ),
            )

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            return CritiqueVerdict(approved=True, score=94.0)

    class _FakeSub:
        def render_subtitles(self, **kw: Any) -> SubtitleArtifact:
            ass = kw["out_dir"] / f"{kw['script'].clip_id}.v8.ass"
            ass.write_text("[Script Info]\n", encoding="utf-8")
            return SubtitleArtifact(engine="skia", ass_path=ass, chunk_count=len(kw["words"]))

    class _FakeRnd:
        def render_clip_media(self, **kw: Any) -> Path:
            out_mp4: Path = kw["output_mp4"]
            out_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42rendered")
            return out_mp4

    res = compile_v8_clip(
        source_mp4=src_mp4,
        clip_id="zarpod-120s-adaptive",
        clip_in_ms=0,
        clip_out_ms=clip_dur,
        words=compiled_story.remapped_words,
        out_dir=out_dir,
        config=V8CompileConfig(
            director_backend="gemini",
            enable_asd=False,
            enable_grill=False,
            enable_critique=True,
            show_hook_banner=True,
            show_cards=True,
        ),
        director=_FakeDir(),
        subtitle_renderer=_FakeSub(),
        clip_renderer=_FakeRnd(),
    )
    assert res.output_mp4.is_file()
    assert len(res.repaired_words) >= 320
    assert len(res.script.visual_interrupts) == 3
    assert res.critique is not None and res.critique.approved is True


def test_r2_1_deep_path_remux_subs_and_atomic_fs_avoid_windows_max_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bug R2-1: Compact .rmx_ staging and atomic_fs temp names keep 60-char IDs < 260 chars."""
    from hawedit import atomic_fs
    from hawedit.v8.compiler import (
        DefaultV8SubtitleRenderer,
        VideoGrillReport,
        remux_v8_clip_subtitles,
    )

    # Build a realistic deep nested directory (>= 135 chars) + 58-char YouTube ZARPODCAST clip_id.
    clip_id = "zar-ai-half-episode-lamo-2026-07-08__RO1PmSoqmCM-r01-mc-r2"
    assert len(clip_id) == 58
    deep_dir = tmp_path / "zarpodcast_stress_r2" / "remux_proof" / ("nested_dir_" * 4)
    deep_dir.mkdir(parents=True, exist_ok=True)
    # Target path fits under 260 chars; old double-clip-id staging blew past 290 chars.
    mp4 = deep_dir / f"{clip_id}.v8.mp4"
    assert len(str(mp4)) < 250

    clean_base = deep_dir / f"{clip_id}.v8.clean.mp4"
    mp4.write_bytes(b"orig-live-mp4")
    clean_base.write_bytes(b"orig-clean-base")
    words_json = deep_dir / f"{clip_id}.words.json"
    director_json = deep_dir / f"{clip_id}.director.json"
    script = DirectorScript(
        clip_id=clip_id,
        hook_title_ckb="کۆمپیوتەر دەبێتە پارچە کاغەزێک",
        caption_beats=(CaptionBeat((0, 1), 0),),
    )
    atomic_fs.write_text_atomic(director_json, script.to_json(indent=2) + "\n")
    atomic_fs.write_text_atomic(
        words_json,
        json.dumps(
            {
                "clip_id": clip_id,
                "duration_ms": 2_000,
                "fps": 25.0,
                "width": 1080,
                "height": 1920,
                "sub_engine": "skia",
                "style_preset": "viral_gold",
                "platform_profile": "reels",
                "clean_base_mp4": clean_base.name,
                "hook_title_ckb": script.hook_title_ckb,
                "source_width": 1920,
                "source_height": 1080,
                "hook_y_top_px": 140.0,
                "hard_breaks_ms": [],
                "split_screen_windows_ms": [],
                "protected_boxes_ms": [],
                "locked_crops": [],
                "words": [
                    {"idx": 0, "w": "سڵاو", "start_ms": 100, "end_ms": 600, "conf": 0.99},
                    {"idx": 1, "w": "نموونەە", "start_ms": 650, "end_ms": 1400, "conf": 0.92},
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )

    observed_paths: list[Path] = []
    real_atomic_stage = atomic_fs._atomic_staging_path

    def _spy_stage(path: Path) -> Path:
        staged = real_atomic_stage(path)
        observed_paths.append(staged)
        assert len(staged.name) <= 18
        return staged

    monkeypatch.setattr(atomic_fs, "_atomic_staging_path", _spy_stage)

    def _fake_render_overlay(
        _chunks: Any,
        *,
        output_mov_or_mkv: Path,
        **_kw: Any,
    ) -> Path:
        observed_paths.append(output_mov_or_mkv)
        assert output_mov_or_mkv.name == "s.mov"
        output_mov_or_mkv.write_bytes(b"fake-prores-overlay")
        return output_mov_or_mkv

    def _fake_composite(_clean: Path, _ov: Path, out_mp4: Path, **_kw: Any) -> Path:
        observed_paths.append(out_mp4)
        assert out_mp4.name == "s.mp4"
        assert out_mp4.parent.name.startswith(".rmx_")
        out_mp4.write_bytes(b"remuxed-mp4-bytes")
        return out_mp4

    def _fake_grill(video_path: Path, **kw: Any) -> VideoGrillReport:
        srt_arg = kw.get("subtitle_srt_path")
        assert isinstance(srt_arg, Path) and srt_arg.is_file()
        assert srt_arg.name == "s.srt"
        observed_paths.append(srt_arg)
        return VideoGrillReport(
            mp4_path=video_path,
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
            subtitle_p95_cps=12.0,
            subtitle_max_cps=14.0,
            subtitle_min_cue_ms=1300,
        )

    def _fake_cover(_mp4: Path, out_png: Path, **_kw: Any) -> Path:
        observed_paths.append(out_png)
        assert out_png.name == "s.png"
        out_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16)
        return out_png

    monkeypatch.setattr("hawedit.v8.compiler.render_tiktok_overlay_video", _fake_render_overlay)
    monkeypatch.setattr(
        "hawedit.v8.compiler.composite_subtitle_overlay_onto_clean_base", _fake_composite
    )
    monkeypatch.setattr("hawedit.v8.compiler.grill_rendered_v8_video", _fake_grill)
    monkeypatch.setattr("hawedit.v8.delivery_pack.extract_v8_cover_png", _fake_cover)

    # Confirm DefaultV8SubtitleRenderer stages s.ass/s.mov in .rmx_* and keeps every path < 260.
    res = remux_v8_clip_subtitles(
        mp4,
        [WordRepair(1, "نموونەە", "نموونە", "fix")],
        enable_grill=True,
    )
    assert res.mp4_path == mp4
    assert mp4.read_bytes() == b"remuxed-mp4-bytes"
    assert (deep_dir / f"{clip_id}.v8.ass").is_file()
    assert (deep_dir / f"{clip_id}.v8.srt").is_file()
    assert (deep_dir / f"{clip_id}.v8.cover.png").is_file()
    assert (deep_dir / f"{clip_id}.v8.social.zip").is_file()
    assert not list(deep_dir.glob(".rmx_*"))
    assert observed_paths and all(len(str(p)) < 255 for p in observed_paths)
    # Sanity: DefaultV8SubtitleRenderer still uses normal filenames outside remux staging.
    normal_sub = DefaultV8SubtitleRenderer()
    assert normal_sub._stage_stem is None


def test_r2_2_micro_chunk_absorption_pill_glide_snap_grill_srt_and_bit9(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bug R2-2: Zero <160ms flash cues, fast-word pill snap, real SRT grill, & Bit 9 gate."""
    import importlib.util
    import subprocess
    import sys
    from itertools import pairwise

    from hawedit.v8 import compiler as compiler_mod
    from hawedit.v8.styles import get_client_style_preset
    from hawedit.v8.tiktok_subs import (
        ViralCaptionChunk,
        ViralCaptionWord,
        _active_word_state,
        _LaidOutChunk,
        _LaidOutWord,
        _ShapedWord,
        pace_viral_captions,
        pill_glide_progress,
    )

    # (a) 40 ms 2-word flash cue ('1' 20ms + '2' 20ms) between 2-word chunks + 140ms orphan cue.
    words = (
        Word("ئەڵێین", 0, 260, 0.96),
        Word("لێرە", 270, 560, 0.96),
        Word("1", 560, 580, 0.92),
        Word("2", 580, 600, 0.92),
        Word("پارچە", 600, 920, 0.96),
        Word("کاغەزە", 930, 1280, 0.96),
        Word("بە", 1320, 1390, 0.95),
        Word("2", 1390, 1460, 0.95),
        Word("سەد", 1460, 1780, 0.96),
        Word("پەنجا.", 1790, 2200, 0.97),
    )
    paced = pace_viral_captions(words, duration_ms=2_400)
    assert [w.text for c in paced for w in c.words] == [w.w for w in words]
    for ch in paced:
        assert 1 <= len(ch.words) <= 3
        assert ch.end_ms - ch.start_ms >= 180, f"Flash cue survived pacing: {ch}"
    for prev, nxt in pairwise(paced):
        assert prev.end_ms <= nxt.start_ms

    # Hard breaks are strictly respected even around micro-chunks.
    hb_words = (
        Word("سەرەتا", 0, 320, 0.98),
        Word("تەواو", 330, 500, 0.98),
        Word("1", 520, 560, 0.95),
        Word("دوای", 560, 900, 0.98),
    )
    hb_paced = pace_viral_captions(hb_words, duration_ms=1_200, hard_breaks_ms=(510,))
    assert hb_paced[0].end_ms <= 520
    assert "1" not in hb_paced[0].text
    assert hb_paced[1].text.startswith("1") and hb_paced[1].end_ms - hb_paced[1].start_ms >= 300

    # (b) pill_glide_progress snaps to 1.0 for word_dur_ms < 80 ms and caps to 0.45 * word_dur_ms.
    assert pill_glide_progress(5.0, word_dur_ms=20.0) == pytest.approx(1.0)
    assert pill_glide_progress(1.0, word_dur_ms=79.0) == pytest.approx(1.0)
    assert pill_glide_progress(45.0, word_dur_ms=100.0) == pytest.approx(1.0)
    assert 0.0 < pill_glide_progress(20.0, word_dur_ms=100.0) < 1.0
    assert pill_glide_progress(30.0) < 1.0  # default (word_dur_ms=None) preserves 60 ms curve

    # _active_word_state locks the pill directly on a 20 ms word instead of mid-glide!
    w0 = ViralCaptionWord(0, "1", 100, 120)
    w1 = ViralCaptionWord(1, "2", 120, 140)
    ch_fast = ViralCaptionChunk(words=(w0, w1), start_ms=100, end_ms=140)
    dummy_shape = _ShapedWord(
        blob=None, advance_px=40.0, ink_left=0.0, ink_top=-50.0, ink_right=40.0, ink_bottom=10.0
    )
    lw0 = _LaidOutWord(
        word=w0, shaped=dummy_shape, x_origin=500.0, pill_left=490.0, pill_right=540.0
    )
    lw1 = _LaidOutWord(
        word=w1, shaped=dummy_shape, x_origin=420.0, pill_left=410.0, pill_right=460.0
    )
    lay = _LaidOutChunk(
        chunk=ch_fast,
        words=(lw0, lw1),
        baseline_y=1380.0,
        pill_top=1320.0,
        pill_bottom=1420.0,
        center_x=475.0,
        center_y=1370.0,
        font_size_px=90.0,
    )
    active_i, p_left, p_right, *_ = _active_word_state(
        lay, 125.0, get_client_style_preset("viral_gold")
    )
    assert active_i == 1
    assert p_left == pytest.approx(lw1.pill_left)
    assert p_right == pytest.approx(lw1.pill_right)

    # (c) Forensic grill catches a 40ms / 75 CPS flash cue directly from .v8.srt!
    mp4 = tmp_path / "flash.v8.mp4"
    mp4.write_bytes(b"\x00" * 64)
    bad_srt = tmp_path / "flash.v8.srt"
    bad_srt.write_text(
        "1\n00:00:00,000 --> 00:00:00,800\nسڵاو هاوڕێیان\n\n"
        "2\n00:00:00,800 --> 00:00:00,840\n1 2\n\n"
        "3\n00:00:00,840 --> 00:00:01,800\nپارچە کاغەزە\n",
        encoding="utf-8",
    )
    fake_frames = bytes([128] * (compiler_mod._GRILL_SCAN_W * compiler_mod._GRILL_SCAN_H * 4))
    audio_stderr = 'Peak level dB: -1.500000\nFlat factor: 0.000000\n{"input_lra" : "3.20"}\n'

    def _fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[Any]:
        if any("rawvideo" in str(a) for a in cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout=fake_frames, stderr=b"")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=audio_stderr)

    monkeypatch.setattr(compiler_mod, "probe_duration_ms", lambda *_a, **_k: 2_000)
    monkeypatch.setattr(compiler_mod, "frame_rate", lambda *_a, **_k: 25.0)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    bad_report = compiler_mod.grill_rendered_v8_video(
        mp4, ffmpeg=Path("ffmpeg"), subtitle_srt_path=bad_srt
    )
    assert bad_report.passed is False
    assert bad_report.subtitle_min_cue_ms == 40
    assert bad_report.subtitle_max_cps == pytest.approx(75.0)
    assert any("subtitle_flash_cue" in d for d in bad_report.defects)
    assert any("subtitle_extreme_cps" in d for d in bad_report.defects)

    # compile_v8_clip passes the exact rendered sub_art.chunks to grill (never re-paced by seams).
    captured_grill_chunks: list[tuple[Any, ...]] = []

    def _spy_grill(video_path: Path, **kw: Any) -> compiler_mod.VideoGrillReport:
        captured_grill_chunks.append(tuple(kw.get("subtitle_chunks") or ()))
        return compiler_mod.VideoGrillReport(
            mp4_path=video_path,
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
            subtitle_p95_cps=12.0,
            subtitle_max_cps=14.0,
            subtitle_min_cue_ms=500,
        )

    sentinel_chunks = (
        ViralCaptionChunk(
            words=(ViralCaptionWord(0, "تاقی", 100, 900),),
            start_ms=100,
            end_ms=900,
        ),
    )

    class _ExactChunkSub:
        def render_subtitles(self, **kw: Any) -> SubtitleArtifact:
            ass = kw["out_dir"] / f"{kw['script'].clip_id}.v8.ass"
            ass.write_text("[Script Info]\n", encoding="utf-8")
            return SubtitleArtifact(
                engine="skia",
                ass_path=ass,
                chunk_count=len(sentinel_chunks),
                chunks=sentinel_chunks,
            )

    src_exact = tmp_path / "exact_src.mp4"
    src_exact.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    exact_words = (Word("سڵاو", 100, 600, 0.99), Word("تاقی", 650, 1200, 0.99))
    dummy_wav = tmp_path / "exact.wav"
    dummy_wav.write_bytes(b"RIFF")

    from hawedit.visual_saliency import VisualSaliencyTimeline

    monkeypatch.setattr(compiler_mod, "grill_rendered_v8_video", _spy_grill)
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_k: VisualSaliencyTimeline((), (), (), (), ("test",)),
    )
    monkeypatch.setattr(
        compiler_mod,
        "_prepare_real_timeline",
        lambda **_kw: compiler_mod._PreparedTimeline(
            source_width=1920,
            source_height=1080,
            source_fps=25.0,
            effective_duration_ms=2_000,
            effective_words=exact_words,
            raw_shot_cuts_ms=(),
            effective_shot_cuts_ms=(),
            effective_jump_cuts_ms=(),
            silence_plan=None,
            assembly_spans=None,
            clip_wav_path=dummy_wav,
            proxy_mp4_path=src_exact,
            director_proxy_mp4=None,
        ),
    )
    monkeypatch.setattr(
        compiler_mod.DefaultV8ClipRenderer,
        "render_clip_media",
        lambda _self, **kw: (
            kw["output_mp4"].write_bytes(b"\x00\x00\x00\x18ftypmp42exact"),
            kw["output_mp4"],
        )[1],
    )
    compile_v8_clip(
        source_mp4=src_exact,
        clip_id="grill-exact-chunks",
        clip_in_ms=0,
        clip_out_ms=2_000,
        words=exact_words,
        out_dir=tmp_path / "exact_out",
        config=V8CompileConfig(
            enable_asd=False,
            enable_critique=False,
            enable_grill=True,
            enable_local_vlm=False,
        ),
        director=_StubDirector(
            DirectorScript(
                clip_id="grill-exact-chunks",
                hook_title_ckb="سڵاو تاقی",
            )
        ),
        subtitle_renderer=_ExactChunkSub(),
        clip_renderer=None,
    )
    assert captured_grill_chunks == [sentinel_chunks]

    # (d) Bit 9 stress monitor catches the 40 ms / 75 CPS SRT flash cue even if grill JSON lied!
    mon_path = (
        Path(__file__).resolve().parents[1]
        / ".agents"
        / "skills"
        / "hawedit-zarpodcast-stress-test"
        / "scripts"
        / "hawedit_stress_monitor.py"
    )

    spec = importlib.util.spec_from_file_location("hawedit_stress_monitor_test", mon_path)
    assert spec is not None and spec.loader is not None
    mon_mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mon_mod)
    spec.loader.exec_module(mon_mod)

    clean_grill = {
        "subtitle_p95_cps": 23.81,
        "subtitle_max_cps": 28.57,
        "trailing_cuts": [],
    }
    words_meta = {"sub_engine": "skia"}
    bit9_bad = mon_mod._check_bit_9_subtitles_rtl_pacing(
        clean_grill,
        words_meta,
        srt_path=bad_srt,
        ass_path=tmp_path / "missing.v8.ass",
        require_client_pack=True,
    )
    assert bit9_bad.passed is False
    assert bit9_bad.details["srt_min_cue_ms"] == 40
    assert bit9_bad.details["srt_max_cps"] == pytest.approx(75.0)
    assert "flash-cue floor" in bit9_bad.summary
    assert "45.0 CPS" in bit9_bad.summary

    good_srt = tmp_path / "good.v8.srt"
    good_srt.write_text(
        "1\n00:00:00,000 --> 00:00:00,800\nسڵاو هاوڕێیان\n\n"
        "2\n00:00:00,800 --> 00:00:01,500\nپارچە کاغەزە\n",
        encoding="utf-8",
    )
    bit9_ok = mon_mod._check_bit_9_subtitles_rtl_pacing(
        clean_grill,
        words_meta,
        srt_path=good_srt,
        ass_path=tmp_path / "missing.v8.ass",
        require_client_pack=True,
    )
    assert bit9_ok.passed is True
    assert bit9_ok.details["srt_min_cue_ms"] == 700
    assert bit9_ok.details["srt_max_cps"] <= 45.0


def test_r2_3_sorani_spoken_numeral_repair_and_numeric_guards() -> None:
    """Bug R2-3: Repair spoken 1/2 + Kurdish measure collocates without mutating badges/decimals."""
    from hawedit.caption_polish import repair_kurdish_asr_orthography
    from hawedit.sentences import Sentence

    raw = [
        "بە",
        "1",
        "پارچە",
        "بە",
        "2",
        "سەد",
        "تەنها",
        "1",
        "دۆلار",
        "و",
        "2",
        "ملیۆن",
        "1",
        "کەسێک",
        "لە",
        "1",
        "ساڵ",
        "بۆ",
        "2",
        "خاڵ",
        "١",
        "مەتر",
        "٢",
        "هەزار",
    ]
    sent = Sentence(
        words=tuple(Word(tok, i * 200, i * 200 + 180, 0.95) for i, tok in enumerate(raw)),
        complete=True,
    )
    repaired, count = repair_kurdish_asr_orthography((sent,))
    assert count == 9
    assert [w.w for w in repaired[0].words] == [
        "بە",
        "یەک",
        "پارچە",
        "بە",
        "دوو",
        "سەد",
        "تەنها",
        "یەک",
        "دۆلار",
        "و",
        "دوو",
        "ملیۆن",
        "یەک",
        "کەسێک",
        "لە",
        "یەک",
        "ساڵ",
        "بۆ",
        "دوو",
        "خاڵ",
        "یەک",
        "مەتر",
        "دوو",
        "هەزار",
    ]
    # Exact 1:1 timestamp preservation & idempotency.
    for orig, rep in zip(sent.words, repaired[0].words, strict=True):
        assert (rep.start_ms, rep.end_ms, rep.conf) == (orig.start_ms, orig.end_ms, orig.conf)
    repaired2, count2 = repair_kurdish_asr_orthography(repaired)
    assert count2 == 0 and repaired2 == repaired

    # Never mutate multi-digit numbers, decimals, currency badges, '1.', or isolated digits.
    guards = [
        "10",
        "دۆلار",
        "2025",
        "ساڵ",
        "100",
        "پارچە",
        "1.5",
        "مەتر",
        "$1",
        "دۆلار",
        "1.",
        "پارچە",
        "ژمارە",
        "1",
        "بەشی",
        "2",
    ]
    guard_sent = Sentence(
        words=tuple(Word(tok, i * 200, i * 200 + 180, 0.95) for i, tok in enumerate(guards)),
        complete=True,
    )
    unchanged, unchanged_cnt = repair_kurdish_asr_orthography((guard_sent,))
    assert unchanged_cnt == 0
    assert unchanged[0] == guard_sent


def test_r3_2_split_screen_hard_breaks_y_snap_and_skia_insight_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bug R3-2 + R3-3: Split-screen cuts enter hard_breaks_ms, >=80ms overlap snaps to y=960,
    and skia --show-cards emits a grounded solo-shot insight card when stat cards fall in split."""
    from hawedit.v8 import compiler as compiler_mod
    from hawedit.v8.compiler import (
        DefaultV8SubtitleRenderer,
        _merge_split_hard_breaks,
        remux_v8_clip_subtitles,
    )
    from hawedit.v8.tiktok_subs import (
        ViralCaptionChunk,
        ViralCaptionWord,
        _resolve_chunk_y_center,
        build_viral_tiktok_ass,
        pace_viral_captions,
    )
    from hawedit.v8.visual_aware import ShotVisualProfile
    from hawedit.visual_saliency import VisualSaliencyTimeline, resolve_chunk_safe_y_centers

    # 1. Exact R3 geometry: split_screen_windows_ms boundaries merge into hard_breaks_ms
    #    and split 'کاغەزی تەنک' (9154..9890) cleanly from 'پارچە' (9955..10315) at 9960 ms!
    merged_hb = _merge_split_hard_breaks(
        (2_424,),
        ((9_960, 16_280), (26_680, 35_244)),
        35_244,
    )
    assert merged_hb == (2_424, 9_960, 16_280, 26_680)

    r3_words = (
        Word("کاغەزی", 9_154, 9_540, 0.98),
        Word("تەنک", 9_560, 9_890, 0.98),
        Word("پارچە", 9_955, 10_315, 0.98),
        Word("بچووکە", 10_340, 10_820, 0.98),
    )
    split_paced = pace_viral_captions(r3_words, duration_ms=18_000, hard_breaks_ms=merged_hb)
    assert split_paced[0].text == "کاغەزی تەنک"
    assert split_paced[0].end_ms <= 9_960
    assert split_paced[1].text.startswith("پارچە")
    assert split_paced[1].start_ms >= 9_955
    for ch in split_paced:
        assert not (ch.start_ms < 9_960 < ch.end_ms), f"Chunk straddled split cut: {ch}"

    # 2. Midpoint/majority-overlap split-screen Y-snap: a chunk whose midpoint or >=50% duration
    #    falls inside (9960, 16280) snaps to y=960 across Skia, visual_saliency, & ASS, while
    #    brief boundary grazes (<50% overlap, midpoint outside split) stay at solo y=1380.
    straddle_majority = ViralCaptionChunk(
        words=(
            ViralCaptionWord(0, "کاغەزی", 9_700, 9_960),
            ViralCaptionWord(1, "تەنک", 9_960, 10_240),
            ViralCaptionWord(2, "پارچە", 10_250, 10_600),
        ),
        start_ms=9_700,
        end_ms=10_600,
    )
    splits = ((9_960, 16_280),)
    assert (
        _resolve_chunk_y_center(
            straddle_majority,
            y_center_px=1380,
            height=1920,
            duration_ms=35_244,
            has_end_card=False,
            split_screen_windows_ms=splits,
        )
        == 960
    )
    assert resolve_chunk_safe_y_centers(
        (straddle_majority,),
        y_center_px=1380,
        height=1920,
        duration_ms=35_244,
        has_end_card=False,
        split_screen_windows_ms=splits,
        protected_boxes_ms=((0, 1_000, 100, 200),),
    ) == (960,)
    ass_txt = build_viral_tiktok_ass(
        (straddle_majority,),
        clip_duration_ms=35_244,
        split_screen_windows_ms=splits,
    )
    assert r"\an5\pos(540,960)" in ass_txt

    # Brief grazes (85 ms / 20 ms / 0 ms) do NOT hijack solo captions onto the split seam.
    ov_85 = ViralCaptionChunk(
        words=(ViralCaptionWord(0, "باشە", 9_060, 10_045),), start_ms=9_060, end_ms=10_045
    )
    ov_20 = ViralCaptionChunk(
        words=(ViralCaptionWord(0, "باشە", 9_060, 9_980),), start_ms=9_060, end_ms=9_980
    )
    ov_0 = ViralCaptionChunk(
        words=(ViralCaptionWord(0, "باشە", 9_060, 9_960),), start_ms=9_060, end_ms=9_960
    )
    assert (
        _resolve_chunk_y_center(
            ov_85,
            y_center_px=1380,
            height=1920,
            duration_ms=20_000,
            has_end_card=False,
            split_screen_windows_ms=splits,
        )
        == 1380
    )
    assert (
        _resolve_chunk_y_center(
            ov_20,
            y_center_px=1380,
            height=1920,
            duration_ms=20_000,
            has_end_card=False,
            split_screen_windows_ms=splits,
        )
        == 1380
    )
    assert (
        _resolve_chunk_y_center(
            ov_0,
            y_center_px=1380,
            height=1920,
            duration_ms=20_000,
            has_end_card=False,
            split_screen_windows_ms=splits,
        )
        == 1380
    )

    # 3. remux_v8_clip_subtitles merges split_screen_windows_ms into hard_breaks_ms automatically.
    rmx_dir = tmp_path / "rmx_split"
    rmx_dir.mkdir()
    cid = "split-rmx-01"
    mp4 = rmx_dir / f"{cid}.v8.mp4"
    clean = rmx_dir / f"{cid}.v8.clean.mp4"
    mp4.write_bytes(b"live")
    clean.write_bytes(b"clean")
    (rmx_dir / f"{cid}.director.json").write_text(
        DirectorScript(clip_id=cid, hook_title_ckb="تاقیکردنەوە").to_json(), encoding="utf-8"
    )
    (rmx_dir / f"{cid}.words.json").write_text(
        json.dumps(
            {
                "clip_id": cid,
                "duration_ms": 20_000,
                "fps": 25.0,
                "width": 1080,
                "height": 1920,
                "sub_engine": "skia",
                "style_preset": "viral_gold",
                "platform_profile": "reels",
                "clean_base_mp4": clean.name,
                "hook_title_ckb": "تاقیکردنەوە",
                "source_width": 1920,
                "source_height": 1080,
                "hook_y_top_px": 140.0,
                "cold_open_end_ms": 2_424,
                "hard_breaks_ms": [2_424],
                "split_screen_windows_ms": [[9_960, 16_280]],
                "protected_boxes_ms": [],
                "locked_crops": [],
                "words": [
                    {"idx": 0, "w": "کاغەزی", "start_ms": 9_154, "end_ms": 9_540, "conf": 0.98},
                    {"idx": 1, "w": "تەنکە", "start_ms": 9_560, "end_ms": 9_890, "conf": 0.98},
                    {"idx": 2, "w": "پارچە", "start_ms": 9_955, "end_ms": 10_315, "conf": 0.98},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    seen_rmx_breaks: list[tuple[int, ...]] = []

    def _spy_rmx_sub(
        self: DefaultV8SubtitleRenderer,
        *,
        words: Any,
        script: DirectorScript,
        clip_duration_ms: int,
        out_dir: Path,
        engine: Any,
    ) -> SubtitleArtifact:
        seen_rmx_breaks.append(self._hard_breaks_ms)
        ch = pace_viral_captions(
            words, duration_ms=clip_duration_ms, hard_breaks_ms=self._hard_breaks_ms
        )
        ov = out_dir / "s.mov"
        ov.write_bytes(b"ov")
        ass = out_dir / "s.ass"
        ass.write_text("[Script Info]\n", encoding="utf-8")
        return SubtitleArtifact(
            engine=engine, ass_path=ass, overlay_path=ov, chunk_count=len(ch), chunks=ch
        )

    monkeypatch.setattr(DefaultV8SubtitleRenderer, "render_subtitles", _spy_rmx_sub)
    monkeypatch.setattr(
        "hawedit.v8.compiler.composite_subtitle_overlay_onto_clean_base",
        lambda _c, _ov, out, **_kw: (out.write_bytes(b"new-mp4"), out)[1],
    )
    monkeypatch.setattr(
        "hawedit.v8.delivery_pack.extract_v8_cover_png",
        lambda _m, png, **_kw: (png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16), png)[1],
    )
    remux_v8_clip_subtitles(
        mp4,
        [WordRepair(1, "تەنکە", "تەنک", "fix")],
        enable_grill=False,
    )
    assert seen_rmx_breaks == [(2_424, 9_960, 16_280)]
    persisted_hb = json.loads((rmx_dir / f"{cid}.words.json").read_text(encoding="utf-8"))[
        "hard_breaks_ms"
    ]
    assert persisted_hb == [2_424, 9_960, 16_280]

    # 4. Bonus R3-3: On skia + --show-cards, when stat_card lands inside 50/50 split-screen
    #    (suppressed by split_screen_active), grounded solo-shot insight fallback populates a card!
    import wave

    src_r3 = tmp_path / "r3_src.mp4"
    src_r3.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    wav_r3 = tmp_path / "r3.wav"
    with wave.open(str(wav_r3), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16_000)
        wf.writeframes(b"\x00\x00" * 16_000)
    solo_And_split_words = (
        Word("کۆمپیوتەرەکە", 3_000, 3_600, 0.98),
        Word("دەبێتە", 3_650, 4_100, 0.98),
        Word("پارچە", 4_150, 4_600, 0.98),
        Word("کاغەزێکی", 4_650, 5_200, 0.98),
        Word("زیرەک.", 5_250, 5_800, 0.98),
        Word("تەکنەلۆژیای", 17_000, 17_600, 0.98),
        Word("داهاتوو", 17_650, 18_200, 0.98),
        Word("زانیارییەکان", 18_250, 18_900, 0.98),
        Word("بەخێرایی", 18_950, 19_500, 0.98),
        Word("پەیوەندی", 19_550, 20_100, 0.98),
        Word("دروستدەکات.", 20_150, 20_800, 0.98),
        Word("بە", 31_000, 31_200, 0.98),
        Word("1", 31_220, 31_500, 0.98),
        Word("دۆلار", 31_520, 32_000, 0.98),
    )
    fake_profiles = (
        ShotVisualProfile(
            start_ms=0,
            end_ms=26_680,
            shot_scale="medium",
            track_ids=(1,),
            dual_active_banter=False,
            hand_motion_energy=0.02,
            safe_overlay_zone="chest",
            split_crops=None,
        ),
        ShotVisualProfile(
            start_ms=26_680,
            end_ms=35_244,
            shot_scale="wide_2shot",
            track_ids=(1, 2),
            dual_active_banter=True,
            hand_motion_energy=0.02,
            safe_overlay_zone="chest",
            split_crops=((100, 100, 600, 533), (900, 100, 600, 533)),
        ),
    )

    class _FakeOfflineDir:
        def direct_clip(self, **kw: Any) -> DirectorScript:
            return DirectorScript(
                clip_id=kw["clip_id"],
                hook_title_ckb="کۆمپیوتەرەکە دەبێتە پارچە کاغەزێکی زیرەک",
                visual_interrupts=(VisualInterrupt(31_000, 33_500, "1 | بە یەک دۆلار", "chest"),),
            )

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            return CritiqueVerdict(approved=True, score=95.0)

    monkeypatch.setattr(
        compiler_mod,
        "_prepare_real_timeline",
        lambda **_kw: compiler_mod._PreparedTimeline(
            source_width=1920,
            source_height=1080,
            source_fps=25.0,
            effective_duration_ms=35_244,
            effective_words=solo_And_split_words,
            raw_shot_cuts_ms=(26_680,),
            effective_shot_cuts_ms=(26_680,),
            effective_jump_cuts_ms=(),
            silence_plan=None,
            assembly_spans=None,
            clip_wav_path=wav_r3,
            proxy_mp4_path=src_r3,
            director_proxy_mp4=None,
        ),
    )
    monkeypatch.setattr(compiler_mod, "create_director_brain", lambda *_a, **_k: _FakeOfflineDir())
    monkeypatch.setattr(
        compiler_mod, "analyze_shot_visual_profiles", lambda *_a, **_k: fake_profiles
    )
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_k: VisualSaliencyTimeline((), (), (), (), ("test",)),
    )
    monkeypatch.setattr(
        compiler_mod.DefaultV8ClipRenderer,
        "render_clip_media",
        lambda _self, **kw: (
            kw["output_mp4"].write_bytes(b"\x00\x00\x00\x18ftypmp42skia"),
            kw["output_mp4"],
        )[1],
    )
    monkeypatch.setattr(
        DefaultV8SubtitleRenderer,
        "render_subtitles",
        _spy_rmx_sub,
    )

    def _fake_plan_crops(self: Any, **_kw: Any) -> tuple[LockedCropWindow, ...]:
        self.last_proxy_dims = (640, 360)
        return (
            LockedCropWindow(0, 26_680, 960, 360, 220, 1),
            LockedCropWindow(26_680, 35_244, 960, 360, 220, 2),
        )

    monkeypatch.setattr(compiler_mod, "preflight_asd_onnx", lambda *_a, **_k: None)
    monkeypatch.setattr(
        compiler_mod.DefaultV8ActiveSpeakerTracker,
        "plan_locked_crops",
        _fake_plan_crops,
    )

    r3_res = compile_v8_clip(
        source_mp4=src_r3,
        clip_id="r3-skia-cards",
        clip_in_ms=0,
        clip_out_ms=35_244,
        words=solo_And_split_words,
        out_dir=tmp_path / "r3_skia_out",
        config=V8CompileConfig(
            sub_engine="skia",
            show_cards=True,
            show_hook_banner=True,
            enable_asd=True,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
        ),
        director=None,
        speaker_tracker=None,
        clip_renderer=None,
    )
    assert len(r3_res.script.visual_interrupts) == 1
    vi = r3_res.script.visual_interrupts[0]
    assert "خاڵی سەرەکی |" in vi.text_ckb
    assert vi.end_ms <= 26_680  # Strictly on solo shot, never inside [26680, 35244] split-screen!
    out_wdoc = json.loads(
        (tmp_path / "r3_skia_out" / "r3-skia-cards.words.json").read_text(encoding="utf-8")
    )
    assert 26_680 in out_wdoc["hard_breaks_ms"]


def test_d414_hard_break_micro_orphan_and_zero_deadzone_split_y_snap() -> None:
    """D-414 #334 Bugs 1 & 2: zero <160 ms flash cues at hard breaks & zero 1..79 ms Y dead zone."""
    from hawedit.v8.tiktok_subs import (
        _resolve_chunk_y_center,
        build_viral_tiktok_ass,
        pace_viral_captions,
    )
    from hawedit.visual_saliency import resolve_chunk_safe_y_centers

    # Repro 1a-i: hold_ceiling at hard_breaks_ms=(3008,) must rebalance 'بۆ' (never 138 ms flash).
    repro_1a_i = pace_viral_captions(
        [
            Word("و", 2_178, 2_286, 0.95),
            Word("و", 2_306, 2_394, 0.95),
            Word("ئێستا", 2_544, 2_870, 0.95),
            Word("بۆ", 2_870, 2_997, 0.95),
            Word("دەتوانین", 3_077, 3_468, 0.95),
            Word("بڵێین", 3_488, 3_916, 0.95),
        ],
        duration_ms=5_000,
        hard_breaks_ms=(3_008,),
    )
    assert all((c.end_ms - c.start_ms) >= 160 for c in repro_1a_i), repro_1a_i
    assert all(not (c.start_ms < 3_008 < c.end_ms) for c in repro_1a_i), repro_1a_i

    # Repro 1a-ii: power_word_indices={0}, hard_breaks_ms=(4502,) must absorb 'بە' (never 123 ms).
    repro_1a_ii = pace_viral_captions(
        [
            Word("دەتوانین", 3_824, 4_359, 0.95),
            Word("بە", 4_379, 4_483, 0.95),
            Word("سەرسوڕهێنەرە", 4_633, 5_158, 0.95),
        ],
        duration_ms=6_000,
        power_word_indices={0},
        hard_breaks_ms=(4_502,),
    )
    assert all((c.end_ms - c.start_ms) >= 160 for c in repro_1a_ii), repro_1a_ii
    assert all(not (c.start_ms < 4_502 < c.end_ms) for c in repro_1a_ii), repro_1a_ii

    # Repro 1b: near_break snap at 9960 ms must absorb 'کێیە؟' into 'منم' (never 145 ms flash).
    repro_1b = pace_viral_captions(
        [
            Word("ئەمە", 9_200, 9_750, 0.95),
            Word("کێیە؟", 9_925, 10_040, 0.95),
            Word("منم", 10_105, 10_500, 0.95),
        ],
        duration_ms=12_000,
        hard_breaks_ms=(9_960,),
    )
    assert all((c.end_ms - c.start_ms) >= 160 for c in repro_1b), repro_1b
    assert repro_1b[0].end_ms <= 9_960
    assert repro_1b[1].start_ms >= 9_960

    # Repro 2a (Exit 65 ms graze) & Repro 2b (Entry 55 ms graze) stay at solo y=1420;
    # majority-inside split chunks snap to y=960 when clear and shift off 960 on dual obstacles.
    splits = ((9_960, 15_000),)
    repro_2a_graze = pace_viral_captions(
        [Word("کۆمپیوتەرەکە", 14_935, 15_600, 0.95)],
        duration_ms=20_000,
        hard_breaks_ms=(9_960, 15_000),
    )
    repro_2b_graze = pace_viral_captions(
        [Word("کۆمپیوتەرەکە", 9_350, 10_015, 0.95)],
        duration_ms=20_000,
        hard_breaks_ms=(9_960, 15_000),
    )
    for graze_seq in (repro_2a_graze, repro_2b_graze):
        assert len(graze_seq) == 1
        assert (
            _resolve_chunk_y_center(
                graze_seq[0],
                y_center_px=1420,
                height=1920,
                duration_ms=20_000,
                has_end_card=False,
                split_screen_windows_ms=splits,
            )
            == 1420
        )

    repro_2a = pace_viral_captions(
        [Word("کۆمپیوتەرەکە", 14_500, 15_200, 0.95)],
        duration_ms=20_000,
        hard_breaks_ms=(9_960, 15_000),
    )
    repro_2b = pace_viral_captions(
        [Word("کۆمپیوتەرەکە", 9_800, 10_400, 0.95)],
        duration_ms=20_000,
        hard_breaks_ms=(9_960, 15_000),
    )
    for ch_seq in (repro_2a, repro_2b):
        assert len(ch_seq) == 1
        assert (
            _resolve_chunk_y_center(
                ch_seq[0],
                y_center_px=1420,
                height=1920,
                duration_ms=20_000,
                has_end_card=False,
                split_screen_windows_ms=splits,
            )
            == 960
        )
        assert resolve_chunk_safe_y_centers(
            ch_seq,
            y_center_px=1420,
            height=1920,
            duration_ms=20_000,
            has_end_card=False,
            split_screen_windows_ms=splits,
            protected_boxes_ms=((0, 1_000, 100, 200),),
        ) == (960,)
        # When dual-pane faces/obstacles cover the divider (870..1050), shift off y=960 safely.
        shifted_y = _resolve_chunk_y_center(
            ch_seq[0],
            y_center_px=1420,
            height=1920,
            duration_ms=20_000,
            has_end_card=False,
            split_screen_windows_ms=splits,
            face_boxes_ms=((9_000, 16_000, 880, 1_040),),
        )
        assert shifted_y != 960
        assert resolve_chunk_safe_y_centers(
            ch_seq,
            y_center_px=1420,
            height=1920,
            duration_ms=20_000,
            has_end_card=False,
            split_screen_windows_ms=splits,
            avoid_boxes_ms=((9_000, 16_000, 880, 1_040),),
        ) == (shifted_y,)
        ass_str = build_viral_tiktok_ass(
            ch_seq,
            clip_duration_ms=20_000,
            split_screen_windows_ms=splits,
        )
        assert r"\an5\pos(540,960)" in ass_str


def test_d415_fast_model_tiered_routing_and_non_asr_wav_speedup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D-415: --fast-model routes to Gemini secondary passes & transcript skips loudnorm."""
    import hawedit.v8.compiler as compiler_mod
    import hawedit.v8.editorial_polish as polish_mod
    import hawedit.v8.episode as ep_mod

    p_single = build_parser().parse_args(
        [
            "in.mp4",
            "--transcript",
            "t.json",
            "--sentences",
            "0",
            "--out-dir",
            "out",
            "--director",
            "gemini",
            "--director-model",
            "gemini-4-carbon",
            "--fast-model",
            "gemini-4-hydrogen",
        ]
    )
    assert p_single.director_model == "gemini-4-carbon"
    assert p_single.fast_model == "gemini-4-hydrogen"

    p_ep = build_episode_parser().parse_args(
        [
            "ep.mp4",
            "--out-dir",
            "out",
            "--director",
            "gemini",
            "--fast-model",
            "gemini-4-hydrogen",
        ]
    )
    assert p_ep.fast_model == "gemini-4-hydrogen"

    with pytest.raises(V8CompileError, match="fast_model"):
        V8CompileConfig(fast_model="  ")
    with pytest.raises(V8EpisodeError, match="fast_model"):
        V8EpisodeConfig(fast_model="")

    ep_cfg = V8EpisodeConfig(
        director="gemini",
        story_mode="semantic-multicut",
        max_clips=1,
        min_duration_ms=4_000,
        max_duration_ms=12_000,
        overgenerate_candidates=False,
        enable_local_vlm=False,
        director_model="gemini-4-carbon",
        fast_model="gemini-4-hydrogen-custom",
    )
    assert ep_cfg.to_dict()["fast_model"] == "gemini-4-hydrogen-custom"
    ccfg = _build_compile_config(ep_cfg)
    assert ccfg.fast_model == "gemini-4-hydrogen-custom"

    # Verify episode Stage 0 WAV uses normalize=False when transcript_path is pre-supplied,
    # and normalize=True when running ASR, plus verify_story_meaning_preservation gets fast_model.
    src = tmp_path / "ep_fast.mp4"
    src.write_bytes(b"ftypmp42")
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
    wav_out = tmp_path / "stage0.wav"
    _write_test_wav(wav_out, [0] * (16_000 * 7))

    extract_normalize_flags: list[bool] = []
    seen_verify_models: list[tuple[str, str | None]] = []

    def _spy_extract_audio(_src: Path, _dst: Path, **_kw: Any) -> Path:
        extract_normalize_flags.append(bool(_kw.get("normalize", True)))
        return wav_out

    def _spy_verify(_w: Any, r: Any, **kw: Any) -> tuple[Any, MeaningVerificationResult]:
        seen_verify_models.append((str(kw.get("backend")), kw.get("model_id")))
        return (
            r,
            MeaningVerificationResult(
                approved=True,
                restored_drop_indices=(),
                reason_ckb="ok",
                model_id=str(kw.get("model_id") or "gemini-4-hydrogen"),
            ),
        )

    def _stub_clip_compiler(**kwargs: Any) -> V8CompileResult:
        cid = str(kwargs["clip_id"])
        return compile_v8_clip(
            source_mp4=src,
            clip_id=cid,
            clip_in_ms=0,
            clip_out_ms=10_000,
            words=words,
            out_dir=Path(kwargs["out_dir"]),
            config=V8CompileConfig(
                director_backend="offline",
                enable_asd=False,
                enable_critique=False,
                enable_grill=False,
                enable_local_vlm=False,
            ),
            director=_StubDirector(_sample_script(cid)),
            subtitle_renderer=_StubSubtitles(),
            clip_renderer=_StubRenderer(),
        )

    def _fake_cover(_mp4: Path, out_png: Path, _at_s: float) -> Path:
        out_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
        return out_png

    recipe = MultiCutStoryRecipe(
        story_id="story-fast-1",
        hook_title_ckb="ئەزانی مۆدێلی کوردی چۆنە؟",
        keep_spans=(WordSpan(start_word_idx=0, end_word_idx=5, role="hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="ok",
        viral_score=9.0,
    )
    monkeypatch.setattr(ep_mod, "find_ffmpeg", lambda: Path("ffmpeg"))
    monkeypatch.setattr(ep_mod, "probe_duration_ms", lambda *_a, **_kw: 10_000)
    monkeypatch.setattr(ep_mod, "extract_audio", _spy_extract_audio)
    monkeypatch.setattr(ep_mod, "refine_story_pruning", lambda _w, r, **_kw: r)
    monkeypatch.setattr(ep_mod, "verify_story_meaning_preservation", _spy_verify)

    compile_v8_episode(
        source=src,
        out_dir=tmp_path / "ep_out_gemini",
        transcript_path=tr_path,
        config=ep_cfg,
        story_recipes=(recipe,),
        clip_compiler=_stub_clip_compiler,
        cover_extractor=_fake_cover,
    )
    assert extract_normalize_flags == [False]
    assert seen_verify_models == [("gemini", "gemini-4-hydrogen-custom")]

    # On local-omni + asr_runner (no transcript_path), normalize=True and director_model is used.
    compile_v8_episode(
        source=src,
        out_dir=tmp_path / "ep_out_omni",
        use_omni_asr=True,
        asr_runner=lambda _s, _w: (words, tr_path),
        config=V8EpisodeConfig(
            director="local-omni",
            story_mode="semantic-multicut",
            max_clips=1,
            min_duration_ms=4_000,
            max_duration_ms=12_000,
            overgenerate_candidates=False,
            enable_local_vlm=False,
            director_model="qwen-local-7b",
            fast_model="ignored-on-local-omni",
        ),
        story_recipes=(recipe,),
        clip_compiler=_stub_clip_compiler,
        cover_extractor=_fake_cover,
    )
    assert extract_normalize_flags == [False, True]
    assert seen_verify_models[-1] == ("local-omni", "qwen-local-7b")

    # Verify compiler.py passes fast_model into create_director_brain and polish_clip_editorial_ckb.
    seen_brain_fast: list[str | None] = []
    seen_polish_models: list[tuple[str, str | None]] = []

    class _BrainStub:
        def direct_clip(self, **kw: Any) -> DirectorScript:
            return DirectorScript(clip_id=kw["clip_id"], hook_title_ckb="ئەزانی مۆدێلی کوردی چۆنە؟")

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            return CritiqueVerdict(approved=True, score=95.0)

    def _spy_create_brain(backend: str, **kw: Any) -> Any:
        _ = backend
        seen_brain_fast.append(kw.get("fast_model"))
        return _BrainStub()

    def _spy_polish(*_a: Any, **kw: Any) -> Any:
        seen_polish_models.append((str(kw.get("backend")), kw.get("model_id")))
        return polish_mod.EditorialPolishResult(
            hook_title_ckb="ئەزانی مۆدێلی کوردی چۆنە؟",
            hook_synthesized=True,
            insight_interrupts=(),
            word_repairs=(),
            visual_cues=(),
        )

    monkeypatch.setattr(
        compiler_mod,
        "_prepare_real_timeline",
        lambda **_kw: compiler_mod._PreparedTimeline(
            source_width=1920,
            source_height=1080,
            source_fps=25.0,
            effective_duration_ms=10_000,
            effective_words=words,
            raw_shot_cuts_ms=(),
            effective_shot_cuts_ms=(),
            effective_jump_cuts_ms=(),
            silence_plan=None,
            assembly_spans=None,
            clip_wav_path=wav_out,
            proxy_mp4_path=src,
            director_proxy_mp4=None,
        ),
    )
    monkeypatch.setattr(compiler_mod, "create_director_brain", _spy_create_brain)
    monkeypatch.setattr(polish_mod, "polish_clip_editorial_ckb", _spy_polish)
    from hawedit.visual_saliency import VisualSaliencyTimeline

    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_k: VisualSaliencyTimeline((), (), (), (), ("test",)),
    )
    monkeypatch.setattr(
        compiler_mod.DefaultV8ClipRenderer,
        "render_clip_media",
        lambda _self, **kw: (kw["output_mp4"].write_bytes(b"mp4"), kw["output_mp4"])[1],
    )

    for backend_name, d_mod, f_mod in (
        ("gemini", "gemini-4-carbon", None),
        ("gemini", "gemini-4-carbon", "gemini-4-hydrogen-fast"),
        ("local-omni", "qwen-omni-local", "gemini-4-hydrogen-fast"),
    ):
        compile_v8_clip(
            source_mp4=src,
            clip_id=f"fast-{backend_name}-{f_mod or 'def'}",
            clip_in_ms=0,
            clip_out_ms=10_000,
            words=words,
            out_dir=tmp_path / f"out_{backend_name}_{f_mod or 'def'}",
            config=V8CompileConfig(
                director_backend=backend_name,  # type: ignore[arg-type]
                director_model=d_mod,
                fast_model=f_mod,
                enable_asd=False,
                enable_critique=False,
                enable_grill=False,
                enable_local_vlm=False,
            ),
            subtitle_renderer=_StubSubtitles(),
        )
    assert seen_brain_fast == [None, "gemini-4-hydrogen-fast", "gemini-4-hydrogen-fast"]
    assert seen_polish_models == [
        ("gemini", None),
        ("gemini", "gemini-4-hydrogen-fast"),
        ("local-omni", "qwen-omni-local"),
    ]


def test_d415_proxy_reuse_split_snap_medium_closeup_zoom_and_350ms_grill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D-415: single-input proxy reuse, 400ms split-seam snap, 1.09x closeup clamp & 350ms grill."""
    import subprocess as sp_mod

    import hawedit.v8.asd as asd_mod
    import hawedit.v8.broll as broll_mod
    import hawedit.v8.compiler as compiler_mod
    from hawedit.assembly import AssemblySpan
    from hawedit.captions import find_ffmpeg
    from hawedit.sentences import Sentence
    from hawedit.v8.visual_aware import ShotVisualProfile
    from hawedit.visual_saliency import VisualSaliencyTimeline

    # 1. Split-screen 400 ms seam snapping & degenerate sliver removal.
    c_box = (100, 100, 600, 533)
    snapped_splits = compiler_mod._snap_split_windows_to_seams(
        (
            (26_880, 35_000, c_box, c_box),  # 280 ms before 27_160 seam -> snaps start to 27_160
            (36_000, 36_280, c_box, c_box),  # 280 ms sliver onto 36_300 seam -> dropped (< 800 ms)
        ),
        seam_cuts_ms=(27_160, 36_300),
        duration_ms=40_000,
    )
    assert snapped_splits == ((27_160, 35_000, c_box, c_box),)

    # 2. Medium-closeup (0.22 <= face_share < 0.34) clamps <= 1.09x, >= 0.34 forbids,
    #    and stat/insight card extractors receive excluded_windows_ms.
    clamped = compiler_mod._clamp_medium_closeup_camera_moves(
        (
            CameraMove(4_000, 8_000, "punch_cut", 1.14, 1.14, "mc punch"),
            CameraMove(12_000, 15_000, "punch_cut", 1.12, 1.12, "wide punch"),
        ),
        medium_closeup_windows_ms=((0, 10_000),),
    )
    assert clamped[0].scale_start == pytest.approx(1.09)
    assert clamped[0].scale_end == pytest.approx(1.09)
    assert clamped[1].scale_end == pytest.approx(1.12)

    src = tmp_path / "mc_src.mp4"
    src.write_bytes(b"ftypmp42")
    wav = tmp_path / "mc.wav"
    _write_test_wav(wav, [1_500] * (16_000 * 30))
    hook_sentence = ("کۆمپیوتەرەکە", "دەبێتە", "پارچە", "کاغەزێکی", "زیرەک.")
    long_words = tuple(
        Word(hook_sentence[i], i * 450 + 200, i * 450 + 600, 0.98)
        if i < len(hook_sentence)
        else Word("تەکنەلۆژیایە", 4_000 + (i - 5) * 900, 4_000 + (i - 5) * 900 + 750, 0.98)
        for i in range(30)
    )
    seen_stat_excl: list[tuple[tuple[int, int], ...]] = []
    seen_insight_excl: list[tuple[tuple[int, int], ...]] = []

    def _spy_stat(*_a: Any, **kw: Any) -> tuple[VisualInterrupt, ...]:
        seen_stat_excl.append(tuple(kw.get("excluded_windows_ms", ())))
        return ()

    def _spy_insight(*_a: Any, **kw: Any) -> tuple[VisualInterrupt, ...]:
        seen_insight_excl.append(tuple(kw.get("excluded_windows_ms", ())))
        return ()

    class _SplitMoveDir:
        def direct_clip(self, **kw: Any) -> DirectorScript:
            return DirectorScript(
                clip_id=kw["clip_id"],
                hook_title_ckb="کۆمپیوتەرەکە دەبێتە پارچە کاغەزێکی زیرەک",
                # Split-screen move [20000, 28000] gets stripped -> fallback plans 1.08x solo!
                camera_moves=(CameraMove(21_000, 25_000, "punch_cut", 1.12, 1.12, "in split"),),
                caption_beats=(
                    CaptionBeat(word_indices=(8,), power_word_index=8, accent_color="#B8FF2E"),
                ),
            )

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            return CritiqueVerdict(approved=True, score=95.0)

    monkeypatch.setattr(compiler_mod, "extract_kurdish_stat_interrupts", _spy_stat)
    monkeypatch.setattr(compiler_mod, "extract_kurdish_insight_callouts", _spy_insight)
    monkeypatch.setattr(broll_mod, "extract_kurdish_stat_interrupts", _spy_stat)
    monkeypatch.setattr(broll_mod, "extract_kurdish_insight_callouts", _spy_insight)
    monkeypatch.setattr(
        compiler_mod,
        "_prepare_real_timeline",
        lambda **_kw: compiler_mod._PreparedTimeline(
            source_width=1920,
            source_height=1080,
            source_fps=25.0,
            effective_duration_ms=28_000,
            effective_words=long_words,
            raw_shot_cuts_ms=(11_000, 20_000),
            effective_shot_cuts_ms=(11_000, 20_000),
            effective_jump_cuts_ms=(),
            silence_plan=None,
            assembly_spans=None,
            clip_wav_path=wav,
            proxy_mp4_path=src,
            director_proxy_mp4=None,
        ),
    )
    monkeypatch.setattr(compiler_mod, "create_director_brain", lambda *_a, **_k: _SplitMoveDir())
    monkeypatch.setattr(
        compiler_mod,
        "analyze_shot_visual_profiles",
        lambda *_a, **_k: (
            ShotVisualProfile(
                start_ms=0,
                end_ms=20_000,
                shot_scale="closeup",  # 300 / 1080 = 0.278 in [0.22, 0.34) medium-closeup!
                track_ids=(1,),
                dual_active_banter=False,
                hand_motion_energy=0.02,
                safe_overlay_zone="chest",
                split_crops=None,
            ),
            ShotVisualProfile(
                start_ms=20_000,
                end_ms=28_000,
                shot_scale="wide_2shot",
                track_ids=(1, 2),
                dual_active_banter=True,
                hand_motion_energy=0.02,
                safe_overlay_zone="top",
                split_crops=(c_box, c_box),
            ),
        ),
    )
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_k: VisualSaliencyTimeline((), (), (), (), ("test",)),
    )

    def _fake_mc_crops(self: Any, **_kw: Any) -> tuple[LockedCropWindow, ...]:
        self.last_proxy_dims = (640, 360)
        return (
            LockedCropWindow(0, 20_000, 960, 380, 300, 1),  # 300/1080 = 0.278 (< 0.34)
            LockedCropWindow(20_000, 28_000, 960, 380, 220, 2),
        )

    monkeypatch.setattr(compiler_mod, "preflight_asd_onnx", lambda *_a, **_k: None)
    monkeypatch.setattr(
        compiler_mod.DefaultV8ActiveSpeakerTracker,
        "plan_locked_crops",
        _fake_mc_crops,
    )
    monkeypatch.setattr(
        compiler_mod.DefaultV8ClipRenderer,
        "render_clip_media",
        lambda _self, **kw: (kw["output_mp4"].write_bytes(b"mp4"), kw["output_mp4"])[1],
    )

    mc_res = compile_v8_clip(
        source_mp4=src,
        clip_id="d415-mc-zoom",
        clip_in_ms=0,
        clip_out_ms=28_000,
        words=long_words,
        out_dir=tmp_path / "mc_out",
        config=V8CompileConfig(
            show_cards=True,
            show_hook_banner=True,
            enable_asd=True,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
        ),
        subtitle_renderer=_StubSubtitles(),
    )
    assert len(mc_res.script.camera_moves) >= 1
    for mv in mc_res.script.camera_moves:
        assert mv.end_ms <= 20_000
        assert mv.scale_end <= 1.09
    assert seen_stat_excl == [((20_000, 28_000), (0, 3_000))]
    assert len(seen_insight_excl) >= 2
    assert all(ex == ((20_000, 28_000), (0, 3_000)) for ex in seen_insight_excl)

    # 3. Pass 1 assembled proxy reuse: single-input FFmpeg call for cut detect & director proxy.
    proxy_file = tmp_path / "clip_track_proxy.mp4"
    proxy_file.write_bytes(b"proxy640p")
    wav_file = tmp_path / "clip_16k.wav"
    _write_test_wav(wav_file, [0] * 16_000)
    seen_ffmpeg_cmds: list[list[str]] = []

    def _spy_ffmpeg_run(cmd: list[str], **_kw: Any) -> sp_mod.CompletedProcess[Any]:
        seen_ffmpeg_cmds.append(list(cmd))
        if cmd[-1].endswith(".mp4"):
            Path(cmd[-1]).write_bytes(b"director360p")
        return sp_mod.CompletedProcess(
            cmd, 0, stdout="", stderr="[Parsed_showinfo_2] pts_time:1.2\n"
        )

    monkeypatch.setattr(sp_mod, "run", _spy_ffmpeg_run)
    cuts = asd_mod.detect_exact_assembled_cuts_ms(
        src,
        [(10_000, 15_000), (200_000, 205_000)],  # >120s jump would normally open 2 inputs on src!
        fps=25.0,
        ffmpeg=Path("ffmpeg"),
        assembled_proxy_mp4=proxy_file,
    )
    assert cuts == (1_200,)
    assert seen_ffmpeg_cmds[0].count("-i") == 1
    assert str(proxy_file) in seen_ffmpeg_cmds[0]
    assert str(src) not in seen_ffmpeg_cmds[0]

    dir_out = tmp_path / "director_spliced_proxy.mp4"
    s1 = Sentence(words=(Word("سڵاو", 10_000, 11_000, 1.0),), complete=True)
    spans = (
        AssemblySpan(0, 10_000, 15_000, 5_000, (s1,)),
        AssemblySpan(1, 200_000, 205_000, 5_000, (s1,)),
    )
    built = compiler_mod._build_spliced_director_proxy(
        src,
        clip_in_ms=10_000,
        clip_out_ms=205_000,
        silence_plan=None,
        assembly_spans=spans,
        out_mp4=dir_out,
        ffmpeg=Path("ffmpeg"),
        assembled_proxy_mp4=proxy_file,
        assembled_wav=wav_file,
    )
    assert built == dir_out
    assert seen_ffmpeg_cmds[1].count("-i") == 2
    assert str(proxy_file) in seen_ffmpeg_cmds[1]
    assert str(wav_file) in seen_ffmpeg_cmds[1]
    assert str(src) not in seen_ffmpeg_cmds[1]
    monkeypatch.undo()

    # 4. Real FFmpeg 350 ms double_cut_window_s catches 280 ms micro-cut pair (R4 26.88->27.16s).
    ffmpeg_bin = find_ffmpeg()
    assert ffmpeg_bin is not None
    micro_280 = tmp_path / "micro_280ms.mp4"
    sp_mod.run(
        [
            str(ffmpeg_bin),
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-filter_complex",
            "color=c=0x101010:s=180x320:r=25:d=1.00[v0];"
            "color=c=0xE8E8E8:s=180x320:r=25:d=0.28[v1];"
            "color=c=0x202020:s=180x320:r=25:d=1.72[v2];"
            "[v0][v1][v2]concat=n=3:v=1:a=0[v];"
            "sine=frequency=440:sample_rate=48000:duration=3.0,volume=0.25[a]",
            "-map",
            "[v]",
            "-map",
            "[a]",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(micro_280),
        ],
        check=True,
        capture_output=True,
    )
    rep_280 = compiler_mod.grill_rendered_v8_video(micro_280, ffmpeg=ffmpeg_bin)
    assert rep_280.passed is False
    assert len(rep_280.double_cuts) == 1
    assert any("<= 0.35s" in d for d in rep_280.defects)


def test_d415_stress_monitor_require_cards_dangling_srt_and_true_peak_headroom(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D-415: Stress monitor checks --require-cards, dangling 'کە لە', cuts_per_min & dBTP floor."""
    import importlib.util
    import subprocess as sp_mod
    import sys

    mon_path = (
        Path(__file__).resolve().parents[1]
        / ".agents"
        / "skills"
        / "hawedit-zarpodcast-stress-test"
        / "scripts"
        / "hawedit_stress_monitor.py"
    )
    spec = importlib.util.spec_from_file_location("hawedit_stress_monitor_d415", mon_path)
    assert spec is not None and spec.loader is not None
    mon_mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mon_mod)
    spec.loader.exec_module(mon_mod)

    parsed = mon_mod._build_parser().parse_args(
        ["--clip-dir", "d", "--clip-id", "c", "--source-mp4", "s.mp4", "--require-cards"]
    )
    assert parsed.require_cards is True

    # 1. Dangling 'کە لە' cue in .v8.srt fails Bit 4 & Bit 9, and reports cuts_per_min.
    bad_srt = tmp_path / "dangling.v8.srt"
    bad_srt.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nئەمە بابەتێکە\n\n"
        "2\n00:00:01,000 --> 00:00:01,800\nکە لە\n\n"
        "3\n00:00:01,800 --> 00:00:02,800\nتەکنەلۆژیای نوێیە.\n",
        encoding="utf-8",
    )
    words_objs = [
        Word("ئەمە", 0, 400, 0.99),
        Word("بابەتێکە.", 450, 1_000, 0.99),
    ]
    words_meta = {
        "seam_cuts_ms": [5_000, 15_000, 25_000],
        "duration_ms": 30_000,
        "sub_engine": "skia",
    }
    b4_bad = mon_mod._check_bit_4_story_context_closure(
        "c1", words_objs, words_data=words_meta, srt_path=bad_srt, out_dur_s=30.0
    )
    assert b4_bad.passed is False
    assert b4_bad.details["cuts_per_min"] == pytest.approx(6.0)
    assert b4_bad.details["srt_dangling_clauses"]

    # 2. Bit 10 enforces --require-cards when visual_interrupts is empty.
    mp4 = tmp_path / "c1.v8.mp4"
    mp4.write_bytes(b"mp4")
    dir_empty = tmp_path / "c1.director.json"
    dir_empty.write_text(
        DirectorScript(
            clip_id="c1",
            hook_title_ckb="سڵاو کوردستان",
            caption_beats=(CaptionBeat((0,), power_word_index=0),),
            visual_interrupts=(),
        ).to_json(),
        encoding="utf-8",
    )
    grill_ok = {"passed": True, "defects": [], "mp4_path": str(mp4)}
    b10_no_req = mon_mod._check_bit_10_watch_and_grill(
        grill_ok, dir_empty, mp4_path=mp4, require_cards=False
    )
    assert b10_no_req.passed is True
    b10_req_fail = mon_mod._check_bit_10_watch_and_grill(
        grill_ok, dir_empty, mp4_path=mp4, require_cards=True
    )
    assert b10_req_fail.passed is False
    assert "0 visual_interrupts" in b10_req_fail.summary

    # 3. Bit 5 reports true_peak_dbtp + cuts_per_min and flags crushed <-3.5 dBTP audio.
    import numpy as np

    t_s = np.arange(4800, dtype=np.float32) / 48_000.0
    sine_2ch = np.column_stack(
        (np.sin(2.0 * np.pi * 440.0 * t_s), np.sin(2.0 * np.pi * 440.0 * t_s))
    )
    crushed_pcm = (sine_2ch * (10.0 ** (-5.54 / 20.0))).astype(np.float32).tobytes()
    good_pcm = (sine_2ch * (10.0 ** (-1.80 / 20.0))).astype(np.float32).tobytes()
    grill_b5 = {
        "seam_click_defects": [],
        "max_seam_click_db": 2.1,
        "lra_lu": 5.2,
        "long_silences": [],
        "duration_ms": 30_000,
    }
    monkeypatch.setattr(
        sp_mod,
        "run",
        lambda cmd, **_kw: sp_mod.CompletedProcess(cmd, 0, stdout=crushed_pcm, stderr=b""),
    )
    b5_crushed = mon_mod._check_bit_5_audio_craft(Path("ffmpeg"), mp4, grill_b5, words_meta)
    assert b5_crushed.passed is False
    assert b5_crushed.details["true_peak_dbtp"] == pytest.approx(-5.54, abs=0.05)
    assert b5_crushed.details["cuts_per_min"] == pytest.approx(6.0)

    monkeypatch.setattr(
        sp_mod,
        "run",
        lambda cmd, **_kw: sp_mod.CompletedProcess(cmd, 0, stdout=good_pcm, stderr=b""),
    )
    b5_good = mon_mod._check_bit_5_audio_craft(Path("ffmpeg"), mp4, grill_b5, words_meta)
    assert b5_good.passed is True
    assert -3.5 <= b5_good.details["true_peak_dbtp"] <= -0.5


def test_d415_r5_cfr_split_inward_snap_and_cfr_camera_move_exits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D-415 R5-1: split-screen snaps inward ONLY on CFR cuts; camera_moves ignore seam drift."""
    import hawedit.v8.broll as broll_mod
    import hawedit.v8.compiler as compiler_mod
    from hawedit.assembly import AssemblySpan
    from hawedit.sentences import Sentence
    from hawedit.v8.visual_aware import ShotVisualProfile
    from hawedit.visual_saliency import VisualSaliencyTimeline

    c_box = (100, 100, 600, 533)
    # 1. Never pull start backward (38_560 -> 38_465) or push end forward (44_120 -> 44_220);
    #    DO shrink inward when an interior CFR cut sits inside [s, s+400] or [e-400, e].
    assert compiler_mod._snap_split_windows_to_seams(
        ((38_560, 44_120, c_box, c_box),),
        seam_cuts_ms=(38_465, 44_220),
        duration_ms=80_000,
    ) == ((38_560, 44_120, c_box, c_box),)
    assert compiler_mod._snap_split_windows_to_seams(
        ((26_880, 35_200, c_box, c_box),),
        seam_cuts_ms=(27_160, 35_000),
        duration_ms=80_000,
    ) == ((27_160, 35_000, c_box, c_box),)

    # 2. End-to-end compile_v8_clip: drifted assembly_spans (seam_cuts_ms = 29_320, 38_465,
    #    44_010, 74_804) MUST NOT pull split-screen off CFR (38_560..44_120) or snap punch_cut!
    src = tmp_path / "r5_cfr.mp4"
    src.write_bytes(b"ftypmp42")
    wav = tmp_path / "r5_cfr.wav"
    _write_test_wav(wav, [1_600] * (16_000 * 80))
    hook_toks = ("مۆدێلەکانی", "ژیری", "دەستکرد", "سنووردار", "دەکرێن.")
    words_80s = tuple(
        Word(hook_toks[i], i * 450 + 200, i * 450 + 600, 0.98)
        if i < len(hook_toks)
        else Word("تەکنەلۆژیایە", 3_500 + (i - 5) * 2_100, 3_500 + (i - 5) * 2_100 + 800, 0.98)
        for i in range(40)
    )
    # Build spans whose raw duration sum hits drifted timestamps (29_320, 38_465, 44_010, 74_804).
    drifted_spans = (
        AssemblySpan(0, 0, 29_320, 29_320, (Sentence(words_80s[:12], True),)),
        AssemblySpan(1, 30_000, 39_145, 9_145, (Sentence(words_80s[12:17], True),)),
        AssemblySpan(2, 40_000, 45_545, 5_545, (Sentence(words_80s[17:20], True),)),
        AssemblySpan(3, 46_000, 76_794, 30_794, (Sentence(words_80s[20:35], True),)),
        AssemblySpan(4, 78_000, 83_196, 5_196, (Sentence(words_80s[35:], True),)),
    )
    cfr_cuts = (29_440, 38_560, 44_120, 74_960)
    seen_splits: list[Any] = []

    class _ZeroMoveDir:
        def direct_clip(self, **kw: Any) -> DirectorScript:
            return DirectorScript(
                clip_id=kw["clip_id"],
                hook_title_ckb="مۆدێلەکانی ژیری دەستکرد سنووردار دەکرێن",
                camera_moves=(),
                caption_beats=(
                    CaptionBeat(word_indices=(15,), power_word_index=15, accent_color="#B8FF2E"),
                    CaptionBeat(word_indices=(36,), power_word_index=36, accent_color="#B8FF2E"),
                ),
            )

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            return CritiqueVerdict(approved=True, score=95.0)

    monkeypatch.setattr(compiler_mod, "extract_kurdish_stat_interrupts", lambda *_a, **_k: ())
    monkeypatch.setattr(compiler_mod, "extract_kurdish_insight_callouts", lambda *_a, **_k: ())
    monkeypatch.setattr(broll_mod, "extract_kurdish_stat_interrupts", lambda *_a, **_k: ())
    monkeypatch.setattr(broll_mod, "extract_kurdish_insight_callouts", lambda *_a, **_k: ())
    monkeypatch.setattr(compiler_mod, "detect_exact_assembled_cuts_ms", lambda *_a, **_k: cfr_cuts)
    monkeypatch.setattr(
        compiler_mod,
        "_prepare_real_timeline",
        lambda **_kw: compiler_mod._PreparedTimeline(
            source_width=1920,
            source_height=1080,
            source_fps=25.0,
            effective_duration_ms=80_000,
            effective_words=words_80s,
            raw_shot_cuts_ms=cfr_cuts,
            effective_shot_cuts_ms=cfr_cuts,
            effective_jump_cuts_ms=(29_320, 74_804),
            silence_plan=None,
            assembly_spans=drifted_spans,
            clip_wav_path=wav,
            proxy_mp4_path=src,
            director_proxy_mp4=None,
        ),
    )
    monkeypatch.setattr(compiler_mod, "create_director_brain", lambda *_a, **_k: _ZeroMoveDir())
    monkeypatch.setattr(
        compiler_mod,
        "analyze_shot_visual_profiles",
        lambda *_a, **_k: (
            ShotVisualProfile(0, 38_560, "medium", (1,), False, 0.02, "top", None),
            ShotVisualProfile(
                38_560, 44_120, "wide_2shot", (1, 2), True, 0.02, "top", (c_box, c_box)
            ),
            ShotVisualProfile(44_120, 80_000, "medium", (1,), False, 0.02, "top", None),
        ),
    )
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_k: VisualSaliencyTimeline((), (), (), (), ("test",)),
    )
    monkeypatch.setattr(compiler_mod, "preflight_asd_onnx", lambda *_a, **_k: None)

    def _fake_r5_crops(self: Any, **_kw: Any) -> tuple[LockedCropWindow, ...]:
        self.last_proxy_dims = (640, 360)
        return (
            LockedCropWindow(0, 38_560, 960, 380, 180, 1),
            LockedCropWindow(38_560, 44_120, 960, 380, 160, 2),
            LockedCropWindow(44_120, 80_000, 960, 380, 180, 1),
        )

    monkeypatch.setattr(
        compiler_mod.DefaultV8ActiveSpeakerTracker,
        "plan_locked_crops",
        _fake_r5_crops,
    )
    orig_set_extras = compiler_mod.DefaultV8ClipRenderer.set_visual_extras

    def _spy_extras(self: Any, **kw: Any) -> None:
        seen_splits.append(kw.get("split_screen_windows"))
        orig_set_extras(self, **kw)

    monkeypatch.setattr(compiler_mod.DefaultV8ClipRenderer, "set_visual_extras", _spy_extras)
    monkeypatch.setattr(
        compiler_mod.DefaultV8ClipRenderer,
        "render_clip_media",
        lambda _self, **kw: (kw["output_mp4"].write_bytes(b"mp4"), kw["output_mp4"])[1],
    )

    res = compile_v8_clip(
        source_mp4=src,
        clip_id="d415-r5-cfr",
        clip_in_ms=0,
        clip_out_ms=80_000,
        words=words_80s,
        out_dir=tmp_path / "r5_out",
        config=V8CompileConfig(
            show_cards=False,
            show_hook_banner=True,
            enable_asd=True,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
        ),
        subtitle_renderer=_StubSubtitles(),
        semantic_assembly_spans=drifted_spans,
        semantic_words=words_80s,
        semantic_cut_times_ms=((29_320, 1_200), (74_804, 1_500)),
    )
    assert seen_splits == [((38_560, 44_120, c_box, c_box),)]
    assert len(res.script.camera_moves) >= 1
    for mv in res.script.camera_moves:
        assert mv.end_ms not in (29_320, 38_465, 44_010, 74_804)
        assert mv.end_ms in (*cfr_cuts, 80_000)


def test_d415_r6_in_span_broadcast_camera_flash_eliminated_by_video_tpad_freeze(
    tmp_path: Path,
) -> None:
    """D-415 R6-2: 320 ms in-span studio camera flash right before an editorial splice is detected
    on proxy_mp4 and frozen via video-only tpad so grill_rendered_v8_video sees 0 double_cuts."""
    import subprocess as sp_mod

    import hawedit.v8.compiler as compiler_mod
    from hawedit.assembly import AssemblySpan, assembled_splice_filter
    from hawedit.captions import find_ffmpeg
    from hawedit.sentences import Sentence

    ffmpeg = find_ffmpeg()
    assert ffmpeg is not None
    src = tmp_path / "studio_flash_src.mp4"
    # 0.00..4.68s dark blue (cam1), 4.68..5.00s bright white (320ms cam3 flash before splice!),
    # 5.00..10.00s dark green (cam2 after chapter jump to 6.00..9.00s).
    sp_mod.run(
        [
            str(ffmpeg),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=0x102040:s=320x180:r=25:d=4.68",
            "-f",
            "lavfi",
            "-i",
            "color=c=0xF0F0F0:s=320x180:r=25:d=0.32",
            "-f",
            "lavfi",
            "-i",
            "color=c=0x205020:s=320x180:r=25:d=5.00",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=10.0",
            "-filter_complex",
            "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v];[3:a]volume=0.25[a]",
            "-map",
            "[v]",
            "-map",
            "[a]",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-g",
            "25",
            "-c:a",
            "aac",
            str(src),
        ],
        check=True,
    )
    raw_spans = (
        AssemblySpan(
            0,
            0,
            5_000,
            5_000,
            (
                Sentence(
                    (Word("تێستێکی", 400, 2_200, 0.98), Word("بکات", 4_200, 4_920, 0.98)), True
                ),
            ),
        ),
        AssemblySpan(
            1,
            6_000,
            9_000,
            3_000,
            (
                Sentence(
                    (Word("ئەگەر", 6_100, 7_200, 0.98), Word("ماددە.", 7_300, 8_800, 0.98)), True
                ),
            ),
        ),
    )
    proxy_mp4, clip_wav = compiler_mod._extract_assembled_proxy_and_wav(
        src,
        raw_spans,
        tmp_path / "proxy_raw.mp4",
        tmp_path / "raw_16k.wav",
        ffmpeg=ffmpeg,
        width=320,
        fps=25.0,
    )
    assert clip_wav.is_file()
    raw_mp4 = tmp_path / "rendered_raw.mp4"
    raw_flt = assembled_splice_filter(raw_spans, crossfade_ms=24, fps=25.0)
    sp_mod.run(
        [
            str(ffmpeg),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(src),
            "-filter_complex",
            f"{raw_flt};[v_concat]fps=25[vf];[a_concat]aresample=48000[af]",
            "-map",
            "[vf]",
            "-map",
            "[af]",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(raw_mp4),
        ],
        check=True,
    )
    raw_grill = compiler_mod.grill_rendered_v8_video(
        raw_mp4, expected_duration_ms=8_000, double_cut_window_s=0.35, ffmpeg=ffmpeg
    )
    assert len(raw_grill.double_cuts) == 1  # un-stabilized has 4.68s->5.00s (0.32s <= 0.35s) flash!

    stabilized = compiler_mod._detect_in_span_splice_flashes_ms(
        proxy_mp4,
        raw_spans,
        fps=25.0,
        source_mp4=src,
        source_fps=25.0,
        ffmpeg=ffmpeg,
    )
    assert stabilized[0].video_tail_freeze_ms == pytest.approx(320, abs=45)
    assert stabilized[0].duration_ms == 5_000

    fixed_mp4 = tmp_path / "rendered_stabilized.mp4"
    splice_flt = assembled_splice_filter(stabilized, crossfade_ms=24, fps=25.0)
    sp_mod.run(
        [
            str(ffmpeg),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(src),
            "-filter_complex",
            f"{splice_flt};[v_concat]fps=25[vf];[a_concat]aresample=48000[af]",
            "-map",
            "[vf]",
            "-map",
            "[af]",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(fixed_mp4),
        ],
        check=True,
    )
    fixed_grill = compiler_mod.grill_rendered_v8_video(
        fixed_mp4, expected_duration_ms=8_000, double_cut_window_s=0.35, ffmpeg=ffmpeg
    )
    assert fixed_grill.double_cuts == ()
    assert fixed_grill.passed is True
    assert abs(fixed_grill.duration_ms - 8_000) <= 80


def test_d416_r7_hyphen_revision_parity_split_hook_y_filler_strip_and_monitor_subseq(
    tmp_path: Path,
) -> None:
    """D-416 (R7-1..4):
    1. Kurdish hyphenated WordRepair ('بی-وای-دییەکەم' -> 'بی وای دییەکەم') stays 1:1 across
       words.json, script.json, revision_history, and compile_editorial_plan.
    2. Split-screen hook banner Y lands in bottom-pane chest zone (1310.0 on Reels, 1286.0 on
       TikTok) without clamping into either speaker's face, and _source_quote_hook strips
       trailing conversational fillers ('باشە', 'یەعنی', 'ئێستا', 'کاکە', 'یانی').
    3. hawedit_stress_monitor splits multi-word repaired Word.w on whitespace, tolerates
       tiktok_subs 2-to-1 fusions & phonological suffix absorptions without EOF cascade, and
       still rejects missing or out-of-order words."""
    import importlib.util
    import sys

    from hawedit.editorial import EditorialPlan, compile_editorial_plan, verify_editorial_plan
    from hawedit.v8.compiler import (
        V8CompileConfig,
        compile_v8_clip,
    )
    from hawedit.v8.schema import CaptionBeat, DirectorScript, WordRepair
    from hawedit.v8.story_editor import _source_quote_hook
    from hawedit.v8.tiktok_subs import build_viral_tiktok_ass, chunk_viral_kurdish_words

    # --- 1. Hyphenated WordRepair parity across compile_v8_clip -> export_otio / EditorialPlan ---
    src_mp4 = tmp_path / "src.mp4"
    src_mp4.write_bytes(b"ftypmp42-synthetic-mp4-bytes")
    clip_words = (
        Word("ئێستا", 0, 500, 0.98),
        Word("بیوای", 520, 1_100, 0.91),
        Word("کڕیوە.", 1_120, 1_800, 0.99),
    )
    hyph_script = DirectorScript(
        clip_id="r7-hyph",
        hook_title_ckb="ئێستا بی وای دییەکەم کڕیوە.",
        word_repairs=(
            WordRepair(
                word_index=1,
                original="بیوای",
                repaired="بی-وای-دییەکەم",
                reason="asr_brand_fix",
            ),
        ),
        cuts=(),
        camera_moves=(),
        caption_beats=(CaptionBeat(word_indices=(0, 1)), CaptionBeat(word_indices=(2,))),
    )
    res = compile_v8_clip(
        source_mp4=src_mp4,
        clip_in_ms=0,
        clip_out_ms=2_000,
        clip_id="r7-hyph",
        words=clip_words,
        out_dir=tmp_path,
        config=V8CompileConfig(
            sub_engine="libass",
            enable_asd=False,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
            export_otio=True,
        ),
        director=_StubDirector(hyph_script),
        subtitle_renderer=_StubSubtitles(),
        clip_renderer=_StubRenderer(),
    )
    assert res.script.word_repairs[0].repaired == "بی وای دییەکەم"
    wmeta = json.loads((tmp_path / "r7-hyph.words.json").read_text(encoding="utf-8"))
    assert wmeta["words"][1]["w"] == "بی وای دییەکەم"
    assert wmeta["revision_history"][0]["repairs"][0]["repaired"] == "بی وای دییەکەم"
    assert res.editorial_plan_path is not None and res.editorial_plan_path.is_file()
    assert res.otio_path is not None and res.otio_path.is_file()
    ep = EditorialPlan.from_json(res.editorial_plan_path.read_text(encoding="utf-8"))
    assert verify_editorial_plan(ep).passed
    compile_editorial_plan(ep)

    # --- 2. Split-screen safe top-band hook Y (110.0) & zero bottom-pane face overlap ---
    from hawedit.v8.face_occlusion import (
        SPLIT_SCREEN_SAFE_HOOK_Y_TOP_PX,
        audit_overlay_face_occlusion,
    )

    assert SPLIT_SCREEN_SAFE_HOOK_Y_TOP_PX == 110.0
    occ_top = audit_overlay_face_occlusion(
        duration_ms=2_000,
        canvas_w=1080,
        canvas_h=1920,
        hook_bbox_ms=(0, 2_000, 110, 230),
        split_screen_windows_ms=((0, 2_000),),
    )
    assert occ_top.passed is True
    assert occ_top.defects == ()
    occ_legacy = audit_overlay_face_occlusion(
        duration_ms=2_000,
        canvas_w=1080,
        canvas_h=1920,
        hook_bbox_ms=(0, 2_000, 1310, 1490),
        split_screen_windows_ms=((0, 2_000),),
    )
    assert occ_legacy.passed is False
    ass_split_top = build_viral_tiktok_ass(
        chunk_viral_kurdish_words(clip_words),
        clip_duration_ms=2_000,
        hook_title_ckb="ئێستا بی وای دییەکەم کڕیوە",
        hook_y_top_px=SPLIT_SCREEN_SAFE_HOOK_Y_TOP_PX,
        split_screen_windows_ms=((0, 2_000),),
    )
    assert ",8,70,70,56," in ass_split_top
    assert ",8,70,70,1310," not in ass_split_top

    filler_words = (
        *(
            Word(tok, i * 300, i * 300 + 260, 0.98)
            for i, tok in enumerate(
                ("بەکاری", "نایەنێ", "ئەمە", "وەکو", "کۆمپیوتەر", "وایە", "باشە")
            )
        ),
        Word("دواتر", 2_600, 2_900, 0.98),
    )
    quoted = _source_quote_hook(
        "کۆمپیوتەری کاغەزی و مەترسییەکانی ئەی ئای",
        filler_words,
        retained_words=filler_words,
    )
    assert quoted == "بەکاری نایەنێ ئەمە وەکو کۆمپیوتەر وایە"

    # --- 3. hawedit_stress_monitor multi-word canonical split & bounded SequenceMatcher ---
    mon_path = (
        Path(__file__).resolve().parents[1]
        / ".agents"
        / "skills"
        / "hawedit-zarpodcast-stress-test"
        / "scripts"
        / "hawedit_stress_monitor.py"
    )
    spec = importlib.util.spec_from_file_location("hawedit_stress_monitor_test", mon_path)
    assert spec is not None and spec.loader is not None
    mon_mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mon_mod
    spec.loader.exec_module(mon_mod)

    # Multi-word repaired Word.w ('دوو سێ') + phonological suffix absorption + 2-to-1 fusion:
    canon = ["سڵاو", "دوو", "سێ", "20", "ی", "کۆمپیوتەرێکی", "ێکی", "ئارکای", "بی", "کۆتایی"]
    srt_toks = ["سڵاو", "دوو", "سێ", "20ی", "کۆمپیوتەرێکی", "ئارکایڤی", "کۆتایی"]
    assert mon_mod._tokens_ordered_subsequence(canon, srt_toks) == 0

    # Single missing word does NOT cascade to EOF (marks 1, not trailing N):
    assert (
        mon_mod._tokens_ordered_subsequence(
            ["یەک", "دوو", "سێ", "چوار", "پێنج"], ["یەک", "سێ", "چوار", "پێنج"]
        )
        == 1
    )
    # Out-of-order words fail (> 0):
    assert mon_mod._tokens_ordered_subsequence(["یەک", "دوو", "سێ"], ["یەک", "سێ", "دوو"]) == 1


def test_d416_proof_b_long_span_flash_freeze_camera_1000ms_floor_and_quotative_cold_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D-416 Proof-B closeout:
    1) _detect_in_span_splice_flashes_ms freezes <= 650 ms pre/post-splice studio cuts on >= 1800 ms
       spans while preserving the 380 ms cap on 900..1799 ms spans.
    2) _plan_semi_markov_camera_for_clip absorbs < 1000 ms (599 ms) single-camera availability
       slivers on clips >= 2000 ms (respecting mandatory split_windows_ms boundaries).
    3) Cold-open selection rejects bare quotative endings ('ئەڵێن', 'دەڵێن', 'وتی', 'بڵێ').
    """
    import hawedit.v8.compiler as compiler_mod
    from hawedit.assembly import AssemblySpan
    from hawedit.sentences import Sentence
    from hawedit.v8.story_editor import (
        MultiCutStoryRecipe,
        WordSpan,
        _closes_cold_open_clause,
        _cold_open_subject_closure_ok,
        synthesize_cold_open_span,
    )

    # 1. Long-span (5000 ms >= 1800 ms) catches 560 ms pre-splice studio camera cut; short-span
    #    (1200 ms in 900..1799 ms) keeps 380 ms ceiling and leaves 560 ms untouched.
    fake_proxy = tmp_path / "proxy_560.mp4"
    fake_proxy.write_bytes(b"proxy")
    monkeypatch.setattr(compiler_mod, "_resolve_ffmpeg", lambda _p=None: Path("ffmpeg"))
    monkeypatch.setattr(
        compiler_mod,
        "_scan_gray_mad_cuts_ms",
        lambda *_a, **_k: (4_440, 5_000),
    )
    long_spans = (
        AssemblySpan(
            0, 10_000, 15_000, 5_000, (Sentence((Word("باس", 10_100, 14_800, 0.99),), True),)
        ),
        AssemblySpan(
            1, 20_000, 23_000, 3_000, (Sentence((Word("کۆتا.", 20_100, 22_800, 0.99),), True),)
        ),
    )
    stab_long = compiler_mod._detect_in_span_splice_flashes_ms(fake_proxy, long_spans, fps=25.0)
    assert stab_long[0].video_tail_freeze_ms == 560

    monkeypatch.setattr(
        compiler_mod,
        "_scan_gray_mad_cuts_ms",
        lambda *_a, **_k: (640, 1_200),
    )
    short_spans = (
        AssemblySpan(
            0, 10_000, 11_200, 1_200, (Sentence((Word("باس", 10_100, 11_100, 0.99),), True),)
        ),
        AssemblySpan(
            1, 20_000, 21_400, 1_400, (Sentence((Word("کۆتا.", 20_100, 21_300, 0.99),), True),)
        ),
    )
    stab_short = compiler_mod._detect_in_span_splice_flashes_ms(fake_proxy, short_spans, fps=25.0)
    assert stab_short[0].video_tail_freeze_ms == 0

    # 2. Proof-B exact 599 ms sliver [64000, 64599] is absorbed so min_shot_ms >= 1000 ms.
    proof_b_crops = (
        LockedCropWindow(0, 59_960, 960, 620, 420, active_track_id=1),
        LockedCropWindow(59_960, 64_000, 1_120, 640, 440, active_track_id=1),
        LockedCropWindow(64_000, 64_599, 2_680, 640, 430, active_track_id=2),
        LockedCropWindow(64_599, 68_960, 1_120, 640, 440, active_track_id=1),
    )
    plan_b, crops_b = _plan_semi_markov_camera_for_clip(
        duration_ms=68_960,
        locked_crops=proof_b_crops,
        source_width=3_840,
        source_height=2_160,
    )
    assert min(s.duration_ms for s in plan_b.shots) >= 1_000
    assert min(c.end_ms - c.start_ms for c in crops_b) >= 1_000

    # Mandatory split-screen boundary is preserved when split_windows_ms bounds the window.
    split_guarded, _ = _plan_semi_markov_camera_for_clip(
        duration_ms=7_600,
        locked_crops=(
            LockedCropWindow(0, 3_000, 480, 420, 220, active_track_id=1),
            LockedCropWindow(3_000, 3_750, 1_450, 420, 220, active_track_id=2),
            LockedCropWindow(3_750, 7_600, 480, 420, 220, active_track_id=1),
        ),
        split_windows_ms=((3_000, 3_750),),
    )
    assert any((s.start_ms, s.end_ms) == (3_000, 3_750) for s in split_guarded.shots)

    # 3. Bare quotative verbs ('ئەڵێن', 'وتی', etc.) cannot close a cold-open before the quote.
    co_words = tuple(
        Word(tok, i * 320, i * 320 + 280, 0.99)
        for i, tok in enumerate(
            (
                "خواردنەکەیان",
                "زۆر",
                "خۆشە",
                "بەڕاستی.",
                "خەڵکەکە",
                "لەسەر",
                "ئەم",
                "خواردنەکە",
                "ئەڵێن",
                "ئەمە",
                "حەقە.",
            )
        )
    )
    assert not _closes_cold_open_clause(co_words, 8, 4)
    assert _cold_open_subject_closure_ok(co_words, 4, 8, frozenset({"خواردن"}))[0] is False
    assert _closes_cold_open_clause(co_words, 10, 4)
    recipe = MultiCutStoryRecipe(
        story_id="s_quot",
        hook_title_ckb="بۆچی خواردنەکە وا بەناوبانگە؟",
        keep_spans=(
            WordSpan(0, 3, "hook"),
            WordSpan(4, 10, "payoff"),
        ),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.92,
    )
    co_sel = synthesize_cold_open_span(co_words, recipe)
    assert co_sel is not None
    assert co_words[co_sel.end_word_idx].w.strip(".؟!") == "حەقە"


def test_ocr_review_fixes_flash_fps_split_and_assembly_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression proofs for OCR findings 1-5:
    1) Direct source-window flash scan (proxy_mp4=None) works for non-semantic assembly spans.
    2) checked_splices with has_real_src=True never falls through to proxy delta on repeat pairs.
    3) _prepare_real_timeline bypasses 25 fps proxy for detect_exact_assembled_cuts_ms on 30 fps.
    4) compile_v8_clip forwards banter split_windows_ms into _plan_semi_markov_camera_for_clip.
    5) assembled_splice_filter never emits negative trim=start on sub-2-frame freeze spans.
    """
    import re as re_mod

    import hawedit.v8.compiler as compiler_mod
    from hawedit.assembly import AssemblySpan, assembled_splice_filter
    from hawedit.sentences import Sentence
    from hawedit.v8.asd import ActiveSpeakerScore, FaceDetectionFrame
    from hawedit.v8.schema import CaptionBeat, DirectorScript

    monkeypatch.setattr(compiler_mod, "_resolve_ffmpeg", lambda _p=None: Path("ffmpeg"))

    # 1. Non-semantic direct source scan (proxy_mp4=None) freezes tail cut at source_fps.
    fake_src = tmp_path / "src_30fps.mp4"
    fake_src.write_bytes(b"0" * 64)
    spans_2 = (
        AssemblySpan(
            0, 10_000, 15_000, 5_000, (Sentence((Word("باس", 10_100, 14_800, 0.99),), True),)
        ),
        AssemblySpan(
            1, 20_000, 23_000, 3_000, (Sentence((Word("کۆتا.", 20_100, 22_800, 0.99),), True),)
        ),
    )
    src_scan_calls: list[list[str]] = []

    def _fake_src_scan(cmd: list[str], *, fps: float, timeout_s: float) -> tuple[int, ...]:
        src_scan_calls.append(list(cmd))
        # Tail window on span 0 is [14270, 15000] (dur=730 ms); cut at 330 ms -> 400 ms tail freeze.
        if len(src_scan_calls) == 1:
            assert fps == pytest.approx(30.0)
            return (330,)
        return ()

    monkeypatch.setattr(compiler_mod, "_scan_gray_mad_cuts_ms", _fake_src_scan)
    stab_direct = compiler_mod._detect_in_span_splice_flashes_ms(
        None, spans_2, fps=30.0, source_mp4=fake_src, source_fps=30.0
    )
    assert stab_direct[0].video_tail_freeze_ms == 400
    assert stab_direct[1].video_head_freeze_ms == 0

    # 2. Multi-pair proxy scan with has_real_src=True scans splice k ONCE and never falls through
    #    to proxy-delta fallback when source_mp4 confirms zero real cuts.
    fake_proxy = tmp_path / "proxy_multi.mp4"
    fake_proxy.write_bytes(b"proxy-bytes")
    scan_idx = 0

    def _fake_multi_scan(cmd: list[str], *, fps: float, timeout_s: float) -> tuple[int, ...]:
        nonlocal scan_idx
        scan_idx += 1
        if scan_idx == 1:
            # Two flash pairs both near splice 0 (5000 ms): (4680, 4960) and (4960, 5240).
            return (4_680, 4_960, 5_240)
        return ()

    monkeypatch.setattr(compiler_mod, "_scan_gray_mad_cuts_ms", _fake_multi_scan)
    stab_no_fallthrough = compiler_mod._detect_in_span_splice_flashes_ms(
        fake_proxy, spans_2, fps=25.0, source_mp4=fake_src, source_fps=25.0
    )
    assert stab_no_fallthrough[0].video_tail_freeze_ms == 0
    assert stab_no_fallthrough[1].video_head_freeze_ms == 0
    assert scan_idx == 3  # 1 proxy scan + 1 tail source scan + 1 head source scan (never repeated)

    # 3. Semantic _prepare_real_timeline skips 25 fps proxy for exact cut detection on 30 fps.
    seen_proxy_args: list[tuple[float, Path | None]] = []

    def _fake_extract_assembled(
        _src: Path, _sp: Any, out_mp4: Path, out_wav: Path, **_kw: Any
    ) -> tuple[Path, Path]:
        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        out_mp4.write_bytes(b"proxy-25fps")
        out_wav.write_bytes(b"")
        return out_mp4, out_wav

    monkeypatch.setattr(compiler_mod, "_probe_video_dims", lambda _p, **_k: (1920, 1080))
    monkeypatch.setattr(compiler_mod, "probe_duration_ms", lambda _p, _f: 30_000)
    monkeypatch.setattr(compiler_mod, "_extract_assembled_proxy_and_wav", _fake_extract_assembled)
    monkeypatch.setattr(
        compiler_mod, "_detect_in_span_splice_flashes_ms", lambda _p, sp, **_k: tuple(sp)
    )
    monkeypatch.setattr(compiler_mod, "detect_laughter_and_reaction_spans", lambda *_a, **_k: ())

    def _spy_exact_cuts(
        _src: Path, _spans: Any, *, fps: float, assembled_proxy_mp4: Path | None = None, **_kw: Any
    ) -> tuple[int, ...]:
        seen_proxy_args.append((fps, assembled_proxy_mp4))
        return ()

    monkeypatch.setattr(compiler_mod, "detect_exact_assembled_cuts_ms", _spy_exact_cuts)
    for test_fps in (30.0, 25.0):
        monkeypatch.setattr(compiler_mod, "frame_rate", lambda _p, _f, _v=test_fps: _v)
        compiler_mod._prepare_real_timeline(
            source_mp4=fake_src,
            clip_in_ms=10_000,
            clip_out_ms=23_000,
            clip_words=(Word("باس", 0, 400, 0.99),),
            work_dir=tmp_path / f"work_{int(test_fps)}",
            config=V8CompileConfig(director_backend="offline"),
            explicit_shot_cuts_ms=(),
            explicit_jump_cuts_ms=(),
            semantic_assembly_spans=spans_2,
            semantic_words=(Word("باس", 0, 400, 0.99),),
        )
    assert seen_proxy_args[0] == (30.0, None)
    assert seen_proxy_args[1][0] == pytest.approx(25.0)
    assert seen_proxy_args[1][1] is not None

    # 4. compile_v8_clip passes pre-computed banter split_windows_ms into Semi-Markov planner.
    captured_splits: list[tuple[tuple[int, int], ...]] = []
    orig_sm = compiler_mod._plan_semi_markov_camera_for_clip

    def _spy_sm_splits(**kwargs: Any) -> Any:
        captured_splits.append(tuple(kwargs.get("split_windows_ms") or ()))
        return orig_sm(**kwargs)

    class _BanterTracker(compiler_mod.DefaultV8ActiveSpeakerTracker):
        def plan_locked_crops(self, *args: Any, **kwargs: Any) -> tuple[LockedCropWindow, ...]:
            self.last_proxy_dims = (640, 360)
            self.last_detections = tuple(
                FaceDetectionFrame(
                    at_ms=t,
                    track_id=tid,
                    cx=140.0 if tid == 1 else 500.0,
                    cy=150.0,
                    w=90.0,
                    h=110.0,
                    mouth_activity=0.25,
                )
                for t in range(0, 6_000, 200)
                for tid in (1, 2)
            )
            self.last_scores = tuple(
                ActiveSpeakerScore(
                    at_ms=t,
                    track_id=tid,
                    score=0.92 if ((t // 600) % 2 == (tid - 1)) else 0.15,
                    is_speaking=((t // 600) % 2 == (tid - 1)),
                    backend="light_asd_onnx",
                )
                for t in range(0, 6_000, 200)
                for tid in (1, 2)
            )
            return (LockedCropWindow(0, 6_000, 420, 450, 330, active_track_id=1),)

    prep_banter = compiler_mod._PreparedTimeline(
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
        clip_wav_path=tmp_path / "b.wav",
        proxy_mp4_path=tmp_path / "b_proxy.mp4",
        director_proxy_mp4=None,
    )
    monkeypatch.setattr(compiler_mod, "_prepare_real_timeline", lambda **_kw: prep_banter)
    monkeypatch.setattr(compiler_mod, "_plan_semi_markov_camera_for_clip", _spy_sm_splits)
    monkeypatch.setattr(
        compiler_mod.DefaultV8ClipRenderer,
        "render_clip_media",
        lambda _self, **kw: _StubRenderer().render_clip_media(**kw),
    )
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_kw: type(
            "_S",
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
    compile_v8_clip(
        source_mp4=fake_src,
        clip_id="split-wire-01",
        clip_in_ms=0,
        clip_out_ms=6_000,
        words=_sample_words(),
        out_dir=tmp_path / "split_wire_out",
        config=V8CompileConfig(
            director_backend="offline",
            camera_planner="semi-markov",
            enable_banter_split=True,
            enable_broll=False,
            enable_audio_proofread=False,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
            sub_engine="libass",
        ),
        director=_StubDirector(
            DirectorScript(
                clip_id="split-wire-01",
                hook_title_ckb="مۆدێلی کوردی چۆن کاردەکات؟",
                caption_beats=(
                    CaptionBeat(word_indices=(0, 1)),
                    CaptionBeat(word_indices=(2, 3)),
                ),
            )
        ),
        speaker_tracker=_BanterTracker(),
        subtitle_renderer=_StubSubtitles(),
    )
    assert captured_splits == [((0, 6_000),)]

    # 5. assembled_splice_filter clamps sub-2-frame freeze spans to valid [in_s, out_s] bounds
    #    and scales tight dual freezes without negative trim=start or inverted trim ranges.
    tiny_span = AssemblySpan(
        0,
        0,
        60,
        60,
        (Sentence((Word("ئا", 0, 50, 0.99),), True),),
        video_head_freeze_ms=20,
    )
    tight_dual = AssemblySpan(
        1,
        1_000,
        1_400,
        400,
        (Sentence((Word("باشە", 1_020, 1_380, 0.99),), True),),
        video_head_freeze_ms=200,
        video_tail_freeze_ms=160,
    )
    flt = assembled_splice_filter((tiny_span, tight_dual), fps=25.0)
    trims = re_mod.findall(r"(?<!a)trim=start=([-\d.]+):end=([-\d.]+)", flt)
    assert len(trims) == 2
    t0_s, t0_e = float(trims[0][0]), float(trims[0][1])
    t1_s, t1_e = float(trims[1][0]), float(trims[1][1])
    assert 0.0 <= t0_s < t0_e <= 0.060 + 1e-6
    assert 1.000 < t1_s < t1_e < 1.400
    assert (t1_e - t1_s) >= 0.080 - 1e-3


def test_microedit_tiers1_to_3_virtual_bcam_seam_wiring_and_cfr_presnap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tiers 1-3 compiler wiring: virtual B-cam synthesis & background-face demotion,
    shot.scale -> native punch_cut guardrails, fullscreen B-roll J-cut preservation, and
    -2 ms CFR seam pre-snap into DefaultV8ClipRenderer.set_native_punch_ins."""
    import hawedit.v8.compiler as compiler_mod
    from hawedit.assembly import AssemblySpan
    from hawedit.render import BRollItem
    from hawedit.sentences import Sentence
    from hawedit.v8.compiler import (
        DefaultV8ClipRenderer,
        _align_broll_windows_to_cuts,
        _extract_camera_plan_scale_moves,
        _merge_virtual_punch_moves,
    )
    from hawedit.v8.styles import get_client_style_preset

    # 1. Solo medium shot + same_angle_seams_ms synthesizes vcam_ closeup and toggles
    #    medium -> closeup -> medium while preserving the 2-tuple return contract.
    med_crops = (LockedCropWindow(0, 12_000, 620, 400, 180, active_track_id=1),)
    med_dets = tuple(
        FaceDetectionFrame(at_ms=t, track_id=1, cx=620.0, cy=400.0, w=150.0, h=180.0)
        for t in range(0, 12_000, 500)
    )
    med_scores = tuple(
        ActiveSpeakerScore(
            at_ms=t, track_id=1, score=0.92, is_speaking=True, backend="mouth_av_corr"
        )
        for t in range(0, 12_000, 500)
    )
    plan_vcam, out_crops = _plan_semi_markov_camera_for_clip(
        duration_ms=12_000,
        locked_crops=med_crops,
        detections=med_dets,
        scores=med_scores,
        source_width=1920,
        source_height=1080,
        same_angle_seams_ms=(4_000, 8_000),
    )
    assert [(s.scale, s.start_ms, s.end_ms) for s in plan_vcam.shots] == [
        ("medium", 0, 4_000),
        ("closeup", 4_000, 8_000),
        ("medium", 8_000, 12_000),
    ]
    assert out_crops[0].start_ms == 0 and out_crops[-1].end_ms == 12_000

    # 1b. Opening segment seg_s==0 with an early pre-midpoint seam (r08-mc cold-open -> body shape
    #     [0..5000, 5000..15000] and solo-stretch [0..7000, 7000..15000]) ALWAYS opens on native
    #     1.00x medium and punches to vcam_closeup at first_seam > 0 (zero Shot-0 drops!).
    viral_style_pre = get_client_style_preset("viral_gold")
    for early_seam in (5_000, 7_000):
        early_crops = (LockedCropWindow(0, 15_000, 620, 400, 180, active_track_id=1),)
        early_dets = tuple(
            FaceDetectionFrame(at_ms=t, track_id=1, cx=620.0, cy=400.0, w=150.0, h=180.0)
            for t in range(0, 15_000, 500)
        )
        early_scores = tuple(
            ActiveSpeakerScore(
                at_ms=t, track_id=1, score=0.92, is_speaking=True, backend="mouth_av_corr"
            )
            for t in range(0, 15_000, 500)
        )
        plan_early, _ = _plan_semi_markov_camera_for_clip(
            duration_ms=15_000,
            locked_crops=early_crops,
            detections=early_dets,
            scores=early_scores,
            source_width=1920,
            source_height=1080,
            same_angle_seams_ms=(early_seam,),
        )
        assert plan_early.shots[0].start_ms == 0
        assert plan_early.shots[0].scale == "medium"
        assert not plan_early.shots[0].camera_id.startswith("vcam_")
        vcam_shots = [s for s in plan_early.shots if s.camera_id.startswith("vcam_")]
        assert vcam_shots and vcam_shots[0].start_ms == early_seam
        extracted_early = _extract_camera_plan_scale_moves(
            plan_early,
            early_crops,
            source_height=1080,
            duration_ms=15_000,
            style=viral_style_pre,
        )
        assert len(extracted_early) == len(vcam_shots)
        assert extracted_early[0].start_ms == early_seam

    # 2. Tiny background/poster face (h=50 px < 8% of 1080) is demoted to eyeline='center' on
    #    seam segments so it CANNOT win a reverse-angle seam bridge over the speaker!
    poster_crops = (LockedCropWindow(0, 9_000, 500, 420, 290, active_track_id=1),)
    poster_dets = tuple(
        d
        for t in range(0, 9_000, 500)
        for d in (
            FaceDetectionFrame(at_ms=t, track_id=1, cx=500.0, cy=420.0, w=230.0, h=290.0),
            FaceDetectionFrame(at_ms=t, track_id=2, cx=1_450.0, cy=420.0, w=40.0, h=50.0),
        )
    )
    poster_scores = tuple(
        ActiveSpeakerScore(
            at_ms=t, track_id=1, score=0.92, is_speaking=True, backend="mouth_av_corr"
        )
        for t in range(0, 9_000, 500)
    )
    plan_poster, _ = _plan_semi_markov_camera_for_clip(
        duration_ms=9_000,
        locked_crops=poster_crops,
        detections=poster_dets,
        scores=poster_scores,
        source_width=1920,
        source_height=1080,
        same_angle_seams_ms=(4_500,),
    )
    assert all(s.track_id != "track_2" for s in plan_poster.shots)

    # 3. _extract_camera_plan_scale_moves fires ONLY on medium/wide (face_share < 0.22),
    #    never stacks zoom on real studio closeups (>= 0.22), and honors broadcast_news=False.
    viral_style = get_client_style_preset("viral_gold")
    news_style = get_client_style_preset("broadcast_news")
    scale_moves_med = _extract_camera_plan_scale_moves(
        plan_vcam,
        med_crops,
        source_height=1080,
        duration_ms=12_000,
        style=viral_style,
    )
    assert len(scale_moves_med) == 1
    assert (scale_moves_med[0].start_ms, scale_moves_med[0].end_ms) == (4_000, 8_000)
    assert scale_moves_med[0].scale_end == pytest.approx(min(1.15, viral_style.max_camera_scale))
    assert (
        _extract_camera_plan_scale_moves(
            plan_vcam,
            med_crops,
            source_height=1080,
            duration_ms=12_000,
            style=news_style,
        )
        == ()
    )
    real_cu_crops = (LockedCropWindow(0, 12_000, 620, 400, 300, active_track_id=1),)
    assert (
        _extract_camera_plan_scale_moves(
            plan_vcam,
            real_cu_crops,
            source_height=1080,
            duration_ms=12_000,
            style=viral_style,
        )
        == ()
    )

    # 4. _merge_virtual_punch_moves clamps medium-closeup <= 1.09x, blocks back-to-back glued
    #    punch_cuts at identical boundaries, and holds trailing 6..12s seam punch cleanly to end.
    merged = _merge_virtual_punch_moves(
        (),
        (
            CameraMove(4_000, 8_000, "punch_cut", 1.15, 1.15, "vcam"),
            CameraMove(8_000, 12_000, "punch_cut", 1.14, 1.14, "glued"),
        ),
        duration_ms=20_000,
        cfr_cuts_ms=(4_000, 8_000, 12_000),
        forbidden_windows_ms=(),
        medium_closeup_windows_ms=((0, 20_000),),
        style=viral_style,
    )
    assert len(merged) == 1
    assert (merged[0].start_ms, merged[0].end_ms) == (4_000, 8_000)
    assert merged[0].scale_end <= 1.09 + 1e-6

    trailing = _merge_virtual_punch_moves(
        (),
        (CameraMove(10_000, 12_600, "punch_cut", 1.14, 1.14, "last seam"),),
        duration_ms=20_000,
        cfr_cuts_ms=(10_000,),
        forbidden_windows_ms=(),
        medium_closeup_windows_ms=(),
        style=viral_style,
    )
    assert len(trailing) == 1
    assert (trailing[0].start_ms, trailing[0].end_ms) == (10_000, 20_000)

    # 5. _align_broll_windows_to_cuts preserves fullscreen J-cut bridge across interior same-angle
    #    seam while still snapping top_pip and genuine camera-angle cuts.
    b_path = tmp_path / "br.jpg"
    b_path.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 32)
    aligned = _align_broll_windows_to_cuts(
        (
            BRollItem(path=b_path, start_ms=4_500, duration_ms=2_500, position="fullscreen"),
            BRollItem(path=b_path, start_ms=9_600, duration_ms=2_400, position="top_pip"),
        ),
        visual_cuts_ms=(5_000, 10_000),
        duration_ms=15_000,
        same_angle_seams_ms=(5_000, 10_000),
    )
    assert aligned[0].start_ms == 4_500 and aligned[0].duration_ms == 2_500
    assert aligned[1].start_ms == 10_000 and aligned[1].hard_cut_in is True

    # 6. End-to-end CFR -2 ms seam pre-snap into DefaultV8ClipRenderer.set_native_punch_ins.
    seen_punches: list[tuple[tuple[int, float], ...]] = []
    orig_set_native = DefaultV8ClipRenderer.set_native_punch_ins

    def _spy_set_native(
        self: DefaultV8ClipRenderer, punch_ins: Sequence[tuple[int, float]]
    ) -> None:
        seen_punches.append(tuple(punch_ins))
        orig_set_native(self, punch_ins)

    fake_src = tmp_path / "presnap.mp4"
    fake_src.write_bytes(b"ftypmp42-src")
    fake_proxy = tmp_path / "presnap_proxy.mp4"
    fake_proxy.write_bytes(b"ftypmp42-proxy")
    spans = (
        AssemblySpan(0, 0, 4_000, 4_000, (Sentence((Word("ئەزانی", 200, 700, 0.99),), True),)),
        AssemblySpan(
            1, 5_000, 9_000, 4_000, (Sentence((Word("کوردی", 5_200, 5_900, 0.99),), True),)
        ),
    )
    prep_ps = compiler_mod._PreparedTimeline(
        source_width=1920,
        source_height=1080,
        source_fps=25.0,
        effective_duration_ms=8_000,
        effective_words=(Word("ئەزانی", 200, 700, 0.99), Word("کوردی", 4_200, 4_900, 0.99)),
        raw_shot_cuts_ms=(),
        effective_shot_cuts_ms=(),
        effective_jump_cuts_ms=(4_000,),
        silence_plan=None,
        assembly_spans=spans,
        clip_wav_path=tmp_path / "ps.wav",
        proxy_mp4_path=fake_proxy,
        director_proxy_mp4=None,
    )
    monkeypatch.setattr(compiler_mod, "_prepare_real_timeline", lambda **_kw: prep_ps)
    monkeypatch.setattr(compiler_mod, "detect_exact_assembled_cuts_ms", lambda *_a, **_kw: (4_000,))
    monkeypatch.setattr(DefaultV8ClipRenderer, "set_native_punch_ins", _spy_set_native)
    monkeypatch.setattr(
        DefaultV8ClipRenderer,
        "render_clip_media",
        lambda _self, **kw: _StubRenderer().render_clip_media(**kw),
    )
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_kw: type(
            "_S",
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
    compile_v8_clip(
        source_mp4=fake_src,
        clip_id="presnap-01",
        clip_in_ms=0,
        clip_out_ms=8_000,
        words=(Word("ئەزانی", 200, 700, 0.99), Word("کوردی", 4_200, 4_900, 0.99)),
        out_dir=tmp_path / "presnap_out",
        config=V8CompileConfig(
            director_backend="offline",
            enable_asd=True,
            enable_broll=False,
            enable_audio_proofread=False,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
            sub_engine="libass",
        ),
        director=_StubDirector(
            DirectorScript(
                clip_id="presnap-01",
                hook_title_ckb="ئەزانی کوردی چۆنە؟",
                camera_moves=(CameraMove(4_000, 8_000, "punch_cut", 1.14, 1.14, "seam punch"),),
                caption_beats=(CaptionBeat(word_indices=(0, 1)),),
            )
        ),
        speaker_tracker=_StubTracker(
            [LockedCropWindow(0, 8_000, 620, 400, 180, active_track_id=1)]
        ),
        subtitle_renderer=_StubSubtitles(),
    )
    assert seen_punches == [((3_998, 1.14),)]
