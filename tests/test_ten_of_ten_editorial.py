"""EARS acceptance tests for HawEdit 10/10 Editorial Engine & Cactus Mirage (D-424)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest
from numpy.typing import NDArray

from hawedit.credentials import PIXABAY_API_KEY
from hawedit.render import BRollItem, build_broll_overlay_clause
from hawedit.shot_plan import ProtectedContentRegion, ProtectedRegionKind
from hawedit.transcripts import Word
from hawedit.v8.__main__ import build_episode_parser
from hawedit.v8.broll import (
    resolve_visual_cues_to_broll,
    search_local_broll,
    search_pixabay_broll,
)
from hawedit.v8.compiler import (
    V8CompileConfig,
    VideoGrillReport,
    apply_word_repairs_with_index_map,
    remap_caption_beats_after_repairs,
)
from hawedit.v8.director import OfflineRestrainedDirector
from hawedit.v8.doctor import run_v8_doctor
from hawedit.v8.editorial_polish import (
    detect_kurdish_asr_suspects,
    polish_clip_editorial_ckb,
)
from hawedit.v8.episode import V8EpisodeConfig
from hawedit.v8.schema import (
    CAMERA_MAX_MOVING_FRACTION,
    CAMERA_MAX_SCALE,
    CaptionBeat,
    DirectorScript,
    WordRepair,
    validate_director_script,
)
from hawedit.v8.story_editor import (
    MultiCutStoryRecipe,
    VisualCue,
    WordSpan,
    _snap_keep_spans_to_clause_bounds,
    _splice_breaks_clause,
    compile_story_to_assembly_spans,
)
from hawedit.v8.visual_aware import (
    VisualAwareError,
    resolve_vlm_backend,
    run_local_video_awareness,
)
from hawedit.visual_saliency import analyze_visual_saliency
from hawedit.web import _build_v8_episode_config, _parse_v8_repurpose_payload


def _make_words(
    tokens: list[str],
    *,
    step_ms: int = 320,
    gap_ms: int = 60,
    confs: list[float] | None = None,
) -> tuple[Word, ...]:
    out: list[Word] = []
    t = 0
    for idx, tok in enumerate(tokens):
        c = confs[idx] if confs is not None else 0.95
        out.append(Word(w=tok, start_ms=t, end_ms=t + step_ms, conf=c))
        t += step_ms + gap_ms
    return tuple(out)


def _write_png(path: Path) -> Path:
    img = np.full((180, 320, 3), 50, dtype=np.uint8)
    cv2.rectangle(img, (40, 40), (280, 140), (220, 190, 40), -1)
    assert cv2.imwrite(str(path), img)
    return path


def _write_mp4(path: Path, n_frames: int = 10, fps: float = 5.0) -> Path:
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")  # type: ignore[attr-defined]
    writer = cv2.VideoWriter(str(path), fourcc, fps, (320, 180))
    assert writer.isOpened()
    for i in range(n_frames):
        writer.write(np.full((180, 320, 3), 30 + i * 6, dtype=np.uint8))
    writer.release()
    return path


class _MirageGateStub:
    def __init__(self, *, reject_if_substr: str = "watermark") -> None:
        self.reject_if_substr = reject_if_substr
        self.call_count = 0

    def describe(self, image: NDArray[np.uint8], **settings: Any) -> Mapping[str, Any]:
        self.call_count += 1
        mean_val = float(image.mean())
        if mean_val < 20.0:
            return {
                "objects": [{"label": "rocket", "bbox": [0.2, 0.2, 0.8, 0.8], "confidence": 0.9}],
                "text": [{"text": "Shutterstock Preview Only"}],
                "events": ["launch"],
            }
        return {
            "objects": [{"label": "spacecraft", "bbox": [0.2, 0.1, 0.8, 0.9], "confidence": 0.93}],
            "text": [],
            "events": ["orbiting moon"],
            "summary": "spacecraft orbiting dark moon",
        }

    def extract(
        self, image: NDArray[np.uint8], form: Mapping[str, Any], **settings: Any
    ) -> Mapping[str, Any]:
        mean_val = float(image.mean())
        return {
            "framing_quality": "clean_cinematic",
            "has_watermark_or_ui_clutter": "yes" if mean_val < 20.0 else "no",
            "dominant_subject_region": "center",
        }


def test_clause_safe_cutting_prevents_showcase_micro_fragments_and_mid_clause_cuts() -> None:
    """REQ-04: real 5/10 showcase cut-sentence bugs are blocked deterministically."""
    # 1. Opening recovery for loanword compound predicate ('لیمیت دەکا') recovers subject.
    w_ai = _make_words(["زیرەکیی", "دەستکرد", "تواناکانمان", "لیمیت", "دەکا", "بەڵام", "باشە"])
    snapped_ai = _snap_keep_spans_to_clause_bounds(w_ai, (WordSpan(3, 6, "hook"),))
    assert snapped_ai[0].start_word_idx == 0

    # 2. Opening recovery restores stripped demonstrative ('ئەو') before 'گەشتانەی'.
    w_cos = _make_words(["باسی", "ئەو", "گەشتانەی", "کە", "بۆ", "مانگ", "دەکرێن", "دەکەین"])
    snapped_cos = _snap_keep_spans_to_clause_bounds(w_cos, (WordSpan(2, 7, "hook"),))
    assert snapped_cos[0].start_word_idx == 1

    # 3. Multi-word preposition ('بە ناوی <X>'), intensifier ('کە زۆر <ADJ>'), and
    #    directional complement ('ئەچێتەوە <DEST>') refuse mid-clause drops.
    w_prep = _make_words(["پرۆژەیەک", "بە", "ناوی", "ئارتێمیس", "لە", "مانگ", "دەستپێدەکات"])
    assert _splice_breaks_clause(w_prep, 3, 4, set(range(len(w_prep))), {3, 4}) is True

    w_int = _make_words(["شتێکە", "کە", "زۆر", "گرنگە", "و", "دیارە"])
    assert _splice_breaks_clause(w_int, 3, 4, set(range(len(w_int))), {3, 4}) is True

    w_dir = _make_words(["دانەیەکیان", "ئەچێتەوە", "ماڵی", "ئەوی", "تر", "تەواو"])
    assert _splice_breaks_clause(w_dir, 2, 4, set(range(len(w_dir))), {2, 3, 4}) is True

    # 4. Coalescence merges < 1,100 ms interior fragment back across clean pause.
    #    Build 3 runs where middle run is 500 ms separated by 900 ms pauses (< 1,500 ms).
    frag_words = (
        Word("سڵاو", 0, 700, 0.95),
        Word("هاوڕێیان", 750, 1_500, 0.95),
        Word("ئەمڕۆ", 1_550, 2_400, 0.95),
        # 900 ms pause -> 550 ms interior fragment -> 900 ms pause -> closing clause
        Word("تەنها", 3_300, 3_850, 0.95),
        Word("بابەتێکی", 4_750, 5_500, 0.95),
        Word("گرنگ", 5_550, 6_300, 0.95),
        Word("دەکەین", 6_350, 7_200, 0.95),
    )
    recipe = MultiCutStoryRecipe(
        story_id="s-frag",
        hook_title_ckb="تاقیکردنەوەی بڕین",
        keep_spans=(WordSpan(0, 6, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="تاقیکردنەوەی بڕین",
        viral_score=90.0,
    )
    compiled = compile_story_to_assembly_spans(
        frag_words, recipe, max_internal_pause_ms=850, auto_prune_fillers=False
    )
    assert all(sp.duration_ms >= 1_100 for sp in compiled.assembly_spans)


def test_multi_token_word_repairs_merge_split_delete_and_suspect_gating() -> None:
    """REQ-05: replace/merge/split/delete preserve timing, remap beats, and flag suspects."""
    words = _make_words(
        ["ئەم", "کاڵکوڵەی", "شنی", "دابەشیەکەین", "ماددە", "ماددە", "مۆدەی"],
        step_ms=300,
        gap_ms=50,
        confs=[0.96, 0.52, 0.48, 0.91, 0.92, 0.90, 0.40],
    )

    suspects = detect_kurdish_asr_suspects(words)
    assert "merge-candidate" in suspects[1] and "merge-candidate" in suspects[2]
    assert "split-candidate" in suspects[3]
    assert "stutter-delete" in suspects[5]
    assert any(tag.startswith("low_conf:") for tag in suspects[6])

    repairs = (
        WordRepair(
            word_index=1,
            end_word_index=2,
            op="merge",
            original="کاڵکوڵەی شنی",
            repaired="کاڵکوڵەیشنی",
            reason="merge split loanword",
        ),
        WordRepair(
            word_index=3,
            op="split",
            original="دابەشیەکەین",
            repaired="دابەشی ئەکەین",
            reason="split glued Sorani verb",
        ),
        WordRepair(
            word_index=5,
            op="delete",
            original="ماددە",
            repaired="",
            reason="remove duplicate stutter",
        ),
        WordRepair(
            word_index=6,
            original="مۆدەی",
            repaired="مۆدێل",
            reason="phonetic loanword fix",
        ),
    )
    # Legacy 4-key wire compatibility for standard replace + round-trip for multi-token ops.
    assert set(repairs[3].to_dict().keys()) == {"word_index", "original", "repaired", "reason"}
    for rep in repairs:
        assert WordRepair.from_dict(rep.to_dict()) == rep

    script = DirectorScript(
        clip_id="multi-tok",
        hook_title_ckb="تاقیکردنەوەی دەقی کوردی",
        word_repairs=repairs,
        caption_beats=(
            CaptionBeat(word_indices=(0, 1, 2), power_word_index=1),
            CaptionBeat(word_indices=(3, 4), power_word_index=3),
            CaptionBeat(word_indices=(5, 6), power_word_index=6),
        ),
    )
    validate_director_script(script, duration_ms=5_000, words=words)

    repaired, idx_map = apply_word_repairs_with_index_map(words, repairs)
    assert [w.w for w in repaired] == [
        "ئەم",
        "کاڵکوڵەیشنی",
        "دابەشی",
        "ئەکەین",
        "ماددە",
        "مۆدێل",
    ]
    # Merged span keeps outer start/end timestamps; split span is strictly monotonic.
    assert repaired[1].start_ms == words[1].start_ms
    assert repaired[1].end_ms == words[2].end_ms
    assert repaired[2].start_ms == words[3].start_ms
    assert repaired[2].end_ms == repaired[3].start_ms
    assert repaired[3].end_ms == words[3].end_ms

    remapped_beats = remap_caption_beats_after_repairs(script.caption_beats, idx_map, len(repaired))
    assert remapped_beats[0].word_indices == (0, 1)
    assert remapped_beats[0].power_word_index == 1
    assert remapped_beats[1].word_indices == (2, 3, 4)
    assert remapped_beats[2].word_indices == (5,)
    assert remapped_beats[2].power_word_index == 5

    # Auto-resolution of enable_audio_proofread on audio-capable vs non-audio directors.
    assert V8CompileConfig(director_backend="gemini").enable_audio_proofread is True
    assert V8CompileConfig(director_backend="offline").enable_audio_proofread is False
    assert V8EpisodeConfig(director="gemini").enable_audio_proofread is True
    assert V8EpisodeConfig(director="offline").enable_audio_proofread is False


def test_vlm_backend_resolution_strict_fail_stop_and_visual_grounded_polish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-06: explicit vlm_backend resolution, Mirage CPU VLM, and visual-grounded polish."""
    assert resolve_vlm_backend("off") == "off"

    vid = _write_mp4(tmp_path / "sample.mp4")
    vg = run_local_video_awareness(
        vid,
        2_000,
        backend="cactus-mirage",
        strict=True,
        mirage_runner=_MirageGateStub(),
    )
    assert vg is not None
    assert vg.models_used == ("cactus/mirage",)
    assert vg.sv6d_lines

    # Visual saliency merges Mirage object obstacles cleanly.
    extra = (
        ProtectedContentRegion(
            region_id="mirage_0_0_phone",
            kind=ProtectedRegionKind.DEMONSTRATION,
            box=(0.3, 0.3, 0.7, 0.7),
            importance=0.9,
            description="Mirage detected phone",
            start_ms=0,
            end_ms=2_000,
        ),
    )
    sal = analyze_visual_saliency(
        vid, 0, 2_000, enable_temporal_graphics=False, extra_protected_regions=extra
    )
    assert "cactus_mirage_objects" in sal.backends_used
    assert any(r.region_id == "mirage_0_0_phone" for r in sal.protected_regions)

    # Visual context injects into polish_clip_editorial_ckb prompt and multi-token repairs parse.
    captured_prompt: dict[str, str] = {}

    def _fake_tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, bytes]:
        if url.endswith("/models"):
            return 200, json.dumps({"data": [{"id": "qwen-test"}]}).encode("utf-8")
        assert body is not None
        req = json.loads(body.decode("utf-8"))
        captured_prompt["user"] = str(req["messages"][1]["content"])
        reply = {
            "hook_title_ckb": "چۆن زیرەکی دەستکرد کارەکە دەگۆڕێت",
            "word_repairs": [
                {
                    "word_index": 1,
                    "end_word_index": 2,
                    "op": "merge",
                    "original": "کاڵکوڵەی شنی",
                    "repaired": "کاڵکوڵەیشنی",
                    "reason": "split loanword",
                }
            ],
            "insight_cards": [],
            "visual_cues": [],
        }
        return 200, json.dumps({"choices": [{"message": {"content": json.dumps(reply)}}]}).encode(
            "utf-8"
        )

    words = _make_words(["چۆن", "کاڵکوڵەی", "شنی", "زیرەکی", "دەستکرد", "کارەکە", "دەگۆڕێت"])
    res = polish_clip_editorial_ckb(
        words,
        duration_ms=5_000,
        backend="local-omni",
        base_url="http://127.0.0.1:1234/v1",
        transport=_fake_tx,
        visual_context=("VideoChat3 SV6D: subject | 1.5 | host holding a tablet",),
    )
    assert "host holding a tablet" in captured_prompt["user"]
    assert len(res.word_repairs) == 1
    assert res.word_repairs[0].op == "merge"
    assert res.word_repairs[0].repaired == "کاڵکوڵەیشنی"

    # Strict failure when cuda-4b requested without checkpoints.
    with pytest.raises(VisualAwareError):
        resolve_vlm_backend(
            "cuda-4b",
            videochat3_dir=tmp_path / "missing_vc",
            timelens2_dir=tmp_path / "missing_tl",
            gpu_python=tmp_path / "missing_py",
        )


def test_pixabay_broll_and_hybrid_mirage_gemini_cascade(tmp_path: Path) -> None:
    """REQ-07: Pixabay stock, Mirage-tagged local B-roll, and Mirage watermark QA gate."""
    assert PIXABAY_API_KEY == "PIXABAY_API_KEY"

    # 1. Local B-roll matches via Mirage visual tags even when filename has zero keyword overlap.
    local_dir = tmp_path / "studio_broll"
    local_dir.mkdir()
    clip = _write_png(local_dir / "IMG_9012.png")
    clip.with_name("IMG_9012.png.provenance.json").write_text(
        json.dumps(
            {
                "provider": "local_studio",
                "license_name": "local_studio_commercial",
                "mirage_tags": ["spacecraft", "orbiting moon", "dark cosmos"],
            }
        ),
        encoding="utf-8",
    )
    matched = search_local_broll(
        local_dir, "spacecraft orbiting moon", cache_dir=tmp_path / "cache"
    )
    assert matched is not None
    assert matched.path == clip

    # 2. Pixabay fetcher enforces HTTPS allowlist and stages cleanly.
    fake_mp4_bytes = b"\x00\x00\x00\x18ftypmp42" + b"x" * 20_000

    def _pixabay_tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, bytes]:
        if "pixabay.com/api/videos/" in url:
            return (
                200,
                json.dumps(
                    {
                        "hits": [
                            {
                                "videos": {
                                    "medium": {
                                        "url": "https://cdn.pixabay.com/video/2026/demo.mp4",
                                        "width": 1280,
                                    }
                                }
                            }
                        ]
                    }
                ).encode("utf-8"),
            )
        assert url == "https://cdn.pixabay.com/video/2026/demo.mp4"
        return 200, fake_mp4_bytes

    pb_asset = search_pixabay_broll(
        "space rocket",
        tmp_path / "pb_cache",
        api_key="test-pb-key",
        transport=_pixabay_tx,
    )
    assert pb_asset is not None
    assert pb_asset.provider == "pixabay"
    assert pb_asset.license_name == "Pixabay Commercial License"
    assert pb_asset.is_video is True

    # 3. Mirage CPU gate rejects watermarked dark frame (mean < 20) and approves clean frame.
    wm_dir = tmp_path / "wm_broll"
    wm_dir.mkdir()
    dark_wm = wm_dir / "rocket_launch.png"
    assert cv2.imwrite(str(dark_wm), np.full((180, 320, 3), 5, dtype=np.uint8))
    dark_wm.with_name("rocket_launch.png.provenance.json").write_text(
        json.dumps({"provider": "local", "license_name": "local_studio_commercial"}),
        encoding="utf-8",
    )
    stats: dict[str, int] = {}
    cues = (
        VisualCue(
            anchor_word_idx=0,
            duration_ms=2_600,
            layout="broll_fullscreen",
            query_en="rocket launch",
        ),
    )
    items, _cards = resolve_visual_cues_to_broll(
        cues,
        {0: 5_000},
        duration_ms=20_000,
        cache_dir=tmp_path / "c2",
        broll_dir=wm_dir,
        enable_web_stock=False,
        enable_ai_images=False,
        verify_with_gemini=False,
        verify_with_mirage=True,
        mirage_runner=_MirageGateStub(),
        mirage_stats=stats,
        max_broll_items=4,
    )
    assert items == ()
    assert stats.get("rejected") == 1


def test_dynamic_motion_118x_closeup_clamp_ken_burns_and_jl_cuts(tmp_path: Path) -> None:
    """REQ-08: 1.00-1.18x active camera moves, varied Ken Burns filters, and 10/10 Grill fields."""
    assert pytest.approx(1.18) == CAMERA_MAX_SCALE
    assert pytest.approx(0.38) == CAMERA_MAX_MOVING_FRACTION

    img = _write_png(tmp_path / "still.png")
    for style, expected_frag in (
        ("zoom_in", "1.0+0.10*on"),
        ("zoom_out", "1.10-0.10*on"),
        ("pan_lr", "(iw-iw/zoom)*on"),
        ("pan_rl", "(iw-iw/zoom)*(1-on"),
    ):
        clause, _ = build_broll_overlay_clause(
            1,
            BRollItem(
                path=img,
                start_ms=4_000,
                duration_ms=2_500,
                position="fullscreen",
                width=1080,
                ken_burns=True,
                ken_burns_style=style,
            ),
            0,
            "[v0]",
            fps=25.0,
        )
        assert expected_frag in clause

    words = _make_words([f"وشە{i}" for i in range(90)], step_ms=500, gap_ms=60)
    scores = [0.2] * len(words)
    for idx in (18, 36, 54, 72, 82):
        scores[idx] = 2.4
    moves = OfflineRestrainedDirector._plan_restrained_camera_moves(
        words=words,
        energy_scores=scores,
        duration_ms=50_000,
        shot_cuts_ms=(12_000, 24_000, 36_000),
        jump_cuts_ms=((8_000, 900), (20_000, 1_100)),
        strict_cut_aligned=True,
    )
    assert len(moves) >= 2
    assert all(1.00 <= m.scale_start <= 1.18 and 1.00 <= m.scale_end <= 1.18 for m in moves)

    report = VideoGrillReport(
        mp4_path=tmp_path / "out.mp4",
        duration_ms=48_000,
        fps=25.0,
        frame_count=1200,
        cut_times_s=(8.0, 20.0),
        double_cuts=(),
        trailing_cuts=(),
        long_silences=(),
        audio_flat_factor=0.0,
        passed=True,
        defects=(),
        micro_fragment_count=0,
        broll_count=4,
        visual_beat_count=6,
        active_camera_moves=5,
        moving_camera_pct=28.5,
        vlm_models_used=("MCG-NJU/VideoChat3-4B", "MCG-NJU/TimeLens2-4B", "cactus/mirage"),
        mirage_broll_rejections=2,
        multi_token_repairs_applied=3,
    )
    d = report.to_dict()
    assert d["broll_count"] == 4
    assert d["visual_beat_count"] == 6
    assert d["mirage_broll_rejections"] == 2
    assert d["multi_token_repairs_applied"] == 3


def test_ten_of_ten_pro_cli_studio_doctor_and_grill_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-09: CLI --pro flags, web.py V8 options, confidential refusals, and Doctor probes."""
    ep_parser = build_episode_parser()
    parsed = ep_parser.parse_args(
        ["ep.mp4", "--out-dir", str(tmp_path), "--pro", "--vlm-backend", "cactus-mirage"]
    )
    assert parsed.silence_threshold_ms == 650
    assert parsed.silence_target_gap_ms == 190
    assert parsed.max_broll_items == 4
    assert parsed.vlm_backend == "cactus-mirage"

    # Studio Web parser accepts new 10/10 options and keeps confidential egress refusal strict.
    _src_id, _eng, norm = _parse_v8_repurpose_payload(
        {
            "schema": 1,
            "source_id": "a" * 32,
            "client_token": "tok-ten-of-ten-0001",
            "options": {
                "engine": "v8",
                "director": "gemini",
                "allow_web_stock": True,
                "show_cards": True,
                "show_hook_banner": True,
                "enable_mirage_qa": True,
                "vlm_backend": "auto",
                "camera_planner": "semi-markov",
                "max_broll_items": 4,
                "silence_threshold_ms": 650,
                "cloud_consent_token": "tok-ten-of-ten-0001",
            },
        }
    )
    assert norm["vlm_backend"] == "auto"
    assert norm["enable_mirage_qa"] is True
    assert norm["show_cards"] is True
    assert norm["camera_planner"] == "semi-markov"
    cfg = _build_v8_episode_config(V8EpisodeConfig, norm)
    assert cfg.vlm_backend == "auto"
    assert cfg.enable_mirage_qa is True
    assert cfg.max_broll_items == 4
    assert cfg.silence_threshold_ms == 650

    # Confidential mode allows Cactus Mirage (100% local CPU) while still refusing web stock.
    _src_c, _eng_c, conf_norm = _parse_v8_repurpose_payload(
        {
            "schema": 1,
            "source_id": "a" * 32,
            "client_token": "tok-ten-of-ten-0002",
            "options": {
                "engine": "v8",
                "director": "offline",
                "confidential": True,
                "vlm_backend": "cactus-mirage",
                "enable_mirage_qa": True,
            },
        }
    )
    assert conf_norm["vlm_backend"] == "cactus-mirage"
    with pytest.raises(ValueError, match="confidential mode refuses allow_web_stock"):
        _parse_v8_repurpose_payload(
            {
                "schema": 1,
                "source_id": "a" * 32,
                "client_token": "tok-ten-of-ten-0003",
                "options": {
                    "engine": "v8",
                    "director": "offline",
                    "confidential": True,
                    "allow_web_stock": True,
                },
            }
        )

    # Doctor exposes local_vlm_4b, cactus_mirage, and broll_providers without breaking core 7.
    doc = run_v8_doctor(work_dir=tmp_path, http_timeout_s=0.2)
    doc_dict = doc.to_dict()
    assert len(doc_dict["checks"]) == 7
    assert doc_dict["local_vlm_4b"] is not None
    assert doc_dict["cactus_mirage"] is not None
    assert doc_dict["broll_providers"] is not None
    assert doc.get("cactus_mirage") is not None
    assert doc.get("broll_providers") is not None


def test_spoken_year_merge_digit_split_merge_and_micro_fragment_bridge() -> None:
    """Real-world Sorani year triples, digit-split merges, and 1-word micro-fragment fusion."""
    from hawedit.v8.editorial_polish import (
        _is_safe_multi_token_repair,
        repair_kurdish_spoken_years,
    )
    from hawedit.v8.story_editor import (
        DropRange,
        MultiCutStoryRecipe,
        WordSpan,
        compile_story_to_assembly_spans,
    )

    # 1. Deterministic Sorani spoken-year merges: "2000 و 30" -> "2030", "2000 و پەنجە" -> "2050".
    yr_words = _make_words(["لەدوای", "2000", "و", "30", "تا", "2000", "و", "پەنجە", "مرۆڤ"])
    yr_repairs = repair_kurdish_spoken_years(yr_words)
    assert len(yr_repairs) == 2
    assert (yr_repairs[0].word_index, yr_repairs[0].end_word_index, yr_repairs[0].repaired) == (
        1,
        3,
        "2030",
    )
    assert (yr_repairs[1].word_index, yr_repairs[1].end_word_index, yr_repairs[1].repaired) == (
        5,
        7,
        "2050",
    )
    merged_words, _ = apply_word_repairs_with_index_map(yr_words, yr_repairs)
    assert [w.w for w in merged_words] == ["لەدوای", "2030", "تا", "2050", "مرۆڤ"]

    # 2. Multi-token safety allows stray-"1" Kurdish merges and 4-digit year merges.
    split_words = _make_words(["چوومەتە", "سەیدە", "لە", "1", "دەرمانێکم"])
    assert _is_safe_multi_token_repair(
        split_words, op="merge", word_index=1, end_word_index=3, repaired="سەیدەلییەک"
    )
    assert _is_safe_multi_token_repair(
        yr_words, op="merge", word_index=1, end_word_index=3, repaired="2030"
    )

    # 3. Interior < 1,100 ms micro-run separated by 1 dropped word bridges cleanly (0 micro-frags).
    story_words = _make_words(
        [
            "سەرەتا",
            "پلانێکی",
            "گرنگە",
            "بۆ",
            "داهاتووی",
            "مرۆڤ",
            "لەسەر",
            "مانگ",
            "و",
            "مەریخ",
            "ئێ",  # dropped filler #1
            "ئەو",  # 2-word micro-run (640 ms)
            "پلانەش",
            "ئا",  # dropped filler #2 (1 word between micro-run and next span)
            "زۆر",
            "بە",
            "چڕی",
            "کاری",
            "لەسەر",
            "دەکرێت",
            "لە",
            "جیهاندا",
        ],
        step_ms=320,
    )
    recipe = MultiCutStoryRecipe(
        story_id="micro-bridge",
        hook_title_ckb="پلانی داهاتووی مرۆڤ لەسەر مانگ",
        keep_spans=(WordSpan(0, len(story_words) - 1, "hook"),),
        drop_ranges=(
            DropRange(10, 10, "filler", "pause"),
            DropRange(13, 13, "filler", "pause"),
        ),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=90.0,
    )
    compiled = compile_story_to_assembly_spans(story_words, recipe)
    assert all(sp.duration_ms >= 1_100 for sp in compiled.assembly_spans)


def test_multi_token_repairs_with_editorial_otio_export(tmp_path: Path) -> None:
    """merge + split + delete + replace WordRepairs export cleanly to signed Editorial IR & OTIO."""
    from hawedit.v8.compiler import SubtitleArtifact, V8CompileConfig, compile_v8_clip
    from hawedit.v8.schema import CameraMove, CaptionBeat, CritiqueVerdict, DirectorScript

    src = tmp_path / "clip.mp4"
    src.write_bytes(b"ftypmp42" + b"\x00" * 64)
    words = _make_words(
        ["لەدوای", "2000", "و", "30", "ناتەوان", "مرۆڤ", "مرۆڤ", "دەژی", "کۆتای"],
        step_ms=400,
    )
    script = DirectorScript(
        clip_id="mt-otio",
        hook_title_ckb="داهاتووی مرۆڤ لەدوای 2030",
        word_repairs=(
            WordRepair(1, "2000 و 30", "2030", "year merge", end_word_index=3, op="merge"),
            WordRepair(4, "ناتەوان", "نا تەبعەن", "split glued", op="split"),
            WordRepair(6, "مرۆڤ", "", "stutter delete", op="delete"),
            WordRepair(8, "کۆتای", "کۆتایی", "orthography"),
        ),
        camera_moves=(CameraMove(0, 2_000, "locked", 1.0, 1.0, "steady"),),
        caption_beats=(
            CaptionBeat((0,)),
            CaptionBeat((1, 2, 3), power_word_index=1),
            CaptionBeat((4, 5, 6), power_word_index=4),
            CaptionBeat((7, 8), power_word_index=8),
        ),
    )

    class _Dir:
        def direct_clip(self, **_kw: Any) -> DirectorScript:
            return script

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            return CritiqueVerdict(approved=True, score=0.98)

    class _Sub:
        def render_subtitles(self, **kw: Any) -> SubtitleArtifact:
            ass = kw["out_dir"] / f"{kw['script'].clip_id}.v8.ass"
            ass.write_text("[Script Info]\n", encoding="utf-8")
            return SubtitleArtifact(engine="skia", ass_path=ass, overlay_path=None)

    class _Rnd:
        def render_clip_media(self, **kw: Any) -> Path:
            out_p: Path = kw["output_mp4"]
            out_p.write_bytes(b"mp4-rendered")
            return out_p

    res = compile_v8_clip(
        source_mp4=src,
        clip_id="mt-otio",
        clip_in_ms=0,
        clip_out_ms=5_000,
        words=words,
        out_dir=tmp_path / "out",
        config=V8CompileConfig(
            director_backend="offline",
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
            export_otio=True,
        ),
        director=_Dir(),
        subtitle_renderer=_Sub(),
        clip_renderer=_Rnd(),
    )
    assert res.editorial_plan_path is not None and res.editorial_plan_path.is_file()
    assert res.otio_path is not None and res.otio_path.is_file()
    assert [w.w for w in res.repaired_words] == [
        "لەدوای",
        "2030",
        "نا",
        "تەبعەن",
        "مرۆڤ",
        "دەژی",
        "کۆتایی",
    ]


def test_detect_kurdish_asr_suspects_is_scale_adaptive_across_ctc_regimes() -> None:
    """Scale-adaptive suspect gating avoids 99.9% low_conf spam on collapsed or low-scale CTC."""
    # 1. Collapsed pre-blank=0 scale (median ~0.005): zero low_conf spam, structural tags survive.
    collapsed_tokens = [
        "ئەمڕۆ",
        "کاڵکوڵەی",
        "شنی",
        "دابەشیەکەین",
        "ماددە",
        "ماددە",
        *[f"وشەی{i}" for i in range(14)],
    ]
    collapsed_words = _make_words(
        collapsed_tokens,
        confs=[0.004, 0.001, 0.002, 0.005, 0.006, 0.005, *([0.005] * 14)],
    )
    s_collapsed = detect_kurdish_asr_suspects(collapsed_words)
    assert not any(tag.startswith("low_conf:") for tags in s_collapsed.values() for tag in tags)
    assert "merge-candidate" in s_collapsed[1] and "merge-candidate" in s_collapsed[2]
    assert "split-candidate" in s_collapsed[3]
    assert "stutter-delete" in s_collapsed[5]

    # 2. Lower post-blank=0 podcast scale (median ~0.45): only bottom <=15% get low_conf tags.
    low_scale_confs = [0.02, 0.05, 0.25, *([0.45] * 12), *([0.82] * 5)]
    low_scale_words = _make_words([f"وشە{i}" for i in range(20)], confs=low_scale_confs)
    s_low = detect_kurdish_asr_suspects(low_scale_words)
    low_flagged = [i for i, tags in s_low.items() if any(t.startswith("low_conf:") for t in tags)]
    assert low_flagged == [0, 1]

    # 3. High-confidence recording (median 0.85, >25% below 0.65): caps low_conf at p20.
    hi_confs = [0.15, 0.25, 0.35, 0.45, 0.50, 0.55, 0.60, *([0.85] * 13)]
    hi_words = _make_words([f"بابەت{i}" for i in range(20)], confs=hi_confs)
    s_hi = detect_kurdish_asr_suspects(hi_words)
    hi_flagged = [i for i, tags in s_hi.items() if any(t.startswith("low_conf:") for t in tags)]
    assert len(hi_flagged) <= 4 and 0 in hi_flagged and 1 in hi_flagged
