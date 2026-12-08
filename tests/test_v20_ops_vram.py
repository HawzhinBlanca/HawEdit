"""Unit tests for V20 Ops Hardener: VRAM headroom, WSL ASR receipt, and episode metrics (D-399)."""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hawedit.transcripts import Word
from hawedit.v8 import doctor as doctor_mod
from hawedit.v8 import episode as episode_mod
from hawedit.v8.compiler import (
    LockedCropWindow,
    SubtitleArtifact,
    V8CompileResult,
    VideoGrillReport,
)
from hawedit.v8.delivery_pack import ClientDeliveryPack
from hawedit.v8.doctor import format_doctor_report, run_v8_doctor
from hawedit.v8.episode import V8EpisodeClipItem, V8EpisodeConfig, compile_v8_episode
from hawedit.v8.schema import DirectorScript, WordRepair
from hawedit.v8.story_editor import MeaningVerificationResult, MultiCutStoryRecipe, WordSpan

_GIB = 1024**3


def _patch_doctor_baseline(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    gpus: list[dict[str, Any]],
    wsl_asr_up: bool = True,
) -> tuple[Path, list[int]]:
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"fake-ffmpeg")
    fonts_dir = tmp_path / "fonts"
    fonts_dir.mkdir(exist_ok=True)
    (fonts_dir / "Vazirmatn-ExtraBold.ttf").write_bytes(b"fake-ttf")

    smi_calls: list[int] = []

    def _fake_smi(*, timeout_s: float = 2.0) -> tuple[bool, list[dict[str, Any]], str | None]:
        _ = timeout_s
        smi_calls.append(1)
        return True, gpus, None

    monkeypatch.setattr(doctor_mod, "find_ffmpeg", lambda: fake_ffmpeg)
    monkeypatch.setattr(doctor_mod, "_query_nvidia_smi", _fake_smi)
    monkeypatch.setattr(doctor_mod, "encoder_available", lambda _enc, _ff: True)
    monkeypatch.setattr(
        doctor_mod,
        "_run_ffmpeg_buildconf",
        lambda _ff, timeout_s=2.0: (
            True,
            "--enable-libass --enable-libharfbuzz --enable-libfribidi",
            "",
        ),
    )
    monkeypatch.setattr(
        doctor_mod,
        "_import_module",
        lambda name: SimpleNamespace(__version__="1.0.0", _name=name),
    )
    monkeypatch.setattr(doctor_mod, "assert_font_covers_kurdish", lambda _p: None)
    monkeypatch.setattr(doctor_mod, "read_credential", lambda _k: "redacted-key")
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _p: shutil._ntuple_diskusage(total=500 * _GIB, used=100 * _GIB, free=400 * _GIB),
    )

    def _fake_http(url: str, *, timeout_s: float) -> tuple[int, dict[str, Any] | None, str | None]:
        _ = timeout_s
        if url.endswith("/health"):
            if wsl_asr_up:
                return 200, {"status": "healthy", "model": "kurdish-omniasr-7b"}, None
            return 0, None, "Connection refused"
        if url.endswith("/models"):
            return 200, {"data": [{"id": "qwen3.8-27b"}]}, None
        return 404, None, "HTTP 404"

    monkeypatch.setattr(doctor_mod, "_probe_http_json", _fake_http)
    return fonts_dir, smi_calls


def _make_fake_png(dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc```\x00\x00"
        b"\x00\x04\x00\x01\xf6\x178U\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    return dest


def _make_stub_compile_result(
    out_dir: Path,
    *,
    clip_id: str,
    duration_ms: int = 32_000,
    word_repairs: tuple[WordRepair, ...] = (),
    grill_report: Any | None = None,
) -> V8CompileResult:
    out_dir.mkdir(parents=True, exist_ok=True)
    mp4 = out_dir / f"{clip_id}.v8.mp4"
    mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 512)
    ass = out_dir / f"{clip_id}.v8.ass"
    ass.write_text("[Script Info]\nTitle: test\n", encoding="utf-8")
    words = (
        Word("ئایا", 100, 600, 0.99),
        Word("ژیری", 650, 1200, 0.99),
        Word("دەستکرد", 1250, 2000, 0.99),
        Word("گۆڕانکاری", 2050, 2900, 0.99),
        Word("دەکات؟", 2950, 3600, 0.99),
    )
    script = DirectorScript(
        clip_id=clip_id,
        hook_title_ckb="ئایا ژیری دەستکرد گۆڕانکاری دەکات؟",
        word_repairs=word_repairs,
    )
    script_path = out_dir / f"{clip_id}.director.json"
    script_path.write_text(script.to_json(indent=2) + "\n", encoding="utf-8")
    report = (
        grill_report
        if grill_report is not None
        else VideoGrillReport(
            mp4_path=mp4,
            duration_ms=duration_ms,
            fps=25.0,
            frame_count=int(duration_ms * 25 / 1000),
            cut_times_s=(4.0,),
            double_cuts=(),
            trailing_cuts=(),
            long_silences=(),
            audio_flat_factor=0.0,
            passed=True,
            defects=(),
        )
    )
    return V8CompileResult(
        clip_id=clip_id,
        output_mp4=mp4,
        script=script,
        script_path=script_path,
        repaired_words=words,
        camera_filter="null",
        camera_jump_cuts_ms=(),
        subtitles=SubtitleArtifact(engine="libass", ass_path=ass, chunk_count=2),
        locked_crops=(
            LockedCropWindow(
                start_ms=0,
                end_ms=duration_ms,
                focus_x_px=960,
                face_center_y_px=420,
                face_height_px=260,
                active_track_id=1,
            ),
        ),
        critique=None,
        critique_revisions=0,
        director_backend="offline",
        sub_engine="libass",
        grill_report=report,
    )


def test_doctor_vram_headroom_warns_below_4096_and_ok_at_or_above(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HAWEDIT_WSL_RUNTIME", str(tmp_path / "wsl-asr"))
    monkeypatch.setattr(doctor_mod, "package_digest", lambda _p=None: "a" * 64)

    # Primary GPU < 4096 MiB free -> warns with combined VRAM & --no-local-vlm hint, 1 smi call.
    low_gpus = [
        {"index": 0, "name": "RTX 3090 Ti", "memory_total_mib": 24564, "memory_free_mib": 2048},
        {"index": 1, "name": "RTX 3090", "memory_total_mib": 24576, "memory_free_mib": 20000},
    ]
    fonts_dir, smi_calls = _patch_doctor_baseline(monkeypatch, tmp_path, gpus=low_gpus)
    low_report = run_v8_doctor(work_dir=tmp_path, fonts_dir=fonts_dir)

    assert len(smi_calls) == 1
    assert low_report.ready_for_production is True
    vram_low = low_report.get("vram_headroom")
    assert vram_low is not None
    assert vram_low.status == "warn"
    assert "--no-local-vlm" in vram_low.summary
    assert vram_low.details["primary_free_mib"] == 2048
    assert vram_low.details["combined_free_mib"] == 22048
    assert vram_low.details["recommend_no_local_vlm"] is True
    assert "vram_headroom" in format_doctor_report(low_report)

    # Primary GPU >= 4096 MiB free -> OK with combined VRAM telemetry.
    ok_gpus = [
        {"index": 0, "name": "RTX 3090 Ti", "memory_total_mib": 24564, "memory_free_mib": 4096},
        {"index": 1, "name": "RTX 3090", "memory_total_mib": 24576, "memory_free_mib": 16384},
    ]
    fonts_dir, smi_calls_ok = _patch_doctor_baseline(monkeypatch, tmp_path, gpus=ok_gpus)
    ok_report = run_v8_doctor(work_dir=tmp_path, fonts_dir=fonts_dir)

    assert len(smi_calls_ok) == 1
    vram_ok = ok_report.get("vram_headroom")
    assert vram_ok is not None
    assert vram_ok.status == "ok"
    assert vram_ok.details["combined_free_mib"] == 20480
    assert vram_ok.details["recommend_no_local_vlm"] is False
    assert ok_report.to_dict()["vram_headroom"]["status"] == "ok"


def test_doctor_wsl_asr_receipt_warns_when_missing_and_ok_when_synced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    digest = "0123456789abcdef" + "f" * 48
    runtime_root = tmp_path / "wsl-asr"
    monkeypatch.setenv("HAWEDIT_WSL_RUNTIME", str(runtime_root))
    monkeypatch.setattr(doctor_mod, "package_digest", lambda _p=None: digest)

    gpus = [
        {"index": 0, "name": "RTX 3090 Ti", "memory_total_mib": 24564, "memory_free_mib": 12000}
    ]
    fonts_dir, _ = _patch_doctor_baseline(monkeypatch, tmp_path, gpus=gpus, wsl_asr_up=True)

    # Missing .ready while WSL ASR is running -> warn with actionable sync command, never fail core.
    missing_report = run_v8_doctor(work_dir=tmp_path, fonts_dir=fonts_dir)
    assert missing_report.ready_for_production is True
    receipt_missing = missing_report.get("wsl_asr_receipt")
    assert receipt_missing is not None
    assert receipt_missing.status == "warn"
    assert "python -m hawedit.wsl_setup" in receipt_missing.summary
    assert receipt_missing.details["receipt_present"] is False
    assert receipt_missing.details["wsl_asr_running"] is True

    # Write matching .ready receipt under sources/<source_sha256[:16]>/.ready -> OK.
    ready_file = runtime_root / "sources" / digest[:16] / ".ready"
    ready_file.parent.mkdir(parents=True, exist_ok=True)
    ready_file.write_text(json.dumps({"schema": 2, "source_sha256": digest}), encoding="utf-8")

    synced_report = run_v8_doctor(work_dir=tmp_path, fonts_dir=fonts_dir)
    receipt_ok = synced_report.get("wsl_asr_receipt")
    assert receipt_ok is not None
    assert receipt_ok.status == "ok"
    assert receipt_ok.details["receipt_present"] is True
    assert receipt_ok.details["digest_matched"] is True
    assert receipt_ok.details["sync_command"] is None

    # Stale/mismatched digest in .ready -> warn.
    ready_file.write_text(json.dumps({"schema": 2, "source_sha256": "b" * 64}), encoding="utf-8")
    stale_report = run_v8_doctor(work_dir=tmp_path, fonts_dir=fonts_dir)
    receipt_stale = stale_report.get("wsl_asr_receipt")
    assert receipt_stale is not None
    assert receipt_stale.status == "warn"
    assert receipt_stale.details["digest_matched"] is False


def test_episode_clip_item_serializes_research_metrics_backward_compatibly(tmp_path: Path) -> None:
    compile_res = _make_stub_compile_result(tmp_path / "out", clip_id="clip-01")
    pack = ClientDeliveryPack(
        clip_id="clip-01",
        mp4_path=compile_res.output_mp4,
        srt_path=tmp_path / "clip-01.v8.srt",
        edl_path=tmp_path / "clip-01.v8.edl",
        otio_path=tmp_path / "clip-01.v8.otio",
        cover_png_path=tmp_path / "clip-01.v8.cover.png",
        director_json_path=compile_res.script_path,
        grill_json_path=None,
        hook_title_ckb=compile_res.script.hook_title_ckb,
        duration_ms=32_000,
        grill_passed=True,
        grill_summary="PASSED",
        double_cuts_count=0,
        trailing_cuts_count=0,
        long_silences_count=0,
        face_share=1.0,
        loudness_lufs=-14.0,
        true_peak_dbtp=-1.0,
        overlay_cleaned=True,
        overlay_bytes_reclaimed=0,
    )

    legacy_item = V8EpisodeClipItem(
        rank=1,
        clip_id="clip-01",
        sentence_indices=(0, 1),
        clip_in_ms=0,
        clip_out_ms=32_000,
        discovery_score=0.9,
        discovery_reason="hook",
        compile_result=compile_res,
        delivery_pack=pack,
        wall_time_s=1.25,
    )
    assert legacy_item.research_metrics == {}
    assert "research_metrics" not in legacy_item.to_dict()

    metrics_item = V8EpisodeClipItem(
        rank=1,
        clip_id="clip-01",
        sentence_indices=(0, 1),
        clip_in_ms=0,
        clip_out_ms=32_000,
        discovery_score=0.9,
        discovery_reason="hook",
        compile_result=compile_res,
        delivery_pack=pack,
        wall_time_s=1.25,
        research_metrics={"lra_lu": 5.2, "vmaf_score": 94.1, "word_repairs_count": 2},
    )
    serialized = metrics_item.to_dict()
    assert serialized["research_metrics"] == {
        "lra_lu": 5.2,
        "vmaf_score": 94.1,
        "word_repairs_count": 2,
    }
    assert json.loads(json.dumps(serialized))["research_metrics"]["vmaf_score"] == 94.1


def test_compile_v8_episode_extracts_word_repairs_and_grill_research_metrics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @dataclass(frozen=True)
    class _ExtendedGrillReport:
        mp4_path: Path
        duration_ms: int
        fps: float
        frame_count: int
        cut_times_s: tuple[float, ...]
        double_cuts: tuple[tuple[float, float], ...]
        trailing_cuts: tuple[float, ...]
        long_silences: tuple[tuple[float, float], ...]
        audio_flat_factor: float
        passed: bool
        defects: tuple[str, ...]
        lra_lu: float
        max_seam_click_db: float
        crop_jitter_px_rms: float
        eye_line_y_ratio: float
        subtitle_p95_cps: float
        subtitle_max_cps: float
        vmaf_score: float

        def to_dict(self) -> dict[str, Any]:
            return {
                "mp4_path": str(self.mp4_path),
                "duration_ms": self.duration_ms,
                "passed": self.passed,
                "lra_lu": self.lra_lu,
                "vmaf_score": self.vmaf_score,
            }

    @dataclass(frozen=True)
    class _RubricItem:
        criterion: str
        score: float

        def to_dict(self) -> dict[str, Any]:
            return {"criterion": self.criterion, "score": self.score}

    words_payload = [
        {"w": f"وشەی{i}", "start_ms": i * 800, "end_ms": i * 800 + 650, "conf": 0.98}
        for i in range(45)
    ]
    transcript_json = tmp_path / "ep.transcript.raw.json"
    transcript_json.write_text(
        json.dumps({"words": words_payload}, ensure_ascii=False), encoding="utf-8"
    )
    source_mp4 = tmp_path / "ep.mp4"
    source_mp4.write_bytes(b"SOURCE_VIDEO")

    repairs = (
        WordRepair(word_index=0, original="وشەی0", repaired="ئایا", reason="asr fix"),
        WordRepair(word_index=1, original="وشەی1", repaired="ژیری", reason="asr fix"),
    )

    def _fake_compiler(**kwargs: Any) -> V8CompileResult:
        clip_id = str(kwargs["clip_id"])
        out_dir = Path(kwargs["out_dir"])
        mp4 = out_dir / f"{clip_id}.v8.mp4"
        ext_grill = _ExtendedGrillReport(
            mp4_path=mp4,
            duration_ms=35_000,
            fps=25.0,
            frame_count=875,
            cut_times_s=(5.0,),
            double_cuts=(),
            trailing_cuts=(),
            long_silences=(),
            audio_flat_factor=0.0,
            passed=True,
            defects=(),
            lra_lu=4.8,
            max_seam_click_db=-38.5,
            crop_jitter_px_rms=1.4,
            eye_line_y_ratio=0.33,
            subtitle_p95_cps=15.2,
            subtitle_max_cps=18.0,
            vmaf_score=95.6,
        )
        return _make_stub_compile_result(
            out_dir,
            clip_id=clip_id,
            duration_ms=35_000,
            word_repairs=repairs,
            grill_report=ext_grill,
        )

    recipe = MultiCutStoryRecipe(
        story_id="s-01",
        hook_title_ckb="ئایا ژیری دەستکرد گۆڕانکاری دەکات؟",
        keep_spans=(WordSpan(start_word_idx=0, end_word_idx=44, role="hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="چیرۆکێکی تەواو و سەرنجڕاکێش",
        viral_score=0.92,
    )
    rubric_recipe = SimpleNamespace(
        story_id=recipe.story_id,
        hook_title_ckb=recipe.hook_title_ckb,
        keep_spans=recipe.keep_spans,
        drop_ranges=recipe.drop_ranges,
        visual_cues=recipe.visual_cues,
        rationale_ckb=recipe.rationale_ckb,
        viral_score=recipe.viral_score,
        cold_open_span=None,
        retention_rubric=(_RubricItem("hook_strength", 9.5),),
    )

    monkeypatch.setattr(episode_mod, "refine_story_pruning", lambda _w, r, **_kw: r)
    monkeypatch.setattr(
        episode_mod,
        "verify_story_meaning_preservation",
        lambda _w, _r, **_kw: (
            rubric_recipe,
            MeaningVerificationResult(True, (), "ok", "test-model"),
        ),
    )
    monkeypatch.setattr(episode_mod, "find_ffmpeg", lambda: None)

    result = compile_v8_episode(
        source_mp4,
        tmp_path / "episode_out",
        transcript_path=transcript_json,
        story_recipes=(recipe,),
        config=V8EpisodeConfig(director="local-omni", max_clips=1, enable_local_vlm=False),
        clip_compiler=_fake_compiler,
        cover_extractor=lambda _mp4, dst, _t: _make_fake_png(dst),
    )

    assert len(result.clips) == 1
    expected_metrics = {
        "lra_lu": 4.8,
        "max_seam_click_db": -38.5,
        "crop_jitter_px_rms": 1.4,
        "eye_line_y_ratio": 0.33,
        "subtitle_p95_cps": 15.2,
        "subtitle_max_cps": 18.0,
        "vmaf_score": 95.6,
        "word_repairs_count": 2,
        "retention_rubric": [{"criterion": "hook_strength", "score": 9.5}],
    }
    assert result.clips[0].research_metrics == expected_metrics

    ep_doc = json.loads(result.episode_json_path.read_text(encoding="utf-8"))
    assert ep_doc["clips"][0]["research_metrics"] == expected_metrics
    assert ep_doc["config"]["enable_local_vlm"] is False
