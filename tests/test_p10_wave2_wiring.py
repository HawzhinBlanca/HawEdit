"""Regression & integration tests for P10 Wave-2 core wiring (Items 1-13)."""

from __future__ import annotations

import json
import math
import subprocess
import tempfile
import threading
import types
import wave
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from hawedit.assembly import AssemblySpan
from hawedit.render import BRollItem, Encoder
from hawedit.sentences import Sentence
from hawedit.transcripts import Word
from hawedit.v8 import __main__ as v8_main
from hawedit.v8 import compiler as compiler_mod
from hawedit.v8 import episode as episode_mod
from hawedit.v8 import omni_http_asr
from hawedit.v8.compiler import (
    DefaultV8ClipRenderer,
    DefaultV8SubtitleRenderer,
    LockedCropWindow,
    SubtitleArtifact,
    V8CompileConfig,
    V8CompileError,
    VideoGrillReport,
    _detect_in_span_splice_flashes_ms,
    _filter_hallucinated_fused_echo_repairs,
    _resolve_safe_hook_y_top_px,
    _validate_grounded_cards,
    apply_word_repairs_with_index_map,
    compile_v8_clip,
    composite_subtitle_overlay_onto_clean_base,
    measure_audio_seam_clicks_db,
    remap_caption_beats_after_repairs,
    strip_laughter_tokens_with_index_map,
)
from hawedit.v8.delivery_pack import ClientDeliveryPack
from hawedit.v8.director import DirectorUnavailable
from hawedit.v8.editorial_polish import EditorialPolishResult
from hawedit.v8.episode import V8EpisodeConfig, V8EpisodeError, compile_v8_episode
from hawedit.v8.episode_proxy import EpisodeMediaProxy, EpisodeProxyError
from hawedit.v8.schema import (
    CaptionBeat,
    CritiqueVerdict,
    DirectorScript,
    VisualInterrupt,
    WordRepair,
    validate_director_script,
)
from hawedit.v8.story_editor import MultiCutStoryRecipe, VisualCue, WordSpan
from hawedit.v8.styles import get_client_style_preset
from hawedit.v8.tiktok_subs import build_viral_tiktok_ass, overlay_band_metadata_path
from hawedit.visual_saliency import VisualSaliencyTimeline


def _make_wav(path: Path, *, duration_s: float = 1.0, sr: int = 16_000) -> Path:
    n = int(round(duration_s * sr))
    pcm = np.zeros(n, dtype=np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return path


def _make_ckb_words(count: int = 12, *, step_ms: int = 2_400) -> tuple[Word, ...]:
    vocab = (
        "ئەمە",
        "چیرۆکێکی",
        "ڕاستەقینەیە",
        "کە",
        "هەموو",
        "کەس",
        "پێویستە",
        "بزانێت",
        "لە",
        "ژیانی",
        "ئەمڕۆدا",
        "گرنگە",
    )
    return tuple(
        Word(
            w=vocab[i % len(vocab)],
            start_ms=i * step_ms + 100,
            end_ms=(i + 1) * step_ms - 100,
            conf=0.95,
        )
        for i in range(count)
    )


def _passing_grill(mp4_path: Path, duration_ms: int = 28_000) -> VideoGrillReport:
    return VideoGrillReport(
        mp4_path=mp4_path,
        duration_ms=duration_ms,
        fps=25.0,
        frame_count=int(round(duration_ms * 25 / 1000)),
        cut_times_s=(),
        double_cuts=(),
        trailing_cuts=(),
        long_silences=(),
        audio_flat_factor=0.0,
        passed=True,
        defects=(),
    )


# ---------------------------------------------------------------------------
# Item 1: Hook face-overlap bypass (r07-mc bug #1)
# ---------------------------------------------------------------------------


def test_item1_hook_safe_y_never_bypasses_face_ioa_for_top_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Even when raw_hook_y=140.0 (< 0.45*1920), _resolve_safe_hook_y_top_px evaluates all
    # candidates against opening_faces in [0, 2400ms] instead of early-returning base_y!
    hook_2line = "بۆچی مۆدێلە بەهێزەکانی AI سنووردار دەکرێن؟"
    y_resolved = _resolve_safe_hook_y_top_px(
        140.0,
        hook_text=hook_2line,
        caption_y_center_px=1380,
        face_boxes_ms=((800, 2_400, 150, 740),),
        platform_profile="reels",
        canvas_h=1920,
    )
    assert y_resolved >= 740.0 + 24.0
    assert y_resolved + 204 + 36 <= 1380 - 95

    # When top has 0.0 face IoA, top-clamped base_y still wins cleanly.
    y_clear_top = _resolve_safe_hook_y_top_px(
        140.0,
        hook_text="سەردێڕی کورت",
        caption_y_center_px=1380,
        face_boxes_ms=((0, 2_400, 480, 820),),
        platform_profile="reels",
        canvas_h=1920,
    )
    assert y_clear_top < 350.0

    # End-to-end check: crops[0] is wide (0..600ms, face_h=140/1080=0.13), crops[1] is closeup
    # (600..2400ms, face_h=300/1080=0.28 >= 0.22). Compiler must check ANY opening crop in
    # [0, 2400ms], not only crops[0], so the hook lands safely below the closeup chin.
    src = tmp_path / "src.mp4"
    src.write_bytes(b"mp4-fake")
    wav = _make_wav(tmp_path / "clip.wav")
    words = _make_ckb_words(10, step_ms=600)
    (tmp_path / "Vazirmatn.ttf").write_bytes(b"font")

    monkeypatch.setattr(compiler_mod, "_resolve_fonts_dir", lambda _x=None: tmp_path)
    monkeypatch.setattr(
        compiler_mod,
        "_prepare_real_timeline",
        lambda **_kw: compiler_mod._PreparedTimeline(
            source_width=1920,
            source_height=1080,
            source_fps=25.0,
            effective_duration_ms=6_000,
            effective_words=words,
            raw_shot_cuts_ms=(600,),
            effective_shot_cuts_ms=(600,),
            effective_jump_cuts_ms=(),
            silence_plan=None,
            assembly_spans=None,
            clip_wav_path=wav,
            proxy_mp4_path=src,
            director_proxy_mp4=None,
        ),
    )
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_kw: VisualSaliencyTimeline((), (), (), (), ("test",)),
    )
    monkeypatch.setattr(compiler_mod, "analyze_shot_visual_profiles", lambda *_a, **_kw: ())
    monkeypatch.setattr(compiler_mod, "apply_visual_groundings_to_profiles", lambda p, _g: p)
    monkeypatch.setattr(compiler_mod, "preflight_asd_onnx", lambda *_a, **_kw: None)

    def _fake_crops(self: Any, **_kw: Any) -> tuple[LockedCropWindow, ...]:
        self.last_proxy_dims = (640, 360)
        return (
            LockedCropWindow(0, 600, 960, 500, 140, 1),  # wide shot
            LockedCropWindow(600, 6_000, 960, 320, 300, 1),  # closeup >= 0.22 inside [0, 2400ms]
        )

    monkeypatch.setattr(
        compiler_mod.DefaultV8ActiveSpeakerTracker, "plan_locked_crops", _fake_crops
    )
    captured_hook_ys: list[float] = []

    def _fake_render_ov(*_a: Any, **kw: Any) -> Path:
        captured_hook_ys.append(float(kw["hook_y_top_px"]))
        out_p: Path = kw["output_mov_or_mkv"]
        out_p.write_bytes(b"mov")
        return out_p

    monkeypatch.setattr(compiler_mod, "render_tiktok_overlay_video", _fake_render_ov)
    monkeypatch.setattr(
        compiler_mod.DefaultV8ClipRenderer,
        "render_clip_media",
        lambda _self, **kw: (kw["output_mp4"].write_bytes(b"mp4"), kw["output_mp4"])[1],
    )

    class _StubDir:
        def direct_clip(self, **kw: Any) -> DirectorScript:
            return DirectorScript(clip_id=kw["clip_id"], hook_title_ckb=hook_2line)

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            return CritiqueVerdict(approved=True, score=95.0)

    compile_v8_clip(
        source_mp4=src,
        clip_id="item1-closeup",
        clip_in_ms=0,
        clip_out_ms=6_000,
        words=words,
        out_dir=tmp_path / "out",
        config=V8CompileConfig(
            show_hook_banner=True,
            enable_asd=True,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
            sub_engine="skia",
        ),
        director=_StubDir(),
    )
    assert captured_hook_ys and captured_hook_ys[-1] > 700.0


# ---------------------------------------------------------------------------
# Item 2: Outer tail-cut guard (860ms window + >=450ms tail spans)
# ---------------------------------------------------------------------------


def test_item2_outer_tail_cut_guard_860ms_and_short_450ms_span(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proxy = tmp_path / "proxy.mp4"
    proxy.write_bytes(b"proxy-bytes-1234567890")
    dummy_word = Word(w="سڵاو", start_ms=0, end_ms=500, conf=0.95)
    sent = Sentence(words=(dummy_word,), complete=True)

    # Case A: 840 ms trailing cut (> old 800ms, <= new 860ms) on a normal last span.
    spans_840 = (
        AssemblySpan(0, 0, 4_000, 4_000, (sent,)),
        AssemblySpan(1, 10_000, 12_000, 2_000, (sent,)),
    )
    # Total CFR duration = 6000 ms; cut at 5160 ms => 840 ms from end!
    monkeypatch.setattr(compiler_mod, "_resolve_ffmpeg", lambda _f=None: tmp_path / "ffmpeg")
    monkeypatch.setattr(compiler_mod, "_scan_gray_mad_cuts_ms", lambda *_a, **_kw: (5_160,))
    res_840 = _detect_in_span_splice_flashes_ms(proxy, spans_840, fps=25.0)
    assert res_840[-1].video_tail_freeze_ms == 840

    # Case B: Short 520 ms last span (>= 450ms floor) with trailing cut 320 ms before end
    # (320 < 520 - 80 = 440 ms => valid freeze!).
    spans_short = (
        AssemblySpan(0, 0, 4_000, 4_000, (sent,)),
        AssemblySpan(1, 10_000, 10_520, 520, (sent,)),
    )
    # Total CFR = 4520 ms; cut at 4200 ms => 320 ms from end!
    monkeypatch.setattr(compiler_mod, "_scan_gray_mad_cuts_ms", lambda *_a, **_kw: (4_200,))
    res_short = _detect_in_span_splice_flashes_ms(proxy, spans_short, fps=25.0)
    assert res_short[-1].video_tail_freeze_ms == 320

    # Case C: Still respects tf < sp.duration_ms - 80 (460 ms freeze on 520 ms span is rejected).
    monkeypatch.setattr(compiler_mod, "_scan_gray_mad_cuts_ms", lambda *_a, **_kw: (4_060,))
    res_too_big = _detect_in_span_splice_flashes_ms(proxy, spans_short, fps=25.0)
    assert res_too_big[-1].video_tail_freeze_ms == 0


# ---------------------------------------------------------------------------
# Item 3: Seam click sibilant false-positive guard
# ---------------------------------------------------------------------------


def test_item3_seam_click_rejects_sibilant_burst_catches_real_step_click() -> None:
    sr = 48_000
    n = sr * 2
    cut_idx = sr  # 1000 ms

    # 1. Natural /s/ sibilant: localized high-frequency oscillation (~10 samples around cut)
    #    has low median across +-3..16 quiet neighbors (so impulse_ratio > 6x), but high p90_nbr
    #    and adjacent peak+-1..2 diffs (ratio ~1.3x-1.5x < 2.0x) => cleanly REJECTED!
    sibilant = np.zeros(n, dtype=np.float64)
    rng = np.random.default_rng(42)
    sibilant += rng.normal(0.0, 20.0, size=n)
    # Inject a 12-sample oscillating sibilant burst right across cut_idx.
    for k in range(-6, 6):
        env = math.sin(math.pi * (k + 6) / 12.0)
        sibilant[cut_idx + k] += (1.0 if (k % 2 == 0) else -1.0) * 6500.0 * env
    sib_db, sib_defects = measure_audio_seam_clicks_db(
        np.clip(sibilant, -32767, 32767).astype(np.int16), sr, (1_000,)
    )
    assert sib_db == 0.0
    assert sib_defects == ()

    # 2. Genuine AAC-encoded Dirac step click: single sharp discontinuity (+14000) with small
    #    pre/post ringing (~1200) => seam_peak / p90_nbr >> 2.2 AND seam_peak / adj2_max >> 2.0!
    step = np.zeros(n, dtype=np.float64)
    step += rng.normal(0.0, 20.0, size=n)
    step[cut_idx - 1] += 800.0
    step[cut_idx:] += 14_000.0
    step[cut_idx + 1 :] -= 900.0
    click_db, click_defects = measure_audio_seam_clicks_db(
        np.clip(step, -32767, 32767).astype(np.int16), sr, (1_000,)
    )
    assert click_db is not None and click_db > 20.0
    assert len(click_defects) == 1 and "seam_click:" in click_defects[0]


# ---------------------------------------------------------------------------
# Item 4 & Item 5 & Item 11: Widened 0.370 corner cards, talking-head bio, SSD temp overlay
# ---------------------------------------------------------------------------


def test_item4_5_11_corner_cards_speaker_bio_and_ssd_temp_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "Vazirmatn.ttf").write_bytes(b"font")
    monkeypatch.setattr(compiler_mod, "_resolve_fonts_dir", lambda _x=None: tmp_path)

    # Item 5 + Item 11: DefaultV8SubtitleRenderer with fullscreen B-roll + keep_overlay=False.
    sub = DefaultV8SubtitleRenderer(
        fonts_dir=tmp_path,
        speaker_bio=("هاوژین", "پێشکەشکار"),
        end_card=("سەبسکرایب بکە", None, "@hawedit"),
        keep_overlay=False,
    )
    dummy_broll = tmp_path / "clip_br.mp4"
    dummy_broll.write_bytes(b"br")
    sub.set_broll_boxes(
        (
            BRollItem(path=dummy_broll, start_ms=1_500, duration_ms=5_000, position="fullscreen"),
            BRollItem(path=dummy_broll, start_ms=10_000, duration_ms=2_000, position="top_pip"),
        )
    )
    # Only fullscreen B-roll blocks speaker bio (top_pip does not!).
    assert sub._fullscreen_broll_windows_ms == ((1_500, 6_500),)
    sub.set_split_screen_windows(((12_000, 15_000),))

    captured_ass_bio: list[Any] = []
    captured_skia_bio: list[Any] = []
    captured_skia_out: list[Path] = []
    captured_hf_bio: list[Any] = []

    def _spy_ass(*a: Any, **kw: Any) -> str:
        captured_ass_bio.append(kw.get("speaker_bio_window_ms"))
        return build_viral_tiktok_ass(*a, **kw)

    def _spy_skia(*_a: Any, **kw: Any) -> Path:
        captured_skia_bio.append(kw.get("speaker_bio_window_ms"))
        p: Path = kw["output_mov_or_mkv"]
        captured_skia_out.append(p)
        p.write_bytes(b"skia-mov")
        return p

    def _spy_hf(*_a: Any, **kw: Any) -> Path:
        captured_hf_bio.append(kw.get("speaker_bio_window_ms"))
        p: Path = kw["output_mov_or_webm"]
        p.write_bytes(b"hf-mov")
        return p

    monkeypatch.setattr(compiler_mod, "build_viral_tiktok_ass", _spy_ass)
    monkeypatch.setattr(compiler_mod, "render_tiktok_overlay_video", _spy_skia)
    monkeypatch.setattr(compiler_mod, "render_hyperframes_overlay_video", _spy_hf)

    out_dir = tmp_path / "hdd_out"
    out_dir.mkdir()
    words = _make_ckb_words(8, step_ms=2_000)
    script = DirectorScript(clip_id="bio-ssd", hook_title_ckb="سەردێڕ")
    art_skia = sub.render_subtitles(
        words=words, script=script, clip_duration_ms=20_000, out_dir=out_dir, engine="skia"
    )
    art_hf = sub.render_subtitles(
        words=words, script=script, clip_duration_ms=20_000, out_dir=out_dir, engine="hyperframes"
    )
    try:
        # Fullscreen B-roll [1500, 6500] pushes bio window to [6500, 10100]!
        assert captured_ass_bio == [(6_500, 10_100), (6_500, 10_100)]
        assert captured_skia_bio == [(6_500, 10_100)]
        assert captured_hf_bio == [(6_500, 10_100)]
        # keep_overlay=False stages overlay under tempfile.gettempdir() (SSD), NOT out_dir!
        temp_root = Path(tempfile.gettempdir()).resolve()
        assert art_skia.overlay_path is not None
        assert art_skia.overlay_path.resolve().parent == temp_root
        assert art_hf.overlay_path is not None
        assert art_hf.overlay_path.resolve().parent == temp_root
        assert not (out_dir / "bio-ssd.v8.overlay.mov").exists()
    finally:
        for art in (art_skia, art_hf):
            if art.overlay_path is not None:
                art.overlay_path.unlink(missing_ok=True)
                overlay_band_metadata_path(art.overlay_path).unlink(missing_ok=True)

    # Item 4: Grill card_bboxes_ms uses 0.370 width (0.045..0.415 / 0.585..0.955).
    src = tmp_path / "src4.mp4"
    src.write_bytes(b"mp4")
    wav = _make_wav(tmp_path / "w4.wav")
    seen_card_bboxes: list[tuple[tuple[int, int, int, int, int, int], ...]] = []

    def _spy_grill(mp4_p: Path, **kw: Any) -> VideoGrillReport:
        seen_card_bboxes.append(tuple(kw.get("card_bboxes_ms", ())))
        return _passing_grill(mp4_p, duration_ms=10_000)

    monkeypatch.setattr(compiler_mod, "grill_rendered_v8_video", _spy_grill)
    monkeypatch.setattr(
        compiler_mod,
        "_prepare_real_timeline",
        lambda **_kw: compiler_mod._PreparedTimeline(
            source_width=1920,
            source_height=1080,
            source_fps=25.0,
            effective_duration_ms=10_000,
            effective_words=words[:4],
            raw_shot_cuts_ms=(),
            effective_shot_cuts_ms=(),
            effective_jump_cuts_ms=(),
            silence_plan=None,
            assembly_spans=None,
            clip_wav_path=wav,
            proxy_mp4_path=src,
            director_proxy_mp4=None,
        ),
    )
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_kw: VisualSaliencyTimeline((), (), (), (), ("test",)),
    )
    monkeypatch.setattr(
        "hawedit.visual_saliency.solve_overlay_card_placements",
        lambda cards, *_a, **_kw: (tuple(cards), ()),
    )
    monkeypatch.setattr(
        compiler_mod.DefaultV8ClipRenderer,
        "render_clip_media",
        lambda _self, **kw: (kw["output_mp4"].write_bytes(b"mp4"), kw["output_mp4"])[1],
    )

    class _CardDir:
        def direct_clip(self, **kw: Any) -> DirectorScript:
            return DirectorScript(
                clip_id=kw["clip_id"],
                hook_title_ckb="سەردێڕ",
                visual_interrupts=(
                    VisualInterrupt(3_000, 5_000, "خاڵ | یەکەم", "upper_left"),
                    VisualInterrupt(6_000, 8_000, "خاڵ | دووەم", "upper_right"),
                ),
            )

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            return CritiqueVerdict(approved=True, score=95.0)

    res4 = compile_v8_clip(
        source_mp4=src,
        clip_id="item4-cards",
        clip_in_ms=0,
        clip_out_ms=10_000,
        words=words[:4],
        out_dir=tmp_path / "out4",
        config=V8CompileConfig(
            show_cards=True,
            enable_asd=False,
            enable_critique=False,
            enable_grill=True,
            enable_local_vlm=False,
            keep_overlay=False,
        ),
        director=_CardDir(),
    )
    assert len(seen_card_bboxes) == 1
    ul_box, ur_box = seen_card_bboxes[0]
    assert (ul_box[2], ul_box[4]) == (int(round(0.045 * 1080)), int(round(0.415 * 1080)))
    assert (ur_box[2], ur_box[4]) == (int(round(0.585 * 1080)), int(round(0.955 * 1080)))
    # Also confirm SSD temp overlay was unlinked in finally when keep_overlay=False!
    assert res4.subtitles.overlay_path is not None
    assert not res4.subtitles.overlay_path.exists()


# ---------------------------------------------------------------------------
# Item 6: _validate_grounded_cards rtl_script, Gemini fallback disable, EN stat fallback
# ---------------------------------------------------------------------------


def test_item6_card_rtl_flag_gemini_no_raw_fallback_and_en_stat_cards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    style = get_client_style_preset("viral_gold")
    # 1. _validate_grounded_cards passes rtl_script=False cleanly for LTR English cards.
    en_words = (
        Word(w="Revenue", start_ms=3_000, end_ms=3_400, conf=0.98),
        Word(w="jumped", start_ms=3_400, end_ms=3_800, conf=0.98),
        Word(w="85%", start_ms=3_800, end_ms=4_300, conf=0.98),
        Word(w="this", start_ms=4_300, end_ms=4_600, conf=0.98),
        Word(w="year", start_ms=4_600, end_ms=5_100, conf=0.98),
    )
    en_card = (VisualInterrupt(3_000, 5_500, "85% | Revenue Growth", "upper_left"),)
    kept_en = _validate_grounded_cards(
        en_card, style=style, source_words=en_words, rtl_script=False
    )
    assert kept_en == en_card

    # 2. Gemini backend disables raw-ASR verbatim insight card fallback when Gemini emits 0 cards.
    src = tmp_path / "src6.mp4"
    src.write_bytes(b"mp4")
    wav = _make_wav(tmp_path / "w6.wav")
    ckb_words = _make_ckb_words(12, step_ms=2_400)
    (tmp_path / "Vazirmatn.ttf").write_bytes(b"font")
    monkeypatch.setattr(compiler_mod, "_resolve_fonts_dir", lambda _x=None: tmp_path)
    insight_calls = {"n": 0}

    def _boom_insight(*_a: Any, **_kw: Any) -> tuple[VisualInterrupt, ...]:
        insight_calls["n"] += 1
        return (VisualInterrupt(5_000, 7_500, "خاڵ | دەقی خاو", "upper_left"),)

    monkeypatch.setattr(compiler_mod, "extract_kurdish_insight_callouts", _boom_insight)
    monkeypatch.setattr(compiler_mod, "extract_kurdish_stat_interrupts", lambda *_a, **_kw: ())
    monkeypatch.setattr(
        "hawedit.v8.editorial_polish.polish_clip_editorial_ckb",
        lambda *_a, **_kw: EditorialPolishResult(
            hook_title_ckb="بۆچی ئەم گۆڕانکارییە گرنگە؟",
            hook_synthesized=True,
            word_repairs=(),
            insight_interrupts=(),
            visual_cues=(),
        ),
    )
    monkeypatch.setattr(
        "hawedit.v8.editorial_polish.audit_sorani_coherence_ckb", lambda *_a, **_kw: ()
    )
    monkeypatch.setattr(
        compiler_mod,
        "_prepare_real_timeline",
        lambda **_kw: compiler_mod._PreparedTimeline(
            source_width=1920,
            source_height=1080,
            source_fps=25.0,
            effective_duration_ms=28_800,
            effective_words=ckb_words,
            raw_shot_cuts_ms=(),
            effective_shot_cuts_ms=(),
            effective_jump_cuts_ms=(),
            silence_plan=None,
            assembly_spans=None,
            clip_wav_path=wav,
            proxy_mp4_path=src,
            director_proxy_mp4=None,
        ),
    )
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_kw: VisualSaliencyTimeline((), (), (), (), ("test",)),
    )
    monkeypatch.setattr(
        compiler_mod.DefaultV8ClipRenderer,
        "render_clip_media",
        lambda _self, **kw: (kw["output_mp4"].write_bytes(b"mp4"), kw["output_mp4"])[1],
    )
    monkeypatch.setattr(
        compiler_mod,
        "render_tiktok_overlay_video",
        lambda *_a, **kw: (kw["output_mov_or_mkv"].write_bytes(b"mov"), kw["output_mov_or_mkv"])[1],
    )

    class _ZeroCardDir:
        def direct_clip(self, **kw: Any) -> DirectorScript:
            return DirectorScript(
                clip_id=kw["clip_id"], hook_title_ckb="بۆچی ئەم گۆڕانکارییە گرنگە؟"
            )

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            return CritiqueVerdict(approved=True, score=95.0)

    monkeypatch.setattr(compiler_mod, "create_director_brain", lambda *_a, **_kw: _ZeroCardDir())
    res_gem = compile_v8_clip(
        source_mp4=src,
        clip_id="item6-gemini-no-fb",
        clip_in_ms=0,
        clip_out_ms=28_800,
        words=ckb_words,
        out_dir=tmp_path / "out_gem",
        config=V8CompileConfig(
            director_backend="gemini",
            show_cards=True,
            enable_asd=False,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
            enable_broll=False,
        ),
    )
    assert insight_calls["n"] == 0
    assert res_gem.script.visual_interrupts == ()

    # 3. --lang en with 0 LLM cards invokes extract_english_stat_interrupts!
    en_clip_words = (
        Word(w="Today", start_ms=200, end_ms=600, conf=0.98),
        Word(w="we", start_ms=600, end_ms=900, conf=0.98),
        Word(w="saw", start_ms=900, end_ms=1_200, conf=0.98),
        Word(w="revenue", start_ms=4_000, end_ms=4_600, conf=0.98),
        Word(w="grow", start_ms=4_600, end_ms=5_000, conf=0.98),
        Word(w="85%", start_ms=5_000, end_ms=5_600, conf=0.98),
        Word(w="across", start_ms=5_600, end_ms=6_100, conf=0.98),
        Word(w="global", start_ms=6_100, end_ms=6_600, conf=0.98),
        Word(w="markets", start_ms=6_600, end_ms=7_200, conf=0.98),
        Word(w="reaching", start_ms=14_000, end_ms=14_600, conf=0.98),
        Word(w="$10", start_ms=14_600, end_ms=15_100, conf=0.98),
        Word(w="million", start_ms=15_100, end_ms=15_800, conf=0.98),
        Word(w="in", start_ms=15_800, end_ms=16_100, conf=0.98),
        Word(w="profit", start_ms=16_100, end_ms=16_800, conf=0.98),
    )
    monkeypatch.setattr(
        compiler_mod,
        "_prepare_real_timeline",
        lambda **_kw: compiler_mod._PreparedTimeline(
            source_width=1920,
            source_height=1080,
            source_fps=25.0,
            effective_duration_ms=24_000,
            effective_words=en_clip_words,
            raw_shot_cuts_ms=(),
            effective_shot_cuts_ms=(),
            effective_jump_cuts_ms=(),
            silence_plan=None,
            assembly_spans=None,
            clip_wav_path=wav,
            proxy_mp4_path=src,
            director_proxy_mp4=None,
        ),
    )
    monkeypatch.setattr(
        "hawedit.v8.editorial_polish.polish_clip_editorial_ckb",
        lambda *_a, **_kw: EditorialPolishResult(
            hook_title_ckb="Why Revenue Surged Fast",
            hook_synthesized=True,
            word_repairs=(),
            insight_interrupts=(),
            visual_cues=(),
        ),
    )
    res_en = compile_v8_clip(
        source_mp4=src,
        clip_id="item6-en-stats",
        clip_in_ms=0,
        clip_out_ms=24_000,
        words=en_clip_words,
        out_dir=tmp_path / "out_en",
        config=V8CompileConfig(
            director_backend="gemini",
            language="en",
            show_cards=True,
            enable_asd=False,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
            enable_broll=False,
        ),
    )
    assert len(res_en.script.visual_interrupts) >= 1
    assert any(
        "85%" in vi.text_ckb or "$10M" in vi.text_ckb for vi in res_en.script.visual_interrupts
    )


# ---------------------------------------------------------------------------
# Item 7: Fused-echo hallucination rejection + laughter stripping 1:1 parity
# ---------------------------------------------------------------------------


def test_item7_fused_echo_rejection_and_laughter_stripping_parity(tmp_path: Path) -> None:
    # 1. Fused-echo replace repair is rejected while real replace/merge repairs survive.
    words = (
        Word(w="بەو", start_ms=0, end_ms=300, conf=0.95),
        Word(w="جۆرەیە", start_ms=300, end_ms=700, conf=0.95),
        Word(w="جارێکە", start_ms=700, end_ms=1_100, conf=0.95),
        Word(w="هاهاها", start_ms=1_100, end_ms=1_500, conf=0.90),
        Word(w="باشە", start_ms=1_500, end_ms=1_900, conf=0.95),
    )
    bogus = WordRepair(word_index=2, original="جارێکە", repaired="بەوجۆرەیە", reason="echo")
    valid = WordRepair(word_index=4, original="باشە", repaired="باشترە", reason="real")
    filtered = _filter_hallucinated_fused_echo_repairs(words, (bogus, valid))
    assert filtered == (valid,)

    # 2. Pure laughter stripping preserves exact index map for ckb and en (never empties all).
    stripped_ckb, map_ckb = strip_laughter_tokens_with_index_map(words, language="ckb")
    assert [w.w for w in stripped_ckb] == ["بەو", "جۆرەیە", "جارێکە", "باشە"]
    assert map_ckb == {0: (0,), 1: (1,), 2: (2,), 3: (), 4: (3,)}

    en_words = (
        Word(w="That", start_ms=0, end_ms=300, conf=0.98),
        Word(w="haha", start_ms=300, end_ms=500, conf=0.90),
        Word(w="[laughter]", start_ms=500, end_ms=700, conf=0.90),
        Word(w="(laughs)", start_ms=700, end_ms=900, conf=0.90),
        Word(w="hahaha!", start_ms=900, end_ms=1_100, conf=0.90),
        Word(w="worked", start_ms=1_100, end_ms=1_500, conf=0.98),
    )
    stripped_en, map_en = strip_laughter_tokens_with_index_map(en_words, language="en")
    assert [w.w for w in stripped_en] == ["That", "worked"]
    assert map_en == {0: (0,), 1: (), 2: (), 3: (), 4: (), 5: (1,)}

    # All-laughter input is preserved rather than crashing on 0 words.
    only_laugh = (Word(w="هاهاها", start_ms=0, end_ms=500, conf=0.9),)
    kept_all, map_all = strip_laughter_tokens_with_index_map(only_laugh, language="ckb")
    assert kept_all == only_laugh and map_all == {0: (0,)}

    # 3. End-to-end inside compile_v8_clip: caption_beats + .words.json + .v8.srt stay 1:1.
    src = tmp_path / "src7.mp4"
    src.write_bytes(b"mp4")

    class _Dir7:
        def direct_clip(self, **kw: Any) -> DirectorScript:
            return DirectorScript(
                clip_id=kw["clip_id"],
                hook_title_ckb="سەردێڕی باش",
                word_repairs=(bogus, valid),
                caption_beats=(
                    CaptionBeat(word_indices=(3, 4), power_word_index=4, accent_color="#B8FF2E"),
                ),
            )

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            return CritiqueVerdict(approved=True, score=95.0)

    class _Sub7:
        def render_subtitles(self, **kw: Any) -> SubtitleArtifact:
            ass_p = kw["out_dir"] / f"{kw['script'].clip_id}.v8.ass"
            ass_p.write_text("[Script Info]\n", encoding="utf-8")
            return SubtitleArtifact(engine="libass", ass_path=ass_p, chunk_count=1)

    class _Rnd7:
        def render_clip_media(self, **kw: Any) -> Path:
            out_p: Path = kw["output_mp4"]
            out_p.write_bytes(b"mp4")
            return out_p

    out7 = tmp_path / "out7"
    res7 = compile_v8_clip(
        source_mp4=src,
        clip_id="item7-parity",
        clip_in_ms=0,
        clip_out_ms=2_000,
        words=words,
        out_dir=out7,
        config=V8CompileConfig(
            sub_engine="libass", enable_asd=False, enable_critique=False, enable_grill=False
        ),
        director=_Dir7(),
        subtitle_renderer=_Sub7(),
        clip_renderer=_Rnd7(),
    )
    assert [w.w for w in res7.repaired_words] == ["بەو", "جۆرەیە", "جارێکە", "باشترە"]
    assert res7.script.caption_beats[0].word_indices == (3,)
    assert res7.script.caption_beats[0].power_word_index == 3
    wdoc = json.loads((out7 / "item7-parity.words.json").read_text(encoding="utf-8"))
    assert [w["w"] for w in wdoc["words"]] == ["بەو", "جۆرەیە", "جارێکە", "باشترە"]
    assert "هاهاها" not in json.dumps(wdoc, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Item 8 & Item 9: video_proxy reuse + 3-way parallel Direct || Polish || B-Roll + rollback
# ---------------------------------------------------------------------------


def test_item8_and_item9_director_proxy_and_three_way_parallel_broll_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src89.mp4"
    src.write_bytes(b"mp4")
    dir_proxy = tmp_path / "director_spliced_proxy.mp4"
    dir_proxy.write_bytes(b"proxy-360p-1fps")
    wav = _make_wav(tmp_path / "w89.wav")
    broll_a = tmp_path / "asset_a.jpg"
    broll_a.write_bytes(b"\xff\xd8\xff\xe0" + b"A" * 64)
    broll_b = tmp_path / "asset_b.jpg"
    broll_b.write_bytes(b"\xff\xd8\xff\xe0" + b"B" * 64)
    words = _make_ckb_words(10, step_ms=2_500)
    (tmp_path / "Vazirmatn.ttf").write_bytes(b"font")
    monkeypatch.setattr(compiler_mod, "_resolve_fonts_dir", lambda _x=None: tmp_path)
    monkeypatch.setattr(compiler_mod, "_extract_wav_from_media", lambda *_a, **_kw: wav)

    monkeypatch.setattr(
        compiler_mod,
        "_prepare_real_timeline",
        lambda **_kw: compiler_mod._PreparedTimeline(
            source_width=1920,
            source_height=1080,
            source_fps=25.0,
            effective_duration_ms=25_000,
            effective_words=words,
            raw_shot_cuts_ms=(),
            effective_shot_cuts_ms=(),
            effective_jump_cuts_ms=(),
            silence_plan=None,
            assembly_spans=None,
            clip_wav_path=wav,
            proxy_mp4_path=src,
            director_proxy_mp4=dir_proxy,
        ),
    )
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_kw: VisualSaliencyTimeline((), (), (), (), ("test",)),
    )
    monkeypatch.setattr("hawedit.v8.broll.extract_studio_visual_mood", lambda _p: "warm studio")
    monkeypatch.setattr(
        "hawedit.v8.editorial_polish.audit_sorani_coherence_ckb", lambda *_a, **_kw: ()
    )
    monkeypatch.setattr(
        compiler_mod.DefaultV8ClipRenderer,
        "render_clip_media",
        lambda _self, **kw: (kw["output_mp4"].write_bytes(b"mp4"), kw["output_mp4"])[1],
    )
    monkeypatch.setattr(
        compiler_mod,
        "render_tiktok_overlay_video",
        lambda *_a, **kw: (kw["output_mov_or_mkv"].write_bytes(b"mov"), kw["output_mov_or_mkv"])[1],
    )

    # Barrier of 3 proves Direct, Polish, and Semantic B-Roll are ALL concurrently in flight!
    three_way_barrier = threading.Barrier(3, timeout=3.0)
    seen_video_proxies: list[Path | None] = []
    seen_skip_wiki: list[bool] = []
    broll_calls: list[int] = []

    class _ParallelDir:
        def direct_clip(
            self,
            *,
            source_mp4: Path,
            clip_in_ms: int,
            clip_out_ms: int,
            clip_id: str,
            words: Any,
            shot_cuts_ms: Any = (),
            jump_cuts_ms: Any = (),
            video_proxy: Path | None = None,
            **_kw: Any,
        ) -> DirectorScript:
            _ = (source_mp4, clip_in_ms, clip_out_ms, words, shot_cuts_ms, jump_cuts_ms)
            seen_video_proxies.append(video_proxy)
            three_way_barrier.wait()
            return DirectorScript(clip_id=clip_id, hook_title_ckb="بۆچی ئەم گۆڕانکارییە گرنگە؟")

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            return CritiqueVerdict(approved=True, score=95.0)

    def _parallel_polish(*_a: Any, **_kw: Any) -> EditorialPolishResult:
        three_way_barrier.wait()
        return EditorialPolishResult(
            hook_title_ckb="بۆچی ئەم گۆڕانکارییە گرنگە؟",
            hook_synthesized=True,
            word_repairs=(),
            insight_interrupts=(),
            visual_cues=(
                VisualCue(
                    anchor_word_idx=7,
                    query_en="modern tech office",
                    layout="broll_fullscreen",
                    duration_ms=2_500,
                ),
            ),
        )

    def _parallel_broll(
        cues: Any, *_a: Any, **kw: Any
    ) -> tuple[tuple[BRollItem, ...], tuple[Any, ...]]:
        broll_calls.append(len(cues))
        seen_skip_wiki.append(bool(kw.get("skip_wikimedia_when_ai_enabled")))
        if len(broll_calls) == 1:
            three_way_barrier.wait()
            return (
                (
                    BRollItem(
                        path=broll_a, start_ms=5_000, duration_ms=2_500, position="fullscreen"
                    ),
                ),
                (),
            )
        return (
            (BRollItem(path=broll_b, start_ms=17_000, duration_ms=2_500, position="fullscreen"),),
            (),
        )

    monkeypatch.setattr(compiler_mod, "create_director_brain", lambda *_a, **_kw: _ParallelDir())
    monkeypatch.setattr("hawedit.v8.editorial_polish.polish_clip_editorial_ckb", _parallel_polish)
    monkeypatch.setattr(compiler_mod, "resolve_visual_cues_to_broll", _parallel_broll)

    shared_ids: set[str] = set()
    shared_lock = threading.Lock()
    sem_cues = (
        VisualCue(
            anchor_word_idx=2,
            query_en="kurdish studio microphone",
            layout="broll_fullscreen",
            duration_ms=2_500,
        ),
    )
    res = compile_v8_clip(
        source_mp4=src,
        clip_id="item89-3way",
        clip_in_ms=0,
        clip_out_ms=25_000,
        words=words,
        out_dir=tmp_path / "out89",
        config=V8CompileConfig(
            director_backend="gemini",
            enable_broll=True,
            max_broll_items=2,
            auto_match_broll_lut=False,
            enable_audio_proofread=False,
            enable_asd=False,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
            _shared_used_broll_ids=shared_ids,
            _shared_used_broll_lock=shared_lock,
        ),
        semantic_visual_cues=sem_cues,
        semantic_word_idx_to_ms={2: 5_000},
    )
    assert seen_video_proxies == [dir_proxy]
    assert seen_skip_wiki == [True, True]
    assert len(broll_calls) == 2
    assert len(res.used_broll_asset_ids) == 2
    assert len(shared_ids) == 2

    # Rollback safety: if direct_clip fails while early B-roll claimed an asset, shared_ids clears!
    shared_fail: set[str] = set()
    broll_done = threading.Event()

    class _FailDir:
        def direct_clip(self, **_kw: Any) -> DirectorScript:
            broll_done.wait(timeout=2.0)
            raise DirectorUnavailable("network down")

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            raise AssertionError("unused")

    def _claim_broll(*_a: Any, **_kw: Any) -> tuple[tuple[BRollItem, ...], tuple[Any, ...]]:
        broll_done.set()
        return (
            (BRollItem(path=broll_a, start_ms=5_000, duration_ms=2_500, position="fullscreen"),),
            (),
        )

    monkeypatch.setattr(compiler_mod, "create_director_brain", lambda *_a, **_kw: _FailDir())
    monkeypatch.setattr(
        "hawedit.v8.editorial_polish.polish_clip_editorial_ckb",
        lambda *_a, **_kw: EditorialPolishResult(
            hook_title_ckb="سەردێڕ",
            hook_synthesized=True,
            word_repairs=(),
            insight_interrupts=(),
            visual_cues=(),
        ),
    )
    monkeypatch.setattr(compiler_mod, "resolve_visual_cues_to_broll", _claim_broll)

    with pytest.raises(V8CompileError, match="V8 director failed"):
        compile_v8_clip(
            source_mp4=src,
            clip_id="item9-rollback",
            clip_in_ms=0,
            clip_out_ms=25_000,
            words=words,
            out_dir=tmp_path / "out89_fail",
            config=V8CompileConfig(
                director_backend="gemini",
                enable_broll=True,
                max_broll_items=2,
                auto_match_broll_lut=False,
                enable_audio_proofread=False,
                enable_asd=False,
                enable_critique=False,
                enable_grill=False,
                enable_local_vlm=False,
                _shared_used_broll_ids=shared_fail,
                _shared_used_broll_lock=shared_lock,
            ),
            semantic_visual_cues=sem_cues,
            semantic_word_idx_to_ms={2: 5_000},
        )
    assert shared_fail == set()


# ---------------------------------------------------------------------------
# Item 10: Overlap audit_sorani_coherence_ckb with render_clean_base_media
# ---------------------------------------------------------------------------


def test_item10_coherence_overlaps_clean_base_encode_and_preserves_libass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src10.mp4"
    src.write_bytes(b"mp4")
    wav = _make_wav(tmp_path / "w10.wav")
    words = _make_ckb_words(10, step_ms=1_000)
    (tmp_path / "Vazirmatn.ttf").write_bytes(b"font")
    monkeypatch.setattr(compiler_mod, "_resolve_fonts_dir", lambda _x=None: tmp_path)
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
            clip_wav_path=wav,
            proxy_mp4_path=src,
            director_proxy_mp4=None,
        ),
    )
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_kw: VisualSaliencyTimeline((), (), (), (), ("test",)),
    )
    monkeypatch.setattr(
        "hawedit.v8.editorial_polish.polish_clip_editorial_ckb",
        lambda *_a, **_kw: EditorialPolishResult(
            hook_title_ckb="بۆچی ئەم چیرۆکە گرنگە؟",
            hook_synthesized=True,
            word_repairs=(),
            insight_interrupts=(),
            visual_cues=(),
        ),
    )

    class _Dir10:
        def direct_clip(self, **kw: Any) -> DirectorScript:
            return DirectorScript(clip_id=kw["clip_id"], hook_title_ckb="بۆچی ئەم چیرۆکە گرنگە؟")

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            return CritiqueVerdict(approved=True, score=95.0)

    monkeypatch.setattr(compiler_mod, "create_director_brain", lambda *_a, **_kw: _Dir10())

    # Barrier of 2 proves coherence audit AND render_clean_base_media execute concurrently!
    overlap_barrier = threading.Barrier(2, timeout=3.0)
    rendered_sub_words: list[tuple[str, ...]] = []

    def _coh_overlap(ws: Any, **_kw: Any) -> tuple[WordRepair, ...]:
        overlap_barrier.wait()
        return (WordRepair(word_index=1, original=ws[1].w, repaired="چیرۆکە", reason="coh"),)

    def _base_overlap(_self: Any, **kw: Any) -> Path:
        overlap_barrier.wait()
        p: Path = kw["clean_base_mp4"]
        p.write_bytes(b"clean-base")
        return p

    def _spy_skia(chunks: Any, **_kw: Any) -> Path:
        rendered_sub_words.append(tuple(w.text for ch in chunks for w in ch.words))
        p: Path = _kw["output_mov_or_mkv"]
        p.write_bytes(b"mov")
        return p

    monkeypatch.setattr("hawedit.v8.editorial_polish.audit_sorani_coherence_ckb", _coh_overlap)
    monkeypatch.setattr(
        compiler_mod.DefaultV8ClipRenderer, "render_clean_base_media", _base_overlap
    )
    monkeypatch.setattr(compiler_mod, "render_tiktok_overlay_video", _spy_skia)
    monkeypatch.setattr(
        compiler_mod,
        "composite_subtitle_overlay_onto_clean_base",
        lambda _b, _o, out_mp4, **_kw: (out_mp4.write_bytes(b"final"), out_mp4)[1],
    )

    res = compile_v8_clip(
        source_mp4=src,
        clip_id="item10-overlap",
        clip_in_ms=0,
        clip_out_ms=10_000,
        words=words,
        out_dir=tmp_path / "out10",
        config=V8CompileConfig(
            director_backend="gemini",
            sub_engine="skia",
            keep_clean_base=True,
            enable_coherence_pass=True,
            enable_broll=False,
            enable_asd=False,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
        ),
    )
    assert res.repaired_words[1].w == "چیرۆکە"
    assert rendered_sub_words and rendered_sub_words[0][1] == "چیرۆکە"

    # Libass path stays strictly synchronous (never launches render_clean_base_media).
    libass_order: list[str] = []

    def _libass_coh(*_a: Any, **_kw: Any) -> tuple[WordRepair, ...]:
        libass_order.append("coherence")
        return ()

    def _libass_render(_self: Any, **kw: Any) -> Path:
        libass_order.append("render")
        out_p: Path = kw["output_mp4"]
        out_p.write_bytes(b"mp4")
        return out_p

    monkeypatch.setattr("hawedit.v8.editorial_polish.audit_sorani_coherence_ckb", _libass_coh)
    monkeypatch.setattr(
        compiler_mod.DefaultV8ClipRenderer,
        "render_clean_base_media",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("libass must not call clean_base")),
    )
    monkeypatch.setattr(
        compiler_mod.DefaultV8ClipRenderer,
        "render_clip_media",
        _libass_render,
    )
    compile_v8_clip(
        source_mp4=src,
        clip_id="item10-libass",
        clip_in_ms=0,
        clip_out_ms=10_000,
        words=words,
        out_dir=tmp_path / "out10_libass",
        config=V8CompileConfig(
            director_backend="gemini",
            sub_engine="libass",
            keep_clean_base=True,
            enable_coherence_pass=True,
            enable_broll=False,
            enable_asd=False,
            enable_critique=False,
            enable_grill=False,
            enable_local_vlm=False,
        ),
    )
    assert libass_order == ["coherence", "render"]


# ---------------------------------------------------------------------------
# Item 12: Dual-GPU round-robin, speculative refill, unblocked pre_verified, ASR/proxy overlap
# ---------------------------------------------------------------------------


def test_item12a_composite_and_renderer_forward_gpu_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_mp4 = tmp_path / "base.mp4"
    base_mp4.write_bytes(b"base")
    ov_mov = tmp_path / "ov.mov"
    ov_mov.write_bytes(b"ov")
    out_mp4 = tmp_path / "out.mp4"

    seen_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if "-filter_complex" in cmd and cmd[-1].endswith(".mp4"):
            seen_cmds.append(list(cmd))
            Path(cmd[-1]).write_bytes(b"composited")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(compiler_mod, "_resolve_ffmpeg", lambda _f=None: tmp_path / "ffmpeg")
    monkeypatch.setattr(compiler_mod, "resolve_encoder", lambda _e, _b: Encoder.NVENC)
    monkeypatch.setattr("hawedit.v8.compiler.subprocess.run", _fake_run)

    composite_subtitle_overlay_onto_clean_base(
        base_mp4, ov_mov, out_mp4, encoder="h264_nvenc", gpu_index=1
    )
    assert len(seen_cmds) == 1
    cmd = seen_cmds[0]
    gpu_pos = cmd.index("-gpu")
    assert cmd[gpu_pos + 1] == "1"

    # DefaultV8ClipRenderer forwards gpu_index into render_clip.
    seen_render_gpu: list[int | None] = []
    (tmp_path / "Vazirmatn.ttf").write_bytes(b"font")
    monkeypatch.setattr(compiler_mod, "_resolve_fonts_dir", lambda _x=None: tmp_path)

    def _spy_render_clip(*_a: Any, **kw: Any) -> Any:
        seen_render_gpu.append(kw.get("gpu_index"))
        return types.SimpleNamespace(loudness_pass1=None)

    monkeypatch.setattr(compiler_mod, "render_clip", _spy_render_clip)
    rnd = DefaultV8ClipRenderer(source_width=1920, source_height=1080, gpu_index=1)
    ass_p = tmp_path / "x.ass"
    ass_p.write_text("[Script Info]\n", encoding="utf-8")
    rnd.render_clip_media(
        source_mp4=base_mp4,
        clip_in_ms=0,
        clip_out_ms=2_000,
        script=DirectorScript(clip_id="g1", hook_title_ckb="سەردێڕ"),
        words=(Word(w="سڵاو", start_ms=0, end_ms=500, conf=0.95),),
        camera_filter="",
        camera_jump_cuts_ms=(),
        subtitles=SubtitleArtifact(engine="libass", ass_path=ass_p, chunk_count=1),
        locked_crops=(),
        output_mp4=tmp_path / "r1.mp4",
        config=V8CompileConfig(enable_asd=False, encoder="h264_nvenc"),
    )
    assert seen_render_gpu == [1]


def test_item12b_c_d_dual_gpu_speculative_refill_and_unblocked_prep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "ep12.mp4"
    src.write_bytes(b"mp4")
    wav = _make_wav(tmp_path / "ep12.wav", duration_s=1.0)
    words = tuple(
        Word(w=f"word{i}", start_ms=i * 500, end_ms=i * 500 + 400, conf=0.98) for i in range(40)
    )
    tx = tmp_path / "ep12.words.json"
    tx.write_text(
        json.dumps(
            {
                "words": [
                    {"w": w.w, "start_ms": w.start_ms, "end_ms": w.end_ms, "conf": w.conf}
                    for w in words
                ]
            }
        ),
        encoding="utf-8",
    )
    recipes = tuple(
        MultiCutStoryRecipe(
            story_id=f"story-{i}",
            hook_title_ckb=f"Story {i}",
            keep_spans=(WordSpan(start_word_idx=i * 8, end_word_idx=i * 8 + 7, role="setup"),),
            drop_ranges=(),
            visual_cues=(),
            viral_score=0.95 - i * 0.05,
            rationale_ckb="test",
        )
        for i in range(5)
    )

    monkeypatch.setattr(episode_mod, "detect_cuda_gpu_indices", lambda: (0, 1))
    monkeypatch.setattr(episode_mod, "find_ffmpeg", lambda: None)
    monkeypatch.setattr(episode_mod, "probe_duration_ms", lambda _p, _f: 25_000)
    monkeypatch.setattr(episode_mod, "extract_audio", lambda *_a, **_kw: wav)

    # Track prep concurrency, language propagation, and non-blocking dispatch!
    cand1_compiled_before_cand5_prepped = threading.Event()
    cand5_prep_gate = threading.Event()
    seen_trim_langs: list[str] = []
    seen_co_langs: list[str] = []
    snap_counts: dict[str, int] = {}
    seen_gpu_indices: dict[str, int | None] = {}
    seen_sem_values: list[int] = []
    shared_broll_refs: list[set[str]] = []
    compiles_active = 0
    max_compiles_active = 0
    active_lock = threading.Lock()
    cand3_finished = threading.Event()
    cand12_release = threading.Event()

    def _fake_prune(_w: Any, rec: MultiCutStoryRecipe, **_kw: Any) -> MultiCutStoryRecipe:
        if rec.story_id == "story-4":
            # Block cand 5 until cand 1 starts compiling (proves zero 12-recipe barrier!).
            cand5_prep_gate.wait(timeout=3.0)
        return rec

    def _fake_verify(_w: Any, rec: MultiCutStoryRecipe, **_kw: Any) -> tuple[Any, Any]:
        return rec, types.SimpleNamespace(restored_drop_indices=())

    def _fake_trim(
        _w: Any, rec: MultiCutStoryRecipe, _max_d: int, **kw: Any
    ) -> MultiCutStoryRecipe:
        seen_trim_langs.append(str(kw.get("language")))
        return rec

    def _fake_snap(_w: Any, rec: MultiCutStoryRecipe, **_kw: Any) -> MultiCutStoryRecipe:
        snap_counts[rec.story_id] = snap_counts.get(rec.story_id, 0) + 1
        return rec

    def _fake_synth_co(_w: Any, _rec: MultiCutStoryRecipe, **kw: Any) -> WordSpan | None:
        seen_co_langs.append(str(kw.get("language")))
        return None

    def _fake_compile(**kw: Any) -> Any:
        nonlocal compiles_active, max_compiles_active
        cid: str = kw["clip_id"]
        cfg_in: V8CompileConfig = kw["config"]
        out_dir: Path = kw["out_dir"]
        if cid.endswith("r01-mc"):
            cand1_compiled_before_cand5_prepped.set()
            cand5_prep_gate.set()
        with active_lock:
            compiles_active += 1
            max_compiles_active = max(max_compiles_active, compiles_active)
            seen_gpu_indices[cid] = cfg_in.gpu_index
            if cfg_in._shared_used_broll_ids is not None:
                shared_broll_refs.append(cfg_in._shared_used_broll_ids)
            if cfg_in._render_semaphore is not None:
                seen_sem_values.append(cfg_in._render_semaphore._value)
        try:
            # Let speculative cand 3 (r03-mc) finish FIRST while cand 1 & 2 wait briefly,
            # verifying deterministic rank retention ([r01, r02]) and surplus cleanup of r03!
            if cid.endswith("r03-mc"):
                b_id = "surplus_only_asset"
                if cfg_in._shared_used_broll_ids is not None and cfg_in._shared_used_broll_lock:
                    with cfg_in._shared_used_broll_lock:
                        cfg_in._shared_used_broll_ids.add(b_id)
                (out_dir / f"{cid}.v8.mp4").write_bytes(b"mp4-surplus")
                (out_dir / f"{cid}.words.json").write_text("{}", encoding="utf-8")
                cand3_finished.set()
            else:
                # Wait briefly for speculative r03-mc to finish first!
                cand3_finished.wait(timeout=2.0)
                if cid.endswith("r02-mc"):
                    cand12_release.set()
                b_id = f"kept_asset_{cid}"
                if cfg_in._shared_used_broll_ids is not None and cfg_in._shared_used_broll_lock:
                    with cfg_in._shared_used_broll_lock:
                        cfg_in._shared_used_broll_ids.add(b_id)
                (out_dir / f"{cid}.v8.mp4").write_bytes(b"mp4-kept")
            mp4_p = out_dir / f"{cid}.v8.mp4"
            ass_p = out_dir / f"{cid}.v8.ass"
            ass_p.write_text("[Script Info]\n", encoding="utf-8")
            return types.SimpleNamespace(
                clip_id=cid,
                output_mp4=mp4_p,
                script=DirectorScript(clip_id=cid, hook_title_ckb=kw["semantic_hook_title_ckb"]),
                script_path=out_dir / f"{cid}.director.json",
                repaired_words=kw["words"],
                camera_filter="",
                camera_jump_cuts_ms=(),
                subtitles=SubtitleArtifact(engine="libass", ass_path=ass_p, chunk_count=1),
                locked_crops=(),
                critique=None,
                critique_revisions=0,
                director_backend="gemini",
                sub_engine="libass",
                grill_report=_passing_grill(mp4_p, duration_ms=4_000),
                retained_intervals_ms=((kw["clip_in_ms"], kw["clip_out_ms"]),),
                effective_fps=25.0,
                cold_open_end_ms=None,
                editorial_plan_path=None,
                otio_path=None,
                camera_plan_path=None,
                speech_rescue=None,
                lut_applied=None,
                used_broll_asset_ids=(b_id,),
            )
        finally:
            with active_lock:
                compiles_active -= 1

    def _fake_pack(compile_res: Any, **_kw: Any) -> ClientDeliveryPack:
        out_p = compile_res.output_mp4
        cid = compile_res.clip_id
        for suf in (".v8.srt", ".v8.edl", ".v8.otio", ".v8.cover.png", ".v8.social.zip"):
            out_p.with_name(f"{cid}{suf}").write_bytes(b"x")
        compile_res.script_path.write_text("{}", encoding="utf-8")
        return ClientDeliveryPack(
            clip_id=cid,
            mp4_path=out_p,
            srt_path=out_p.with_name(f"{cid}.v8.srt"),
            edl_path=out_p.with_name(f"{cid}.v8.edl"),
            otio_path=out_p.with_name(f"{cid}.v8.otio"),
            cover_png_path=out_p.with_name(f"{cid}.v8.cover.png"),
            director_json_path=compile_res.script_path,
            grill_json_path=None,
            social_zip_path=out_p.with_name(f"{cid}.v8.social.zip"),
            hook_title_ckb=compile_res.script.hook_title_ckb,
            duration_ms=4_000,
            overlay_cleaned=True,
            overlay_bytes_reclaimed=0,
            grill_passed=True,
        )

    monkeypatch.setattr(episode_mod, "refine_story_pruning", _fake_prune)
    monkeypatch.setattr(episode_mod, "verify_story_meaning_preservation", _fake_verify)
    monkeypatch.setattr(episode_mod, "trim_recipe_to_max_duration", _fake_trim)
    monkeypatch.setattr(episode_mod, "snap_story_bookends_with_llm", _fake_snap)
    monkeypatch.setattr(episode_mod, "synthesize_cold_open_span", _fake_synth_co)
    monkeypatch.setattr(episode_mod, "compile_v8_clip", _fake_compile)
    monkeypatch.setattr(episode_mod, "_REAL_COMPILE_V8_CLIP", _fake_compile)
    monkeypatch.setattr(episode_mod, "write_client_delivery_pack", _fake_pack)
    monkeypatch.setattr(episode_mod, "verify_client_pack_complete", lambda _p: None)
    monkeypatch.setattr(
        episode_mod,
        "write_client_review_html",
        lambda _packs, dest, **_kw: (dest.write_text("<html/>", encoding="utf-8"), dest)[1],
    )

    out_ep = tmp_path / "out_ep12"
    ep_res = compile_v8_episode(
        source=src,
        out_dir=out_ep,
        transcript_path=tx,
        audio_wav_path=wav,
        story_recipes=recipes,
        config=V8EpisodeConfig(
            director="gemini",
            sub_engine="libass",
            max_clips=2,
            cold_open=True,
            min_duration_ms=2_000,
            max_duration_ms=30_000,
            enable_asd=False,
            enable_local_vlm=False,
            language="en",
            overgenerate_candidates=True,
        ),
    )
    # 1. Zero 12-recipe barrier: cand 1 started compiling before cand 5 even finished prep!
    assert cand1_compiled_before_cand5_prepped.is_set()
    # 2. Language propagated to trim_recipe_to_max_duration & synthesize_cold_open_span!
    assert seen_trim_langs and all(lang == "en" for lang in seen_trim_langs)
    assert seen_co_langs and all(lang == "en" for lang in seen_co_langs)
    # 3. Bookend snap ran ONCE per prepared recipe (folded into _prune_and_verify_one, not doubled).
    assert snap_counts.get("story-0") == 1 and snap_counts.get("story-1") == 1
    # 4. Dual-GPU round-robin (cand_idx % 2) & 6-permit NVENC semaphore & auto-scaled 4 workers!
    assert seen_gpu_indices.get(f"{src.stem}-r01-mc") == 1
    assert seen_gpu_indices.get(f"{src.stem}-r02-mc") == 0
    assert seen_gpu_indices.get(f"{src.stem}-r03-mc") == 1
    assert seen_sem_values and max(seen_sem_values) == 6
    assert max_compiles_active >= 3  # speculative reserve headroom ran cand 3 concurrently!
    # 5. Deterministic rank ordering retained [story-0, story-1] & cleaned up surplus r03-mc!
    assert [it.clip_id for it in ep_res.clips] == [f"{src.stem}-r01-mc", f"{src.stem}-r02-mc"]
    assert not (out_ep / f"{src.stem}-r03-mc.v8.mp4").exists()
    assert not (out_ep / f"{src.stem}-r03-mc.words.json").exists()
    assert shared_broll_refs and "surplus_only_asset" not in shared_broll_refs[0]


def test_item12e_stage1_asr_overlaps_episode_proxy_with_fail_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "ep_proxy_overlap.mp4"
    src.write_bytes(b"mp4-content")
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"ff")
    proxy_mp4 = tmp_path / "proxy_640p.mp4"
    proxy_mp4.write_bytes(b"proxy")
    proxy_wav = _make_wav(tmp_path / "proxy_48k.wav")

    # Barrier of 2 proves build_or_load_episode_proxy runs CONCURRENTLY with Stage-1 ASR!
    asr_proxy_barrier = threading.Barrier(2, timeout=3.0)

    def _fake_proxy(*_a: Any, **_kw: Any) -> EpisodeMediaProxy:
        asr_proxy_barrier.wait()
        return EpisodeMediaProxy(
            source_video=src,
            proxy_video_640p=proxy_mp4,
            episode_wav_48k=proxy_wav,
            source_width=1920,
            source_height=1080,
            proxy_width=640,
            proxy_height=360,
            fps=25.0,
            duration_ms=10_000,
            hwaccel_used="cuda",
        )

    def _fake_asr(_src: Path, work_dir: Path) -> tuple[tuple[Word, ...], Path]:
        asr_proxy_barrier.wait()
        tx_p = work_dir / "tx.json"
        tx_p.parent.mkdir(parents=True, exist_ok=True)
        tx_p.write_text("{}", encoding="utf-8")
        return (
            Word(w="Hello", start_ms=0, end_ms=500, conf=0.98),
            Word(w="world", start_ms=500, end_ms=1_000, conf=0.98),
        ), tx_p

    monkeypatch.setattr(episode_mod, "build_or_load_episode_proxy", _fake_proxy)
    monkeypatch.setattr(episode_mod, "extract_audio", lambda *_a, **_kw: proxy_wav)
    # Fail right after proxy join (in story discovery) so test stays fast while proving join!
    monkeypatch.setattr(
        episode_mod,
        "discover_viral_arcs_offline",
        lambda *_a, **_kw: (_ for _ in ()).throw(V8EpisodeError("stop-after-proxy-join")),
    )
    with pytest.raises(V8EpisodeError, match="stop-after-proxy-join"):
        compile_v8_episode(
            source=src,
            out_dir=tmp_path / "out_ov",
            asr_runner=_fake_asr,
            config=V8EpisodeConfig(
                director="offline",
                ffmpeg=fake_ffmpeg,
                enable_asd=False,
                enable_local_vlm=False,
                language="en",
            ),
        )

    # Strict fail-stop: EpisodeProxyError during background proxy build raises V8EpisodeError!
    monkeypatch.setattr(
        episode_mod,
        "build_or_load_episode_proxy",
        lambda *_a, **_kw: (_ for _ in ()).throw(EpisodeProxyError("corrupt source stream")),
    )
    monkeypatch.setattr(
        episode_mod,
        "discover_viral_arcs_offline",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must fail before discovery")),
    )
    with pytest.raises(V8EpisodeError, match="Episode media proxy failed.*corrupt source stream"):
        compile_v8_episode(
            source=src,
            out_dir=tmp_path / "out_ov_fail",
            asr_runner=lambda _s, wd: (
                (Word(w="Hi", start_ms=0, end_ms=500, conf=0.98),),
                wd / "tx.json",
            ),
            config=V8EpisodeConfig(
                director="offline",
                ffmpeg=fake_ffmpeg,
                enable_asd=False,
                enable_local_vlm=False,
                language="en",
            ),
        )


# ---------------------------------------------------------------------------
# Item 13: CLI --asr-backend / --asr-model, FastWhisper wiring, HTTP ASR model override
# ---------------------------------------------------------------------------


def test_item13_cli_asr_flags_fastwhisper_and_http_asr_model_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. CLI parser supports --asr-backend, --asr-model, and defaults --pipeline-workers to 3.
    parser = v8_main.build_episode_parser()
    parsed_def = parser.parse_args(["ep.mp4", "--out-dir", str(tmp_path / "o")])
    assert parsed_def.asr_backend == "auto"
    assert parsed_def.asr_model is None
    assert parsed_def.pipeline_workers == 3

    parsed_fw = parser.parse_args(
        [
            "ep.mp4",
            "--out-dir",
            str(tmp_path / "o"),
            "--lang",
            "en",
            "--asr-backend",
            "faster-whisper",
            "--asr-model",
            "distil-large-v3",
        ]
    )
    assert parsed_fw.asr_backend == "faster-whisper"
    assert parsed_fw.asr_model == "distil-large-v3"

    # 2. Config validation: faster-whisper refused for ckb; serialized in to_dict().
    with pytest.raises(V8EpisodeError, match="only supported for non-Kurdish"):
        V8EpisodeConfig(language="ckb", asr_backend="faster-whisper")
    cfg_en = V8EpisodeConfig(
        language="en", asr_backend="faster-whisper", asr_model="large-v3-turbo"
    )
    assert cfg_en.to_dict()["asr_backend"] == "faster-whisper"
    assert cfg_en.to_dict()["asr_model"] == "large-v3-turbo"

    # 3. Strict fail-stop when --asr-backend faster-whisper requested without faster-whisper!
    src = tmp_path / "en_ep.mp4"
    src.write_bytes(b"mp4")
    wav = _make_wav(tmp_path / "en_ep.wav")
    fake_ff = tmp_path / "ffmpeg.exe"
    fake_ff.write_bytes(b"ff")
    monkeypatch.setattr(episode_mod, "extract_audio", lambda *_a, **_kw: wav)
    monkeypatch.setattr(episode_mod, "build_or_load_episode_proxy", lambda *_a, **_kw: None)
    monkeypatch.setattr(episode_mod, "detect_cuda_gpu_indices", lambda: ())

    import hawedit.asr as asr_mod

    monkeypatch.setattr(
        "hawedit.asr.importlib.import_module",
        lambda name: (_ for _ in ()).throw(ImportError(f"No module named {name!r}")),
    )
    with pytest.raises(V8EpisodeError, match="Faster-Whisper ASR failed.*en_asr"):
        compile_v8_episode(
            source=src,
            out_dir=tmp_path / "out_fw_missing",
            config=V8EpisodeConfig(
                language="en",
                asr_backend="faster-whisper",
                ffmpeg=fake_ff,
                enable_asd=False,
                enable_local_vlm=False,
            ),
        )

    # 4. auto + --lang en + faster_whisper installed invokes FastWhisperEnglishAsrBackend!
    seen_fw_calls: list[tuple[str, str]] = []

    class _FakeFastWhisperBackend:
        def __init__(self, *, model_size: str, language: str, **_kw: Any) -> None:
            seen_fw_calls.append((model_size, language))

        def transcribe_file(self, _audio: Path, **_kw: Any) -> tuple[Word, ...]:
            return (
                Word(w="Hello", start_ms=0, end_ms=500, conf=0.98),
                Word(w="world", start_ms=500, end_ms=1_000, conf=0.98),
            )

    monkeypatch.setattr(episode_mod, "_is_faster_whisper_installed", lambda: True)
    monkeypatch.setattr(asr_mod, "FastWhisperEnglishAsrBackend", _FakeFastWhisperBackend)
    monkeypatch.setattr(
        episode_mod,
        "discover_viral_arcs_offline",
        lambda *_a, **_kw: (_ for _ in ()).throw(V8EpisodeError("stop-after-fw")),
    )
    with pytest.raises(V8EpisodeError, match="stop-after-fw"):
        compile_v8_episode(
            source=src,
            out_dir=tmp_path / "out_fw_auto",
            config=V8EpisodeConfig(
                language="en",
                asr_backend="auto",
                asr_model="small.en",
                ffmpeg=fake_ff,
                enable_asd=False,
                enable_local_vlm=False,
            ),
        )
    assert seen_fw_calls == [("small.en", "en")]
    assert (
        tmp_path / "out_fw_auto" / ".work" / "transcripts" / "en_ep.faster_whisper.transcript.json"
    ).is_file()

    # 5. HTTP ASR model override propagates from V8EpisodeConfig -> omni_http_asr multipart body!
    seen_http_models: list[str | None] = []

    def _spy_http_asr(_s: Path, _wd: Path, **kw: Any) -> tuple[tuple[Word, ...], Path, Path]:
        seen_http_models.append(kw.get("model"))
        raise omni_http_asr.OmniHttpAsrError("stop-http")

    monkeypatch.setattr(episode_mod, "transcribe_episode_via_omni_http", _spy_http_asr)
    with pytest.raises(V8EpisodeError, match="stop-http"):
        compile_v8_episode(
            source=src,
            out_dir=tmp_path / "out_http_model",
            config=V8EpisodeConfig(
                asr_urls=("http://127.0.0.1:8000",),
                asr_model="whisper-large-v3-turbo",
                enable_asd=False,
                enable_local_vlm=False,
            ),
        )
    assert seen_http_models == ["whisper-large-v3-turbo"]

    # Also verify omni_http_asr defaults model=None -> DEFAULT_OMNI_ASR_MODEL in multipart body.
    seen_multipart_bodies: list[bytes] = []
    monkeypatch.setattr(omni_http_asr, "extract_audio", lambda *_a, **_kw: wav)
    monkeypatch.setattr(
        omni_http_asr,
        "detect_speech",
        lambda *_a, **_kw: (types.SimpleNamespace(start_ms=0, end_ms=1_000),),
    )
    monkeypatch.setattr(omni_http_asr, "_cut_wav_slice", lambda *_a, **_kw: b"RIFF0000")

    def _fake_tx(_url: str, body: bytes, _headers: Any) -> tuple[int, bytes]:
        seen_multipart_bodies.append(body)
        return (
            200,
            json.dumps({"words": [{"word": "hello", "start": 0.0, "end": 0.5}]}).encode("utf-8"),
        )

    omni_http_asr.transcribe_episode_via_omni_http(
        src,
        tmp_path / "http_default_work",
        endpoints=("http://127.0.0.1:8000",),
        model=None,
        ffmpeg=fake_ff,
        transport=_fake_tx,
    )
    omni_http_asr.transcribe_episode_via_omni_http(
        src,
        tmp_path / "http_custom_work",
        endpoints=("http://127.0.0.1:8000",),
        model="custom-asr-v2",
        ffmpeg=fake_ff,
        transport=_fake_tx,
    )
    assert b"kurdish-omniasr-7b" in seen_multipart_bodies[0]
    assert b"custom-asr-v2" in seen_multipart_bodies[1]


def test_r8_offline_remap_splits_overlong_3word_beat_and_reuses_proxy_wav(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Exact R8-Offline bug: 2-word beat expands via split repair into 3-word 17-char chunk
    #    'ئەوە ژیری دەستکرد' (> 14 char D-383 limit). Must split cleanly into (0, 1) + (2,)
    #    preserving power_word_index and passing validate_director_script!
    raw_words = (
        Word(w="ئەوە", start_ms=0, end_ms=300, conf=0.95),
        Word(w="ژیریدەستکرد", start_ms=300, end_ms=1_100, conf=0.95),
        Word(w="ئەم", start_ms=1_100, end_ms=1_300, conf=0.95),
        Word(w="کەس", start_ms=1_300, end_ms=1_500, conf=0.95),
        Word(w="لێرە", start_ms=1_500, end_ms=1_800, conf=0.95),
    )
    split_repair = WordRepair(
        word_index=1,
        original="ژیریدەستکرد",
        repaired="ژیری دەستکرد",
        op="split",
        reason="split glued Sorani compound",
    )
    repaired_words, idx_map = apply_word_repairs_with_index_map(raw_words, (split_repair,))
    assert [w.w for w in repaired_words[:3]] == ["ئەوە", "ژیری", "دەستکرد"]
    assert len(" ".join(w.w for w in repaired_words[:3])) == 17

    orig_beats = (
        CaptionBeat(word_indices=(0, 1), power_word_index=1, accent_color="#B8FF2E"),
        CaptionBeat(word_indices=(2, 3, 4), power_word_index=3, accent_color="#B8FF2E"),
    )
    remapped = remap_caption_beats_after_repairs(
        orig_beats, idx_map, len(repaired_words), repaired_words=repaired_words
    )
    # Overlong 3-word chunk (17 chars) splits into (0, 1) + (2,); short 3-word chunk (<=14) stays!
    assert [b.word_indices for b in remapped] == [(0, 1), (2,), (3, 4, 5)]
    assert remapped[0].power_word_index == 1
    assert remapped[1].power_word_index is None
    assert remapped[2].power_word_index == 4
    validate_director_script(
        DirectorScript(
            clip_id="r8-d383",
            hook_title_ckb="ئەمە ژیری دەستکردە",
            caption_beats=remapped,
        ),
        duration_ms=2_000,
        words=repaired_words,
    )

    # Verify power_word_index on the 3rd word moves to the second sub-chunk (chunk[2:]).
    pw_on_third = (CaptionBeat(word_indices=(0, 1, 2), power_word_index=2, accent_color="#FFD43B"),)
    ident_map = {i: (i,) for i in range(len(repaired_words))}
    split_pw = remap_caption_beats_after_repairs(
        pw_on_third, ident_map, len(repaired_words), repaired_words=repaired_words
    )
    assert [b.word_indices for b in split_pw] == [(0, 1), (2,)]
    assert split_pw[0].power_word_index is None
    assert split_pw[1].power_word_index == 2

    # Backwards compatibility: repaired_words=None preserves original chunking.
    legacy = remap_caption_beats_after_repairs(orig_beats, idx_map, len(repaired_words))
    assert [b.word_indices for b in legacy] == [(0, 1, 2), (3, 4, 5)]

    # 2. Offline WAV extraction reuses episode_proxy.episode_wav_48k instead of re-reading source!
    src_mp4 = tmp_path / "big_4k_source.mp4"
    src_mp4.write_bytes(b"fake-4k-mp4")
    proxy_mp4 = tmp_path / "proxy_640p.mp4"
    proxy_mp4.write_bytes(b"proxy")
    proxy_wav = _make_wav(tmp_path / "episode_48k.wav")
    fake_ff = tmp_path / "ffmpeg.exe"
    fake_ff.write_bytes(b"ff")
    tx_json = tmp_path / "tx.json"
    tx_json.write_text(
        json.dumps(
            {
                "words": [
                    {"w": "سڵاو", "start_ms": 0, "end_ms": 400, "conf": 0.95},
                    {"w": "جیهان.", "start_ms": 400, "end_ms": 900, "conf": 0.95},
                ]
            }
        ),
        encoding="utf-8",
    )
    seen_extract_sources: list[Path] = []
    monkeypatch.setattr(
        episode_mod,
        "build_or_load_episode_proxy",
        lambda *_a, **_kw: EpisodeMediaProxy(
            source_video=src_mp4,
            proxy_video_640p=proxy_mp4,
            episode_wav_48k=proxy_wav,
            source_width=3840,
            source_height=2160,
            proxy_width=640,
            proxy_height=360,
            fps=25.0,
            duration_ms=10_000,
            hwaccel_used="cuda",
        ),
    )

    def _spy_extract(media_in: Path, *_a: Any, **_kw: Any) -> Path:
        seen_extract_sources.append(media_in)
        return proxy_wav

    monkeypatch.setattr(episode_mod, "extract_audio", _spy_extract)
    monkeypatch.setattr(
        episode_mod,
        "discover_viral_arcs_offline",
        lambda *_a, **_kw: (_ for _ in ()).throw(V8EpisodeError("stop-after-offline-wav")),
    )
    with pytest.raises(V8EpisodeError, match="stop-after-offline-wav"):
        compile_v8_episode(
            source=src_mp4,
            out_dir=tmp_path / "out_offline_wav",
            transcript_path=tx_json,
            config=V8EpisodeConfig(
                director="offline",
                ffmpeg=fake_ff,
                enable_asd=False,
                enable_local_vlm=False,
            ),
        )
    assert seen_extract_sources == [proxy_wav]


def test_p10_local_omni_director_drops_ungrounded_word_repairs_and_keeps_grounded(
    tmp_path: Path,
) -> None:
    """LocalOmniDirector drops OOB/ungrounded/malformed WordRepairs while keeping grounded ones."""
    from collections.abc import Mapping

    from hawedit.v8.director import LocalOmniDirector
    from hawedit.v8.schema import DirectorScriptError

    words = (
        Word("Flood", 0, 400, 0.96),
        Word("risks", 450, 900, 0.97),
        Word("threaten", 950, 1_450, 0.95),
        Word("your", 1_500, 1_800, 0.98),
        Word("belongings.", 1_850, 2_450, 0.96),
    )
    payload = {
        "hook_title_ckb": "Flood Risks: Your Belongings vs Nature",
        "word_repairs": [
            # Hallucinated off-by-N original mismatch (local 7B failure mode) -> dropped.
            {
                "word_index": 1,
                "original": "belongings",
                "repaired": "property",
                "reason": "off-by-n hallucination",
            },
            # Out-of-bounds index -> dropped.
            {
                "word_index": 99,
                "original": "ghost",
                "repaired": "real",
                "reason": "oob",
            },
            # Malformed merge missing end_word_index -> dropped.
            {
                "word_index": 2,
                "op": "merge",
                "original": "threaten",
                "repaired": "threatens",
                "reason": "missing end_word_index",
            },
            # Empty repaired string on replace -> dropped.
            {
                "word_index": 3,
                "op": "replace",
                "original": "your",
                "repaired": "",
                "reason": "empty replacement",
            },
            # Grounded valid repair -> kept!
            {
                "word_index": 0,
                "original": "Flood",
                "repaired": "Flooding",
                "reason": "asr cleanup",
            },
            # Overlapping duplicate on index 0 -> dropped.
            {
                "word_index": 0,
                "original": "Flood",
                "repaired": "Floods",
                "reason": "duplicate",
            },
        ],
        "cuts": [],
        "camera_moves": [],
        "caption_beats": [],
        "visual_interrupts": [],
    }

    def _fake_transport(
        _url: str, _body: bytes | None, _headers: Mapping[str, str]
    ) -> tuple[int, str]:
        return (
            200,
            json.dumps(
                {"choices": [{"message": {"content": json.dumps(payload)}}]},
                ensure_ascii=False,
            ),
        )

    src = tmp_path / "en_clip.mp4"
    src.write_bytes(b"mp4")
    director = LocalOmniDirector(
        model_id="qwen2.5:7b",
        modality="text",
        include_audio=False,
        transport=_fake_transport,
    )
    script = director.direct_clip(
        source_mp4=src,
        clip_in_ms=0,
        clip_out_ms=3_000,
        clip_id="r02-mc",
        words=words,
        language="en",
    )
    assert len(script.word_repairs) == 1
    assert script.word_repairs[0] == WordRepair(
        word_index=0,
        original="Flood",
        repaired="Flooding",
        reason="asr cleanup",
    )

    # validate_director_script itself stays 100% strict against ungrounded WordRepairs.
    bad_script = DirectorScript(
        clip_id="strict-check",
        hook_title_ckb="Flood Risks",
        word_repairs=(
            WordRepair(word_index=1, original="belongings", repaired="property", reason="bad"),
        ),
    )
    with pytest.raises(DirectorScriptError, match="does not match transcript"):
        validate_director_script(bad_script, duration_ms=3_000, words=words)


def test_p10_pace_viral_captions_smooths_rapid_cue_into_open_silence_without_crossing_breaks() -> (
    None
):
    """pace_viral_captions relieves >42 CPS bursts using open silence & bounded borrow safely."""
    from hawedit.v8.tiktok_subs import ViralCaptionChunk, pace_viral_captions

    def _cps(ch: ViralCaptionChunk) -> float:
        vis = len(" ".join(ch.text.replace("\u200e", "").replace("\u200f", "").split()))
        return vis * 1000.0 / (ch.end_ms - ch.start_ms)

    # 1. Exact r02-mc failure: "You know, what" (14 chars) in 220 ms after 620 ms open silence.
    #    80 ms initial lead-in leaves 300 ms (46.67 CPS > Grill 45); relief absorbs open silence.
    words_open = (
        Word("Wait.", 0, 380, 0.99),
        Word("You", 1_000, 1_070, 0.99),
        Word("know,", 1_070, 1_140, 0.99),
        Word("what", 1_140, 1_220, 0.99),
        Word("rapid", 1_220, 1_360, 0.99),
        Word("burst.", 1_360, 1_500, 0.99),
    )
    paced = pace_viral_captions(words_open, duration_ms=1_600)
    mid = next(ch for ch in paced if ch.text == "You know, what")
    mid_i = paced.index(mid)
    assert mid_i > 0 and mid_i + 1 < len(paced)
    assert mid.start_ms >= paced[mid_i - 1].end_ms
    assert mid.end_ms <= paced[mid_i + 1].start_ms
    assert _cps(mid) <= 42.0

    # 2. Hard breaks strictly bound backward & forward open-silence extension (never crossed).
    words_br = (
        Word("Wait.", 0, 380, 0.99),
        Word("You", 1_000, 1_070, 0.99),
        Word("know,", 1_070, 1_140, 0.99),
        Word("what", 1_140, 1_220, 0.99),
        Word("later.", 1_550, 1_850, 0.99),
    )
    paced_br = pace_viral_captions(words_br, duration_ms=1_900, hard_breaks_ms=(910,))
    mid_br = next(ch for ch in paced_br if ch.text == "You know, what")
    assert mid_br.start_ms >= 910
    assert _cps(mid_br) <= 42.0

    # Double-sided hard breaks trap extension strictly within [930, 1250] without crossing either.
    paced_boxed = pace_viral_captions(words_br, duration_ms=1_900, hard_breaks_ms=(930, 1_250))
    mid_boxed = next(ch for ch in paced_boxed if ch.text == "You know, what")
    assert mid_boxed.start_ms >= 930
    assert mid_boxed.end_ms <= 1_250

    # 3. Boxed-in >42 CPS cue (break at 1000 ms, no open silence) borrows bounded <=100 ms from
    #    adjacent cue with slack above 36 CPS / 260 ms without crossing breaks.
    words_borrow = (
        Word("Wait.", 0, 380, 0.99),
        Word("You", 1_000, 1_080, 0.99),
        Word("know,", 1_080, 1_160, 0.99),
        Word("what", 1_160, 1_240, 0.99),
        Word("flooding.", 1_240, 1_640, 0.99),
    )
    paced_borrow = pace_viral_captions(words_borrow, duration_ms=1_640, hard_breaks_ms=(1_000,))
    mid_b = next(ch for ch in paced_borrow if ch.text == "You know, what")
    nxt_b = paced_borrow[paced_borrow.index(mid_b) + 1]
    assert mid_b.start_ms == 1_000
    assert mid_b.end_ms == nxt_b.start_ms
    assert _cps(mid_b) <= 42.0
    assert (nxt_b.end_ms - nxt_b.start_ms) >= 260
    assert all(nxt_b.start_ms <= w.start_ms < w.end_ms <= nxt_b.end_ms for w in nxt_b.words)


def test_p10_local_omni_sanitizes_midword_cuts_in_director_and_critique_without_crashing(
    tmp_path: Path,
) -> None:
    """Local-omni drops mid-word CutRegions in Director & Critique and quarantines bad patches."""
    from collections.abc import Mapping

    from hawedit.v8.compiler import ReelQualityError
    from hawedit.v8.director import LocalOmniDirector
    from hawedit.v8.schema import CutRegion, DirectorScriptError

    words = (
        Word("Flood", 0, 400, 0.96),
        Word("risks", 450, 900, 0.97),
        Word("threaten", 950, 1_450, 0.95),
        Word("your", 1_500, 1_800, 0.98),
        Word("belongings.", 1_850, 2_450, 0.96),
    )

    # 1. LocalOmniDirector drops mid-word & OOB CutRegions while keeping valid boundary cuts.
    payload = {
        "hook_title_ckb": "Flood Risks vs Nature",
        "word_repairs": [],
        "cuts": [
            # Slices both Word("Flood", 0..400) and Word("risks", 450..900) -> dropped.
            {"start_ms": 200, "end_ms": 600, "kind": "silence", "reason": "mid-word cut"},
            # Exceeds duration_ms -> dropped.
            {"start_ms": 2_500, "end_ms": 4_500, "kind": "silence", "reason": "oob cut"},
            # Unknown cut kind -> dropped.
            {"start_ms": 900, "end_ms": 950, "kind": "dead_air", "reason": "bad kind"},
            # Clean word-boundary gap [400, 450] -> kept.
            {"start_ms": 400, "end_ms": 450, "kind": "silence", "reason": "clean gap"},
        ],
        "camera_moves": [],
        "caption_beats": [],
        "visual_interrupts": [],
    }

    def _transport(_url: str, _body: bytes | None, _headers: Mapping[str, str]) -> tuple[int, str]:
        return (
            200,
            json.dumps(
                {"choices": [{"message": {"content": json.dumps(payload)}}]},
                ensure_ascii=False,
            ),
        )

    src = tmp_path / "en_midword.mp4"
    src.write_bytes(b"mp4")
    local_dir = LocalOmniDirector(
        model_id="qwen2.5:7b", modality="text", include_audio=False, transport=_transport
    )
    script = local_dir.direct_clip(
        source_mp4=src,
        clip_in_ms=0,
        clip_out_ms=3_000,
        clip_id="r01-mc",
        words=words,
        language="en",
    )
    assert len(script.cuts) == 1
    assert script.cuts[0] == CutRegion(start_ms=400, end_ms=450, kind="silence", reason="clean gap")

    # validate_director_script itself remains 100% strict against mid-word CutRegions.
    with pytest.raises(DirectorScriptError, match="slices word"):
        validate_director_script(
            DirectorScript(
                clip_id="strict-cut",
                hook_title_ckb="Flood Risks",
                cuts=(CutRegion(start_ms=200, end_ms=600, kind="silence", reason="mid-word"),),
            ),
            duration_ms=3_000,
            words=words,
        )

    # 2. Local-omni Critique patch with mid-word cut + ungrounded repair + valid hook sanitizes
    #    cleanly and ships the revised clip without raising DirectorScriptError.
    class _SubStub:
        def render_subtitles(self, **kw: Any) -> SubtitleArtifact:
            ass_p = kw["out_dir"] / f"{kw['script'].clip_id}.v8.ass"
            ass_p.write_text("[Script Info]\n", encoding="utf-8")
            return SubtitleArtifact(engine="libass", ass_path=ass_p, chunk_count=1)

    class _RndStub:
        def render_clip_media(self, **kw: Any) -> Path:
            out_p: Path = kw["output_mp4"]
            out_p.write_bytes(b"mp4")
            return out_p

    class _CritiqueSanitizeDir:
        def __init__(self, verdicts: list[CritiqueVerdict]) -> None:
            self._verdicts = list(verdicts)

        def direct_clip(self, **kw: Any) -> DirectorScript:
            return DirectorScript(clip_id=kw["clip_id"], hook_title_ckb="Initial Flood Headline")

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            return self._verdicts.pop(0)

    good_crit = _CritiqueSanitizeDir(
        [
            CritiqueVerdict(
                approved=False,
                score=72.0,
                issues=("tighten headline",),
                patch={
                    "cuts": [
                        {"start_ms": 200, "end_ms": 600, "kind": "silence", "reason": "mid-word"}
                    ],
                    "word_repairs": [
                        {
                            "word_index": 1,
                            "original": "wrong_word",
                            "repaired": "fixed",
                            "reason": "hallucinated",
                        }
                    ],
                    "hook_title_ckb": "Climate Risks Explained",
                },
            ),
            CritiqueVerdict(approved=True, score=94.0),
        ]
    )
    res_ok = compile_v8_clip(
        source_mp4=src,
        clip_id="r01-crit-ok",
        clip_in_ms=0,
        clip_out_ms=3_000,
        words=words,
        out_dir=tmp_path / "out_crit_ok",
        config=V8CompileConfig(
            language="en",
            director_backend="local-omni",
            sub_engine="libass",
            enable_asd=False,
            enable_grill=False,
            enable_critique=True,
        ),
        director=good_crit,
        subtitle_renderer=_SubStub(),
        clip_renderer=_RndStub(),
    )
    assert res_ok.script.cuts == ()
    assert res_ok.script.word_repairs == ()
    assert res_ok.script.hook_title_ckb == "Climate Risks Explained"

    # 3. Malformed local-omni Critique patch (illegal zoom) raises ReelQualityError (a
    #    V8CompileError) instead of uncaught DirectorScriptError so sibling reels stay safe.
    bad_crit = _CritiqueSanitizeDir(
        [
            CritiqueVerdict(
                approved=False,
                score=60.0,
                issues=("bad zoom",),
                patch={
                    "camera_moves": [
                        {
                            "start_ms": 0,
                            "end_ms": 1_000,
                            "kind": "slow_push",
                            "scale_start": 1.0,
                            "scale_end": 1.45,
                            "reason": "illegal zoom",
                        }
                    ]
                },
            )
        ]
    )
    with pytest.raises(ReelQualityError, match="local-omni critique patch invalid"):
        compile_v8_clip(
            source_mp4=src,
            clip_id="r01-crit-quarantine",
            clip_in_ms=0,
            clip_out_ms=3_000,
            words=words,
            out_dir=tmp_path / "out_crit_q",
            config=V8CompileConfig(
                language="en",
                director_backend="local-omni",
                sub_engine="libass",
                enable_asd=False,
                enable_grill=False,
                enable_critique=True,
            ),
            director=bad_crit,
            subtitle_renderer=_SubStub(),
            clip_renderer=_RndStub(),
        )


def test_p10_concise_hook_headline_flags_too_long_and_condenses_english_paragraphs(
    tmp_path: Path,
) -> None:
    """Hooks >9 words flag too_long_hook and English paragraph hooks condense cleanly to <=8."""
    from hawedit.v8.compiler import _condense_long_hook_headline
    from hawedit.v8.editorial_polish import is_echo_or_weak_hook

    long_paragraph = (
        "When scientists collaborate with artists and musicians, it can lead to innovative "
        "thinking and surprising breakthroughs across climate science and art."
    )
    assert is_echo_or_weak_hook(long_paragraph, (), language="en") == (True, "too_long_hook")
    assert is_echo_or_weak_hook("Flood Risks: Your Belongings vs Nature", (), language="en") == (
        False,
        "",
    )
    assert is_echo_or_weak_hook("چۆن بە کۆدی یاری و سیدی پارەم پەیداکرد!", (), language="ckb") == (
        False,
        "",
    )

    # Direct condensation strips dangling English endings when no early clause delimiter exists.
    assert (
        _condense_long_hook_headline(
            "Flood risks threaten your home and the entire neighborhood when extreme rainfall hits"
        )
        == "Flood risks threaten your home"
    )

    words = (
        Word("Today", 0, 400, 0.96),
        Word("we", 450, 700, 0.97),
        Word("explore", 750, 1_200, 0.96),
        Word("art", 1_250, 1_600, 0.98),
        Word("and", 1_650, 1_900, 0.97),
        Word("science.", 1_950, 2_500, 0.96),
    )
    src = tmp_path / "en_hook.mp4"
    src.write_bytes(b"mp4")

    class _LongHookDir:
        def direct_clip(self, **kw: Any) -> DirectorScript:
            return DirectorScript(clip_id=kw["clip_id"], hook_title_ckb=long_paragraph)

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            return CritiqueVerdict(approved=True, score=95.0)

    class _SubHook:
        def render_subtitles(self, **kw: Any) -> SubtitleArtifact:
            ass_p = kw["out_dir"] / f"{kw['script'].clip_id}.v8.ass"
            ass_p.write_text("[Script Info]\n", encoding="utf-8")
            return SubtitleArtifact(engine="libass", ass_path=ass_p, chunk_count=1)

    class _RndHook:
        def render_clip_media(self, **kw: Any) -> Path:
            out_p: Path = kw["output_mp4"]
            out_p.write_bytes(b"mp4")
            return out_p

    # 1. Without a short semantic hook, compiler condenses the 22-word paragraph to <=8 words.
    res_condensed = compile_v8_clip(
        source_mp4=src,
        clip_id="r03-condense",
        clip_in_ms=0,
        clip_out_ms=3_000,
        words=words,
        out_dir=tmp_path / "out_condense",
        config=V8CompileConfig(
            language="en",
            sub_engine="libass",
            enable_asd=False,
            enable_grill=False,
            enable_critique=False,
        ),
        director=_LongHookDir(),
        subtitle_renderer=_SubHook(),
        clip_renderer=_RndHook(),
    )
    assert res_condensed.script.hook_title_ckb == (
        "When scientists collaborate with artists and musicians"
    )
    assert len(res_condensed.script.hook_title_ckb.split()) <= 8

    # 2. When a valid <=9-word semantic hook exists, prefer it over the 22-word paragraph.
    res_sem = compile_v8_clip(
        source_mp4=src,
        clip_id="r03-sem-hook",
        clip_in_ms=0,
        clip_out_ms=3_000,
        words=words,
        out_dir=tmp_path / "out_sem_hook",
        config=V8CompileConfig(
            language="en",
            sub_engine="libass",
            enable_asd=False,
            enable_grill=False,
            enable_critique=False,
        ),
        director=_LongHookDir(),
        subtitle_renderer=_SubHook(),
        clip_renderer=_RndHook(),
        semantic_hook_title_ckb="Why Art Fuels Scientific Breakthroughs",
    )
    assert res_sem.script.hook_title_ckb == "Why Art Fuels Scientific Breakthroughs"


def test_p10_local_omni_d383_caption_beats_hook_dash_strip_and_real_media_critique_cuts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sanitize >14-char 3-word beats, strip trailing dashes, drop cuts in real-media Critique."""
    from collections.abc import Mapping

    from hawedit.v8.compiler import V8CompileError, _condense_long_hook_headline
    from hawedit.v8.director import LocalOmniDirector
    from hawedit.v8.schema import DirectorScriptError

    # 1. LocalOmniDirector splits >14-char 3-word beat ('holidays to Devon' = 17 chars) per D-383,
    #    keeps short 3-word beat ('we can win' = 10 chars), and slices 4-word beats to <=3.
    words = (
        Word("holidays", 0, 300, 0.96),
        Word("to", 350, 500, 0.98),
        Word("Devon", 550, 900, 0.97),
        Word("we", 950, 1_100, 0.99),
        Word("can", 1_150, 1_300, 0.99),
        Word("win", 1_350, 1_550, 0.99),
        Word("a", 1_600, 1_700, 0.99),
        Word("very", 1_750, 1_950, 0.99),
        Word("big", 2_000, 2_200, 0.99),
        Word("race.", 2_250, 2_550, 0.99),
    )
    payload = {
        "hook_title_ckb": "Holidays in Devon Explained",
        "word_repairs": [],
        "cuts": [],
        "camera_moves": [],
        "caption_beats": [
            {"word_indices": [0, 1, 2], "power_word_index": 2, "accent_color": "#00F0FF"},
            {"word_indices": [3, 4, 5], "power_word_index": 5, "accent_color": "#FFE500"},
            {"word_indices": [6, 7, 8, 9], "power_word_index": 9, "accent_color": "#B8FF2E"},
        ],
        "visual_interrupts": [],
    }

    def _transport(_url: str, _body: bytes | None, _headers: Mapping[str, str]) -> tuple[int, str]:
        return (
            200,
            json.dumps(
                {"choices": [{"message": {"content": json.dumps(payload)}}]},
                ensure_ascii=False,
            ),
        )

    src = tmp_path / "en_d383.mp4"
    src.write_bytes(b"mp4")
    local_dir = LocalOmniDirector(
        model_id="qwen2.5:7b", modality="text", include_audio=False, transport=_transport
    )
    script = local_dir.direct_clip(
        source_mp4=src,
        clip_in_ms=0,
        clip_out_ms=3_000,
        clip_id="r05-d383",
        words=words,
        language="en",
    )
    assert [b.word_indices for b in script.caption_beats] == [
        (0, 1),
        (2,),
        (3, 4, 5),
        (6, 7, 8),
        (9,),
    ]
    assert script.caption_beats[0].power_word_index is None
    assert script.caption_beats[0].accent_color == "#00F0FF"
    assert script.caption_beats[1].power_word_index == 2
    assert script.caption_beats[1].accent_color == "#00F0FF"
    assert script.caption_beats[2].power_word_index == 5
    assert script.caption_beats[4].power_word_index == 9

    # validate_director_script itself stays 100% strict against 17-char 3-word beats!
    with pytest.raises(DirectorScriptError, match="exceeds <= 14 char limit"):
        validate_director_script(
            DirectorScript(
                clip_id="strict-d383",
                hook_title_ckb="Holidays in Devon",
                caption_beats=(
                    CaptionBeat(word_indices=(0, 1, 2), power_word_index=2, accent_color="#00F0FF"),
                ),
            ),
            duration_ms=3_000,
            words=words,
        )

    # 2. _condense_long_hook_headline strips trailing '-', '–', '—', ':', ';', ','.
    assert (
        _condense_long_hook_headline(
            "Flood Risks: Why Personal Belongings Matter - When storms strike coastal towns hard"
        )
        == "Flood Risks: Why Personal Belongings Matter"
    )
    assert (
        _condense_long_hook_headline(
            "Flood Risks: Why Personal Belongings Matter — and what communities can prepare next"
        )
        == "Flood Risks: Why Personal Belongings Matter"
    )
    assert (
        _condense_long_hook_headline(
            "Flood Risks: Why Personal Belongings Matter: a long explanation of storm defenses"
        )
        == "Flood Risks: Why Personal Belongings Matter"
    )

    # 3. Local-omni real-media Critique patch drops "cuts" (even valid boundary cuts!) so
    #    real-media assembly never fails, while direct cur.cuts still fail-stops strictly.
    wav = _make_wav(tmp_path / "en_crit_real.wav")
    real_words = words[:4]
    monkeypatch.setattr(
        compiler_mod,
        "_prepare_real_timeline",
        lambda **_kw: compiler_mod._PreparedTimeline(
            source_width=1920,
            source_height=1080,
            source_fps=25.0,
            effective_duration_ms=2_000,
            effective_words=real_words,
            raw_shot_cuts_ms=(),
            effective_shot_cuts_ms=(),
            effective_jump_cuts_ms=(),
            silence_plan=None,
            assembly_spans=None,
            clip_wav_path=wav,
            proxy_mp4_path=src,
            director_proxy_mp4=None,
        ),
    )

    def _fake_render_subs(_self: Any, **kw: Any) -> SubtitleArtifact:
        out_p: Path = kw["out_dir"]
        out_p.mkdir(parents=True, exist_ok=True)
        ass_p = out_p / f"{kw['script'].clip_id}.v8.ass"
        ass_p.write_text("[Script Info]\n", encoding="utf-8")
        return SubtitleArtifact(engine="libass", ass_path=ass_p, chunk_count=1)

    def _fake_render_media(_self: Any, **kw: Any) -> Path:
        mp4_p: Path = kw["output_mp4"]
        mp4_p.write_bytes(b"mp4")
        return mp4_p

    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_kw: VisualSaliencyTimeline((), (), (), (), ("test",)),
    )
    monkeypatch.setattr(
        compiler_mod.DefaultV8SubtitleRenderer, "render_subtitles", _fake_render_subs
    )
    monkeypatch.setattr(compiler_mod.DefaultV8ClipRenderer, "render_clip_media", _fake_render_media)

    class _RealCritDir:
        def __init__(self, initial_cuts: tuple[Any, ...], verdicts: list[CritiqueVerdict]) -> None:
            self._initial_cuts = initial_cuts
            self._verdicts = list(verdicts)

        def direct_clip(self, **kw: Any) -> DirectorScript:
            return DirectorScript(
                clip_id=kw["clip_id"],
                hook_title_ckb="Holidays in Devon",
                cuts=self._initial_cuts,
            )

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            return self._verdicts.pop(0)

    res_real = compile_v8_clip(
        source_mp4=src,
        clip_id="r05-real-crit",
        clip_in_ms=0,
        clip_out_ms=2_000,
        words=real_words,
        out_dir=tmp_path / "out_real_crit",
        config=V8CompileConfig(
            language="en",
            director_backend="local-omni",
            sub_engine="libass",
            enable_asd=False,
            enable_grill=False,
            enable_critique=True,
            enable_local_vlm=False,
        ),
        director=_RealCritDir(
            (),
            [
                CritiqueVerdict(
                    approved=False,
                    score=74.0,
                    issues=("tighten headline",),
                    patch={
                        "cuts": [
                            {
                                "start_ms": 300,
                                "end_ms": 350,
                                "kind": "silence",
                                "reason": "valid boundary cut",
                            }
                        ],
                        "hook_title_ckb": "Devon Holidays Explained",
                    },
                ),
                CritiqueVerdict(approved=True, score=95.0),
            ],
        ),
    )
    assert res_real.script.cuts == ()
    assert res_real.script.hook_title_ckb == "Devon Holidays Explained"

    # Strict fail-stop at compiler.py real-media cur.cuts guard stays 100% intact!
    from hawedit.v8.schema import CutRegion

    with pytest.raises(V8CompileError, match="DirectorScript.cuts .* are not executed"):
        compile_v8_clip(
            source_mp4=src,
            clip_id="r05-real-strict-cuts",
            clip_in_ms=0,
            clip_out_ms=2_000,
            words=real_words,
            out_dir=tmp_path / "out_real_strict",
            config=V8CompileConfig(
                language="en",
                director_backend="local-omni",
                sub_engine="libass",
                enable_asd=False,
                enable_grill=False,
                enable_critique=False,
                enable_local_vlm=False,
            ),
            director=_RealCritDir(
                (CutRegion(start_ms=300, end_ms=350, kind="silence", reason="initial cut"),),
                [],
            ),
        )


def test_p10_detect_cuda_gpu_indices_filters_saturated_vram_with_highest_free_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """detect_cuda_gpu_indices filters GPUs <1536 MiB free VRAM, keeps fallback & 1-col compat."""
    from hawedit.v8.episode_proxy import (
        clear_cuda_hwdecode_probe_cache,
        detect_cuda_gpu_indices,
    )

    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    clear_cuda_hwdecode_probe_cache()

    def _run_out(stdout_text: str) -> Any:
        def _fake(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            assert cmd == [
                "nvidia-smi",
                "--query-gpu=index,memory.free",
                "--format=csv,noheader,nounits",
            ]
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout_text, stderr="")

        return _fake

    # Saturated GPU 1 (322 MiB free) excluded while healthy GPU 0 (14200 MiB) kept.
    monkeypatch.setattr(subprocess, "run", _run_out("0, 14200\n1, 322\n"))
    assert detect_cuda_gpu_indices() == (0,)

    # Both GPUs have >=1536 MiB free -> both kept.
    monkeypatch.setattr(subprocess, "run", _run_out("0, 14200\n1, 10800\n"))
    assert detect_cuda_gpu_indices() == (0, 1)

    # All GPUs below 1536 MiB -> single GPU with highest free VRAM returned (never empty).
    monkeypatch.setattr(subprocess, "run", _run_out("0, 400\n1, 900\n"))
    assert detect_cuda_gpu_indices() == (1,)

    # Backwards-compatible 1-column output ("0\n1\n") still accepted.
    monkeypatch.setattr(subprocess, "run", _run_out("0\n1\n"))
    assert detect_cuda_gpu_indices() == (0, 1)
    clear_cuda_hwdecode_probe_cache()


def test_p10_local_omni_director_and_story_llm_cap_max_tokens_and_set_frequency_penalty(
    tmp_path: Path,
) -> None:
    """LocalOmniDirector sends max_tokens<=2048 + frequency_penalty=0.15; story caps <=1536."""
    from collections.abc import Mapping

    from hawedit.v8._llm_http import MODEL_PARAM_CACHE
    from hawedit.v8.director import LocalOmniDirector
    from hawedit.v8.story_editor import _call_structured_llm

    MODEL_PARAM_CACHE.clear()
    seen_dir_payloads: list[dict[str, Any]] = []
    words = (
        Word("Flood", 0, 400, 0.98),
        Word("risks", 450, 900, 0.98),
    )

    def _dir_transport(
        _url: str, body: bytes | None, _headers: Mapping[str, str]
    ) -> tuple[int, str]:
        assert body is not None
        req = json.loads(body.decode("utf-8"))
        seen_dir_payloads.append(req)
        if req["response_format"]["json_schema"]["name"] == "director_script":
            content = json.dumps(
                {
                    "hook_title_ckb": "Flood Risks Explained",
                    "word_repairs": [],
                    "cuts": [],
                    "camera_moves": [],
                    "caption_beats": [],
                    "visual_interrupts": [],
                }
            )
        else:
            content = json.dumps({"approved": True, "score": 95.0, "issues": [], "patch": None})
        return (200, json.dumps({"choices": [{"message": {"content": content}}]}))

    src = tmp_path / "dir_pen.mp4"
    src.write_bytes(b"mp4")
    local_dir = LocalOmniDirector(
        base_url="http://127.0.0.1:11434/v1",
        model_id="qwen2.5:7b",
        modality="text",
        include_audio=False,
        transport=_dir_transport,
    )
    script = local_dir.direct_clip(
        source_mp4=src,
        clip_in_ms=0,
        clip_out_ms=2_000,
        clip_id="pen-1",
        words=words,
        language="en",
    )
    local_dir.critique_clip(
        rendered_mp4=src,
        script=script,
        words=words,
        duration_ms=2_000,
        language="en",
    )
    assert len(seen_dir_payloads) == 2
    for req in seen_dir_payloads:
        assert req["max_tokens"] == 2048
        assert req["frequency_penalty"] == 0.15

    # Story editor caps non-reasoning local-omni max_tokens to <=1536.
    seen_story_payloads: list[dict[str, Any]] = []

    def _story_transport(
        _url: str, body: bytes | None, _headers: Mapping[str, str]
    ) -> tuple[int, str]:
        assert body is not None
        seen_story_payloads.append(json.loads(body.decode("utf-8")))
        return (
            200,
            json.dumps({"choices": [{"message": {"content": json.dumps({"ok": True})}}]}),
        )

    _call_structured_llm(
        backend="local-omni",
        system_prompt="sys",
        user_prompt="usr",
        schema={"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]},
        schema_name="test_story",
        model_id="qwen2.5:7b",
        default_gemini_model="gemini-2.5-pro",
        api_key=None,
        base_url="http://127.0.0.1:11434/v1",
        transport=_story_transport,
        local_reasoning_effort="none",
        local_max_tokens=4096,
    )
    assert seen_story_payloads[0]["max_tokens"] == 1536


def test_p10_pace_viral_captions_clamps_split_overhang_and_relieves_26_5_cps_open_silence() -> None:
    """pace_viral_captions clamps strict split-screen overhangs & relieves >26.5 CPS in silence."""
    from hawedit.v8.tiktok_subs import ViralCaptionChunk, pace_viral_captions

    def _cps(ch: ViralCaptionChunk) -> float:
        vis = len(" ".join(ch.text.replace("\u200e", "").replace("\u200f", "").split()))
        return vis * 1000.0 / (ch.end_ms - ch.start_ms)

    # 1a. Trailing overhang across split-screen start at 17_000 ms clamps end_ms to 17_000.
    words_tail = (
        Word("flooding", 16_600, 17_240, 0.98),
        Word("begins.", 17_300, 17_900, 0.98),
    )
    paced_tail = pace_viral_captions(words_tail, duration_ms=18_200, hard_breaks_ms=(17_000,))
    assert paced_tail[0].end_ms <= 17_000
    assert all(
        paced_tail[0].start_ms <= w.start_ms < w.end_ms <= paced_tail[0].end_ms
        for w in paced_tail[0].words
    )

    # 1b. Leading overhang across split-screen end at 18_080 ms clamps start_ms to 18_080.
    words_head = (
        Word("warning.", 17_200, 17_700, 0.98),
        Word("recovery", 17_840, 18_480, 0.98),
    )
    paced_head = pace_viral_captions(words_head, duration_ms=18_600, hard_breaks_ms=(18_080,))
    rec_ch = next(ch for ch in paced_head if ch.text == "recovery")
    assert rec_ch.start_ms >= 18_080
    assert all(rec_ch.start_ms <= w.start_ms < w.end_ms <= rec_ch.end_ms for w in rec_ch.words)

    # 2. >26.5 CPS English burst with free open silence relieves smoothly toward <=25.5 CPS.
    words_cps = (
        Word("Stop.", 0, 260, 0.99),
        Word("flooding", 1_000, 1_200, 0.99),
        Word("homes.", 1_200, 1_400, 0.99),
        Word("thunderstorms", 1_400, 1_650, 0.99),
        Word("strike.", 1_650, 1_850, 0.99),
    )
    paced_cps = pace_viral_captions(words_cps, duration_ms=1_900)
    fast_ch = next(ch for ch in paced_cps if ch.text == "flooding homes.")
    assert fast_ch.start_ms >= paced_cps[0].end_ms
    assert fast_ch.end_ms <= paced_cps[paced_cps.index(fast_ch) + 1].start_ms
    assert _cps(fast_ch) <= 25.6


def test_p10_english_synthesize_cold_open_enforces_sentence_start_and_terminal_punct() -> None:
    """English synthesize_cold_open_span rejects mid-sentence fragments and requires . / ! / ?."""
    from hawedit.v8.story_editor import MultiCutStoryRecipe, WordSpan, synthesize_cold_open_span

    def _mk_words(toks: list[str], step_ms: int = 420) -> tuple[Word, ...]:
        out: list[Word] = []
        t = 0
        for tok in toks:
            out.append(Word(tok, t, t + step_ms, 0.97))
            t += step_ms + 40
        return tuple(out)

    # 1. Rejects mid-sentence fragments like "flood risk. Yeah, I mean, it sounds"
    #    and "engineer, I've been involved in, you" (no clean sentence-bounded span!).
    bad_toks = [
        "Communities",
        "face",
        "growing",
        "flood",
        "risk.",
        "Yeah,",
        "I",
        "mean,",
        "it",
        "sounds",
        "as",
        "an",
        "engineer,",
        "I've",
        "been",
        "involved",
        "in,",
        "you",
    ]
    bad_words = _mk_words(bad_toks)
    bad_rec = MultiCutStoryRecipe(
        story_id="en-bad-co",
        hook_title_ckb="Flood Risk Engineering",
        keep_spans=(WordSpan(0, 3, "hook"), WordSpan(4, len(bad_words) - 1, "payoff")),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.9,
    )
    assert synthesize_cold_open_span(bad_words, bad_rec, language="en") is None

    # 2. Accepts a clean sentence-bounded English climax ending in terminal '.'/'!'/'?'.
    good_toks = [
        "Communities",
        "face",
        "growing",
        "flood",
        "risk.",
        "engineer,",
        "I've",
        "seen",
        "damage.",
        "Storms",
        "destroyed",
        "coastal",
        "defenses",
        "across",
        "Devon.",
    ]
    good_words = _mk_words(good_toks)
    good_rec = MultiCutStoryRecipe(
        story_id="en-good-co",
        hook_title_ckb="Coastal Flood Defenses Across Devon",
        keep_spans=(WordSpan(0, 4, "hook"), WordSpan(5, len(good_words) - 1, "payoff")),
        drop_ranges=(),
        visual_cues=(),
        rationale_ckb="test",
        viral_score=0.95,
    )
    co = synthesize_cold_open_span(good_words, good_rec, language="en")
    assert co is not None
    assert good_words[co.start_word_idx].w == "Storms"
    assert good_words[co.end_word_idx].w == "Devon."


def test_p10_parallel_dual_gpu_offline_compilation_pool_and_surplus_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Offline episode branch compiles arcs in parallel across Dual GPUs with surplus cleanup."""
    from collections.abc import Sequence

    src = tmp_path / "offline_dual.mp4"
    src.write_bytes(b"mp4")
    fake_ff = tmp_path / "ffmpeg.exe"
    fake_ff.write_bytes(b"ff")
    wav = _make_wav(tmp_path / "offline_dual.wav")
    tx = tmp_path / "offline_dual.words.json"

    # Build 3 clearly separated sentences (each ~5 s) for 3 offline arcs.
    tx_words: list[dict[str, Any]] = []
    t_ms = 0
    for s_idx in range(3):
        for w_i in range(6):
            tok = f"word{s_idx}_{w_i}." if w_i == 5 else f"word{s_idx}_{w_i}"
            tx_words.append({"w": tok, "start_ms": t_ms, "end_ms": t_ms + 700, "conf": 0.98})
            t_ms += 750
        t_ms += 1_000
    tx.write_text(json.dumps({"words": tx_words}), encoding="utf-8")

    monkeypatch.setattr(episode_mod, "detect_cuda_gpu_indices", lambda: (0, 1))
    monkeypatch.setattr(episode_mod, "probe_duration_ms", lambda _p, _f: 25_000)
    monkeypatch.setattr(episode_mod, "extract_audio", lambda *_a, **_kw: wav)
    monkeypatch.setattr(
        episode_mod,
        "build_or_load_episode_proxy",
        lambda *_a, **_kw: EpisodeMediaProxy(
            source_video=src,
            proxy_video_640p=src,
            episode_wav_48k=wav,
            source_width=1920,
            source_height=1080,
            proxy_width=640,
            proxy_height=360,
            fps=25.0,
            duration_ms=25_000,
            hwaccel_used="cuda",
        ),
    )
    monkeypatch.setattr(
        episode_mod,
        "discover_viral_arcs_offline",
        lambda *_a, **_kw: [
            ((0,), 0.95, "arc-1"),
            ((1,), 0.90, "arc-2"),
            ((2,), 0.85, "arc-3-reserve"),
        ],
    )

    active = 0
    max_active = 0
    lock = threading.Lock()
    seen_gpus: dict[str, int | None] = {}
    seen_sem_cap: list[int] = []
    cand3_done = threading.Event()
    cand12_barrier = threading.Barrier(2, timeout=3.0)

    def _fake_offline_compile(**kw: Any) -> Any:
        nonlocal active, max_active
        cid: str = kw["clip_id"]
        cfg_in: V8CompileConfig = kw["config"]
        out_d: Path = kw["out_dir"]
        out_d.mkdir(parents=True, exist_ok=True)
        with lock:
            active += 1
            max_active = max(max_active, active)
            seen_gpus[cid] = cfg_in.gpu_index
            if cfg_in._render_semaphore is not None:
                seen_sem_cap.append(cfg_in._render_semaphore._value)
        try:
            if "-r03-" in cid:
                # Speculative reserve finishes FIRST so we verify deterministic rank & cleanup!
                mp4_p = out_d / f"{cid}.v8.mp4"
                ass_p = out_d / f"{cid}.v8.ass"
                mp4_p.write_bytes(b"surplus")
                ass_p.write_text("[Script Info]\n", encoding="utf-8")
                res = _fake_compile_result(
                    cid, out_d, kw["words"], kw["clip_in_ms"], kw["clip_out_ms"], mp4_p, ass_p
                )
                cand3_done.set()
                return res
            # Prove candidates 1 & 2 run truly concurrently!
            cand12_barrier.wait()
            cand3_done.wait(timeout=2.0)
            mp4_p = out_d / f"{cid}.v8.mp4"
            ass_p = out_d / f"{cid}.v8.ass"
            mp4_p.write_bytes(b"kept")
            ass_p.write_text("[Script Info]\n", encoding="utf-8")
            return _fake_compile_result(
                cid, out_d, kw["words"], kw["clip_in_ms"], kw["clip_out_ms"], mp4_p, ass_p
            )
        finally:
            with lock:
                active -= 1

    def _fake_compile_result(
        cid: str,
        out_d: Path,
        c_words: Sequence[Word],
        in_ms: int,
        out_ms: int,
        mp4_p: Path,
        ass_p: Path,
    ) -> Any:
        return types.SimpleNamespace(
            clip_id=cid,
            output_mp4=mp4_p,
            script=DirectorScript(clip_id=cid, hook_title_ckb=f"Hook {cid}"),
            script_path=out_d / f"{cid}.director.json",
            repaired_words=tuple(c_words),
            camera_filter="",
            camera_jump_cuts_ms=(),
            subtitles=SubtitleArtifact(engine="libass", ass_path=ass_p, chunk_count=1),
            locked_crops=(),
            critique=None,
            critique_revisions=0,
            director_backend="offline",
            sub_engine="libass",
            grill_report=_passing_grill(mp4_p, duration_ms=5_000),
            retained_intervals_ms=((in_ms, out_ms),),
            effective_fps=25.0,
            cold_open_end_ms=None,
            editorial_plan_path=None,
            otio_path=None,
            camera_plan_path=None,
            speech_rescue=None,
            lut_applied=None,
            used_broll_asset_ids=(),
        )

    def _fake_pack(compile_res: Any, **_kw: Any) -> ClientDeliveryPack:
        cid = compile_res.clip_id
        out_p = compile_res.output_mp4
        for suf in (".v8.srt", ".v8.edl", ".v8.otio", ".v8.cover.png", ".v8.social.zip"):
            out_p.with_name(f"{cid}{suf}").write_bytes(b"ok")
        compile_res.script_path.write_text("{}", encoding="utf-8")
        return ClientDeliveryPack(
            clip_id=cid,
            mp4_path=out_p,
            srt_path=out_p.with_name(f"{cid}.v8.srt"),
            edl_path=out_p.with_name(f"{cid}.v8.edl"),
            otio_path=out_p.with_name(f"{cid}.v8.otio"),
            cover_png_path=out_p.with_name(f"{cid}.v8.cover.png"),
            director_json_path=compile_res.script_path,
            grill_json_path=None,
            social_zip_path=out_p.with_name(f"{cid}.v8.social.zip"),
            hook_title_ckb=compile_res.script.hook_title_ckb,
            duration_ms=5_000,
            overlay_cleaned=True,
            overlay_bytes_reclaimed=0,
            grill_passed=True,
        )

    monkeypatch.setattr(episode_mod, "compile_v8_clip", _fake_offline_compile)
    monkeypatch.setattr(episode_mod, "_REAL_COMPILE_V8_CLIP", _fake_offline_compile)
    monkeypatch.setattr(episode_mod, "write_client_delivery_pack", _fake_pack)
    monkeypatch.setattr(episode_mod, "verify_client_pack_complete", lambda _p: None)
    monkeypatch.setattr(
        episode_mod,
        "write_client_review_html",
        lambda _packs, path, **_kw: (path.write_text("<html></html>", encoding="utf-8"), path)[1],
    )

    out_dir = tmp_path / "out_parallel_offline"
    res = compile_v8_episode(
        source=src,
        out_dir=out_dir,
        transcript_path=tx,
        config=V8EpisodeConfig(
            director="offline",
            language="en",
            max_clips=2,
            min_duration_ms=2_000,
            max_duration_ms=15_000,
            overgenerate_candidates=True,
            ffmpeg=fake_ff,
            enable_asd=False,
            enable_local_vlm=False,
        ),
    )
    assert max_active >= 2
    assert len(res.clips) == 2
    assert [c.rank for c in res.clips] == [1, 2]
    assert [c.sentence_indices for c in res.clips] == [(0,), (1,)]
    # Dual-GPU round-robin used both GPU 0 and GPU 1, and NVENC semaphore sized for 2 GPUs.
    assert set(seen_gpus.values()) >= {0, 1}
    assert any(v >= 6 for v in seen_sem_cap)
    # Surplus reserve candidate 3 sidecars were cleaned up cleanly!
    assert not any(p.name.find("-r03-") != -1 for p in out_dir.iterdir() if p.is_file())


def test_p10_d383_shortening_and_lengthening_replace_repairs_split_3word_beats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-383 holds for shortening repairs in offline director AND lengthening replace repairs."""
    from hawedit.v8.director import _build_offline_caption_beats
    from hawedit.v8.editorial_polish import EditorialPolishResult

    # 1. Shortening repair direction: repaired_words <=14 chars while raw_words is 17 chars.
    raw_long = (
        Word("ئەوە", 0, 200, 0.96),
        Word("ژیری", 250, 450, 0.96),
        Word("دەستکرد", 500, 750, 0.96),
    )
    repaired_short = (
        Word("ئەوە", 0, 200, 0.96),
        Word("ئەی", 250, 450, 0.96),
        Word("ئای", 500, 750, 0.96),
    )
    assert len(" ".join(w.w for w in raw_long)) == 17
    assert len(" ".join(w.w for w in repaired_short)) == 12
    beats_guarded = _build_offline_caption_beats(
        repaired_short,
        power_indices=frozenset(),
        raw_words=raw_long,
    )
    assert [b.word_indices for b in beats_guarded] == [(0, 1), (2,)]

    # 2. Lengthening op="replace" direction in compiler.py:
    #    Director emits a valid 12-char 3-word beat ('ئەوە ئەی ئای'), then polish/replace expands
    #    it to 17 chars ('ئەوە ژیری دەستکرد'); compiler splits it cleanly without D-383 crash!
    src = tmp_path / "replace_d383.mp4"
    src.write_bytes(b"mp4")
    wav = _make_wav(tmp_path / "replace_d383.wav")
    words_short = (
        Word("ئەوە", 0, 250, 0.97),
        Word("ئەی", 300, 550, 0.97),
        Word("ئای", 600, 900, 0.97),
        Word("گرنگە.", 950, 1_400, 0.97),
    )
    monkeypatch.setattr(
        compiler_mod,
        "_prepare_real_timeline",
        lambda **_kw: compiler_mod._PreparedTimeline(
            source_width=1920,
            source_height=1080,
            source_fps=25.0,
            effective_duration_ms=2_000,
            effective_words=words_short,
            raw_shot_cuts_ms=(),
            effective_shot_cuts_ms=(),
            effective_jump_cuts_ms=(),
            silence_plan=None,
            assembly_spans=None,
            clip_wav_path=wav,
            proxy_mp4_path=src,
            director_proxy_mp4=None,
        ),
    )
    monkeypatch.setattr(
        "hawedit.visual_saliency.analyze_visual_saliency",
        lambda *_a, **_kw: VisualSaliencyTimeline((), (), (), (), ("test",)),
    )
    monkeypatch.setattr(
        "hawedit.v8.editorial_polish.polish_clip_editorial_ckb",
        lambda *_a, **_kw: EditorialPolishResult(
            hook_title_ckb="ئەوە ژیری دەستکرد گرنگە",
            hook_synthesized=True,
            word_repairs=(
                WordRepair(word_index=1, original="ئەی", repaired="ژیری", reason="replace"),
                WordRepair(word_index=2, original="ئای", repaired="دەستکرد", reason="replace"),
            ),
            insight_interrupts=(),
            visual_cues=(),
        ),
    )

    seen_sub_beats: list[tuple[CaptionBeat, ...]] = []

    def _fake_subs(_self: Any, **kw: Any) -> SubtitleArtifact:
        seen_sub_beats.append(kw["script"].caption_beats)
        out_p: Path = kw["out_dir"]
        out_p.mkdir(parents=True, exist_ok=True)
        ass_p = out_p / f"{kw['script'].clip_id}.v8.ass"
        ass_p.write_text("[Script Info]\n", encoding="utf-8")
        return SubtitleArtifact(engine="libass", ass_path=ass_p, chunk_count=2)

    def _fake_media(_self: Any, **kw: Any) -> Path:
        mp4_p: Path = kw["output_mp4"]
        mp4_p.write_bytes(b"mp4")
        return mp4_p

    monkeypatch.setattr(compiler_mod.DefaultV8SubtitleRenderer, "render_subtitles", _fake_subs)
    monkeypatch.setattr(compiler_mod.DefaultV8ClipRenderer, "render_clip_media", _fake_media)

    class _ShortBeatDir:
        def direct_clip(self, **kw: Any) -> DirectorScript:
            return DirectorScript(
                clip_id=kw["clip_id"],
                hook_title_ckb="ئەوە گرنگە",
                caption_beats=(
                    CaptionBeat(word_indices=(0, 1, 2), power_word_index=2, accent_color="#B8FF2E"),
                    CaptionBeat(word_indices=(3,), power_word_index=None, accent_color="#FFE500"),
                ),
            )

        def critique_clip(self, **_kw: Any) -> CritiqueVerdict:
            return CritiqueVerdict(approved=True, score=95.0)

    monkeypatch.setattr(compiler_mod, "create_director_brain", lambda *_a, **_kw: _ShortBeatDir())

    res = compile_v8_clip(
        source_mp4=src,
        clip_id="r8-replace-d383",
        clip_in_ms=0,
        clip_out_ms=2_000,
        words=words_short,
        out_dir=tmp_path / "out_replace_d383",
        config=V8CompileConfig(
            language="ckb",
            director_backend="gemini",
            sub_engine="libass",
            enable_audio_proofread=False,
            enable_asd=False,
            enable_grill=False,
            enable_critique=False,
            enable_local_vlm=False,
        ),
    )
    assert [w.w for w in res.repaired_words[:3]] == ["ئەوە", "ژیری", "دەستکرد"]
    assert [b.word_indices for b in res.script.caption_beats] == [(0, 1), (2,), (3,)]
    assert res.script.caption_beats[0].power_word_index is None
    assert res.script.caption_beats[1].power_word_index == 2
    assert seen_sub_beats and [b.word_indices for b in seen_sub_beats[-1]] == [(0, 1), (2,), (3,)]


def test_p10_arc_discovery_rejects_interior_incomplete_sentences_offline_and_path_a(
    tmp_path: Path,
) -> None:
    """Offline and Gemini Path A arc discovery never emit spans crossing complete=False."""
    from hawedit.sentences import Sentence
    from hawedit.v8.episode import _discover_arcs_gemini_path_a, discover_viral_arcs_offline

    def _sent(tokens: list[str], start_ms: int, end_ms: int, *, complete: bool = True) -> Sentence:
        step = max(1, (end_ms - start_ms) // len(tokens))
        ws = tuple(
            Word(tok, start_ms + idx * step, min(end_ms, start_ms + (idx + 1) * step), 0.96)
            for idx, tok in enumerate(tokens)
        )
        return Sentence(words=ws, complete=complete)

    # Sentence 0..2 span 32 s, with sentence 1 incomplete BEFORE min_duration_ms (20 s) is hit.
    # Sentence 3..4 form a clean 24 s complete arc right after the incomplete sentence!
    sentences = (
        _sent(["یەکەم", "بابەتی", "گرنگە."], 0, 10_000, complete=True),
        _sent(["بەڵام", "ئەمە", "نیوەچڵە"], 10_200, 18_000, complete=False),
        _sent(["کۆتایی", "بەشی", "یەکەم."], 18_200, 32_000, complete=True),
        _sent(["نهێنی", "سەرکەوتنی", "کارەکە", "لێرەدایە."], 33_000, 45_000, complete=True),
        _sent(["بۆیە", "هەمووان", "باوەڕیان", "پێکرد."], 45_200, 57_000, complete=True),
    )
    all_words = tuple(w for s in sentences for w in s.words)

    # 1. Offline discovery must NEVER include incomplete sentence index 1, and picks clean (3, 4).
    wav = _make_wav(tmp_path / "incomplete_guard.wav", duration_s=1.0)
    arcs_off = discover_viral_arcs_offline(
        sentences,
        wav,
        max_clips=3,
        min_duration_ms=20_000,
        max_duration_ms=40_000,
        min_separation_ms=500,
        language="ckb",
    )
    assert arcs_off
    for sent_indices, _score, _reason in arcs_off:
        assert 1 not in sent_indices
        assert all(sentences[idx].complete for idx in sent_indices)
    assert any(sent_indices == (3, 4) for sent_indices, _, _ in arcs_off)

    # 2. Gemini Path A skips higher-scored candidate spanning incomplete index 1 and selects (3, 4).
    def _fake_path_a(*_a: Any, **_kw: Any) -> list[Any]:
        return [
            types.SimpleNamespace(in_ms=0, out_ms=32_000, score=0.99, rank=1),
            types.SimpleNamespace(in_ms=33_000, out_ms=57_000, score=0.85, rank=2),
        ]

    arcs_pa = _discover_arcs_gemini_path_a(
        media_id="path-a-incomplete",
        words=all_words,
        sentences=sentences,
        audio_wav_path=None,
        cfg=V8EpisodeConfig(max_clips=2, min_separation_ms=500, language="ckb"),
        gemini_discoverer=_fake_path_a,
        language="ckb",
    )
    assert len(arcs_pa) == 1
    assert arcs_pa[0][0] == (3, 4)
