"""Wave 4 regression suite: V8 engine fail-stop, timeline sync, wire tokens, ASR abort, UTF-8."""

from __future__ import annotations

import ast
import io
import json
import math
import os
import subprocess
import sys
import threading
import types
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from numpy.typing import NDArray

from hawedit.captions import FontCoverageError, find_ffmpeg
from hawedit.ingest import IngestError
from hawedit.render import RenderError
from hawedit.sentences import Sentence
from hawedit.transcripts import Word
from hawedit.v8 import (
    __main__ as v8_main_mod,
)
from hawedit.v8 import (
    broll,
    delivery_pack,
    editorial_polish,
    episode,
    hyperframes_subs,
    omni_http_asr,
    visual_aware,
)
from hawedit.v8.__main__ import build_episode_parser, build_parser
from hawedit.v8.__main__ import main as v8_cli_main
from hawedit.v8.asd import (
    ActiveSpeakerError,
    FaceDetectionFrame,
    _load_onnx_session,
    _score_with_light_asd_onnx,
    detect_exact_assembled_cuts_ms,
)
from hawedit.v8.broll import (
    BRollError,
    _extract_middle_frame_jpeg,
    _write_bytes_atomic,
    resolve_visual_cues_to_broll,
)
from hawedit.v8.compiler import (
    DefaultV8ActiveSpeakerTracker,
    DefaultV8ClipRenderer,
    LockedCropWindow,
    SubtitleArtifact,
    V8CompileConfig,
    V8CompileError,
    V8CompileResult,
    _normalize_critique_word_repairs,
    _project_crops_to_intervals,
    compile_v8_clip,
    select_clip_span_from_sentences,
)
from hawedit.v8.delivery_pack import (
    DeliveryPackError,
    _rel_href,
    _sentences_for_v8_srt,
    build_v8_otio_timeline,
    write_client_delivery_pack,
)
from hawedit.v8.director import OfflineRestrainedDirector
from hawedit.v8.editorial_polish import (
    EditorialPolishError,
    _call_polish_llm,
    _clean_single_line,
    polish_clip_editorial_ckb,
)
from hawedit.v8.episode import V8EpisodeConfig, compile_v8_episode
from hawedit.v8.omni_http_asr import (
    OmniHttpAsrError,
    _parse_segment_words,
    transcribe_episode_via_omni_http,
)
from hawedit.v8.schema import CameraMove, CutRegion, DirectorScript, VisualInterrupt, WordRepair
from hawedit.v8.story_editor import (
    MultiCutStoryRecipe,
    StoryEditorError,
    TranscriptBlock,
    VisualCue,
    WordSpan,
    _cure_local_story_boundaries_word_level,
    _rerank_multicut_finalists,
    compile_story_to_assembly_spans,
    format_episode_transcript_dom,
)
from hawedit.v8.styles import get_client_style_preset
from hawedit.v8.tiktok_subs import (
    TikTokSubtitleError,
    _draw_caption_chunk,
    _parse_visual_interrupt_card,
    _SkiaHarfBuzzShaper,
    build_viral_tiktok_ass,
    pace_viral_captions,
    render_tiktok_overlay_video,
)
from hawedit.v8.visual_aware import (
    _LOCAL_GPU_GROUNDING_WORKER,
    VisualAwareError,
    run_local_video_awareness,
)

_FONTS_DIR = Path(__file__).resolve().parents[1] / "assets" / "fonts"
_VAZIRMATN_TTF = _FONTS_DIR / "Vazirmatn.ttf"
_NOTO_NASKH_TTF = _FONTS_DIR / "NotoNaskhArabic-Regular.ttf"


def _make_words(tokens: list[str], *, start_ms: int = 200, step_ms: int = 350) -> tuple[Word, ...]:
    out: list[Word] = []
    cur = start_ms
    for tok in tokens:
        out.append(Word(tok, cur, cur + step_ms - 50, 0.98))
        cur += step_ms
    return tuple(out)


def _make_solid_mp4(path: Path, *, duration_s: float = 2.0) -> Path:
    ffmpeg = find_ffmpeg()
    assert ffmpeg is not None
    proc = subprocess.run(
        [
            str(ffmpeg),
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c=#1b2432:s=320x180:r=25:d={duration_s}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=48000:duration={duration_s}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            "-y",
            str(path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=30.0,
    )
    assert proc.returncode == 0, proc.stderr
    return path


# ---------------------------------------------------------------------------
# 1. tiktok_subs.py + editorial_polish.py (C3, H4, H6, M4)
# ---------------------------------------------------------------------------


def test_tiktok_subs_wire_tokens_render_cleanly_skia_and_libass() -> None:
    """C3: LIST:/VS:/;; wire tokens render structured cards with zero raw wire tokens."""
    list_wire = "LIST:تواناکان | کاری خێرا ;; کەمکردنەوەی خەرجی"
    vs_wire = "VS:بەراورد | ڕێگای کۆن ;; ڕێگای نوێ"
    stray_wire = "خاڵی یەکەم ;; خاڵی دووەم"

    parsed_list = _parse_visual_interrupt_card(list_wire)
    assert parsed_list.kind == "checklist"
    assert parsed_list.hero == "تواناکان"
    assert parsed_list.body_lines == ("• کاری خێرا", "• کەمکردنەوەی خەرجی")

    parsed_vs = _parse_visual_interrupt_card(vs_wire)
    assert parsed_vs.kind == "vs"
    assert parsed_vs.hero == "بەراورد"
    assert parsed_vs.body_lines == ("ڕێگای کۆن", "ڕێگای نوێ")

    parsed_stray = _parse_visual_interrupt_card(stray_wire)
    assert parsed_stray.kind == "plain"
    assert parsed_stray.body_lines == ("خاڵی یەکەم", "خاڵی دووەم")

    # Skia layout renders structured cards cleanly (secondary divider on 2-side VS).
    shaper = _SkiaHarfBuzzShaper(_VAZIRMATN_TTF)
    preset = get_client_style_preset("viral_gold")
    list_lay = shaper.layout_visual_interrupt(
        3_000,
        5_200,
        list_wire,
        "chest",
        width=1080,
        height=1920,
        y_center_px=1380,
        preset=preset,
    )
    assert list_lay.stat_hero is not None
    assert list_lay.divider_rect is not None
    assert list_lay.secondary_divider_rect is None
    assert len(list_lay.lines) == 2

    vs_lay = shaper.layout_visual_interrupt(
        6_000,
        8_200,
        vs_wire,
        "chest",
        width=1080,
        height=1920,
        y_center_px=1380,
        preset=preset,
    )
    assert vs_lay.stat_hero is not None
    assert vs_lay.divider_rect is not None
    assert vs_lay.secondary_divider_rect is not None
    assert len(vs_lay.lines) == 2

    # libass output contains zero raw wire tokens and never emits \r resets.
    words = _make_words(["کۆمەڵگەی", "کوردی", "گرنگە", "زۆر", "بەڕاستی"])
    chunks = pace_viral_captions(words, duration_ms=10_000)
    ass = build_viral_tiktok_ass(
        chunks,
        clip_duration_ms=10_000,
        visual_interrupts=(
            (3_000, 5_000, list_wire, "chest"),
            (5_500, 7_500, vs_wire, "top"),
            (7_800, 9_400, stray_wire, "chest"),
        ),
    )
    assert "LIST:" not in ass
    assert "VS:" not in ass
    assert ";;" not in ass
    assert r"\r" not in ass
    assert "تواناکان" in ass and "کاری خێرا" in ass and "ڕێگای نوێ" in ass
    assert r"{\c&H" in ass


def test_tiktok_subs_font_aware_decorative_fallback_and_strict_uncovered_glyph() -> None:
    """M4: Font-aware fallback handles decorative marks; non-decorative uncovered glyphs fail."""
    vazir = _SkiaHarfBuzzShaper(_VAZIRMATN_TTF)
    shaped_check = vazir.shape_token("✓ خاڵی گرنگ", 48.0, base_rtl=True)
    assert shaped_check.advance_px > 0.0
    assert "✓" not in vazir.sanitize_decorative_text("✓ خاڵی گرنگ")
    with pytest.raises(TikTokSubtitleError, match=r"\.notdef"):
        vazir.shape_token("کوردی 𓀀", 48.0, base_rtl=True)

    noto = _SkiaHarfBuzzShaper(_NOTO_NASKH_TTF)
    shaped_punct = noto.shape_token("ئامار… — بڕگە – کۆتایی • خاڵ", 48.0, base_rtl=True)
    assert shaped_punct.advance_px > 0.0
    with pytest.raises(TikTokSubtitleError, match=r"\.notdef"):
        noto.shape_token("کوردی 𓀀", 48.0, base_rtl=True)


def test_render_tiktok_overlay_video_atomic_tmp_and_cleanup_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H4: render_tiktok_overlay_video encodes to sibling .tmp.mov and cleans up on error."""
    words = _make_words(["سڵاو", "کوردستان"])
    chunks = pace_viral_captions(words, duration_ms=400)
    out_mov = tmp_path / "clip.v8.overlay.mov"
    captured_cmds: list[list[str]] = []

    class _FailPopen:
        def __init__(self, cmd: list[str], **_kw: Any) -> None:
            captured_cmds.append(list(cmd))
            self.stdin = io.BytesIO()
            Path(cmd[-1]).write_bytes(b"partial-corrupt-mov")
            self._rc = 1

        def poll(self) -> int:
            return self._rc

        def wait(self, timeout: float | None = None) -> int:
            _ = timeout
            return self._rc

        def kill(self) -> None:
            pass

    monkeypatch.setattr(subprocess, "Popen", _FailPopen)
    with pytest.raises(TikTokSubtitleError, match="FFmpeg overlay encode failed"):
        render_tiktok_overlay_video(
            chunks,
            duration_ms=400,
            output_mov_or_mkv=out_mov,
            font_path=_VAZIRMATN_TTF,
            fps=10.0,
            width=128,
            height=128,
            y_center_px=64,
        )
    fail_tmp = Path(captured_cmds[0][-1])
    assert fail_tmp.parent == tmp_path
    assert fail_tmp.name.startswith("clip.v8.overlay.") and fail_tmp.name.endswith(".tmp.mov")
    assert not fail_tmp.exists()
    assert not out_mov.exists()

    # Success path atomically promotes unique .tmp.mov -> final path.
    class _OkPopen(_FailPopen):
        def __init__(self, cmd: list[str], **_kw: Any) -> None:
            super().__init__(cmd)
            Path(cmd[-1]).write_bytes(b"\x00\x00\x00\x18ftypqt  ")
            self._rc = 0

    monkeypatch.setattr(subprocess, "Popen", _OkPopen)
    rendered = render_tiktok_overlay_video(
        chunks,
        duration_ms=400,
        output_mov_or_mkv=out_mov,
        font_path=_VAZIRMATN_TTF,
        fps=10.0,
        width=128,
        height=128,
        y_center_px=64,
    )
    ok_tmp = Path(captured_cmds[1][-1])
    assert ok_tmp != fail_tmp
    assert rendered == out_mov
    assert out_mov.read_bytes() == b"\x00\x00\x00\x18ftypqt  "
    assert not ok_tmp.exists()


def test_editorial_polish_wraps_llm_errors_and_sanitizes_newlines_and_checkmarks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """H6 + M4: _call_polish_llm wraps JSON/model errors; polish strips newlines and checkmarks."""
    monkeypatch.delenv("HAWEDIT_OMNI_MODEL", raising=False)

    # 1. Local /models invalid JSON -> EditorialPolishError.
    with pytest.raises(EditorialPolishError, match="Failed to select local chat model"):
        _call_polish_llm(
            "prompt",
            backend="local-omni",
            model_id="",
            base_url="http://127.0.0.1:9999/v1",
            transport=lambda _u, _b, _h: (200, b"not-json"),
        )

    # 2. Local /models non-dict JSON / empty models list -> EditorialPolishError.
    with pytest.raises(EditorialPolishError, match="Failed to select local chat model"):
        _call_polish_llm(
            "prompt",
            backend="local-omni",
            model_id="",
            base_url="http://127.0.0.1:9999/v1",
            transport=lambda _u, _b, _h: (200, b'["unexpected-list"]'),
        )

    # 3. Local /chat/completions malformed JSON content -> EditorialPolishError.
    with pytest.raises(EditorialPolishError, match="Malformed local editorial polish JSON"):
        _call_polish_llm(
            "prompt",
            backend="local-omni",
            model_id="qwen-test",
            base_url="http://127.0.0.1:9999/v1",
            transport=lambda _u, _b, _h: (
                200,
                json.dumps({"choices": [{"message": {"content": "{bad"}}]}).encode("utf-8"),
            ),
        )

    # 4. Gemini malformed response JSON -> EditorialPolishError.
    monkeypatch.setattr(editorial_polish, "read_credential", lambda _k: "fake-key")
    with pytest.raises(EditorialPolishError, match="Malformed Gemini polish JSON"):
        _call_polish_llm(
            "prompt",
            backend="gemini",
            model_id="gemini-2.5-flash",
            base_url=None,
            transport=lambda _u, _b, _h: (200, b'{"candidates":[{"content":{"parts":[]}}]}'),
        )

    # 5. Single-line sanitizer collapses newlines and strips ✓ / ✔ across polished fields.
    assert _clean_single_line("✓ خاڵی\nگرنگ\r\n✔") == "خاڵی گرنگ"
    words = _make_words(
        [
            "سیستەمی",
            "زیرەکی",
            "دەستکرد",
            "بەڕاستی",
            "ئابووری",
            "کوردستان",
            "دەگۆڕێت",
            "بە",
            "تەواوی",
            "لە",
            "داهاتوودا.",
        ]
    )
    payload = {
        "hook_title_ckb": "✓ زیرەکی دەستکرد\nئابووری کوردستان دەگۆڕێت ✔",
        "word_repairs": [
            {
                "word_index": 0,
                "original": "سیستەمی",
                "repaired": "✓ سیستەمی\nنوێ",
                "reason": "fix\n✓",
            }
        ],
        "insight_cards": [
            {
                "anchor_word_idx": 5,
                "card_type": "checklist",
                "kicker_ckb": "✓ تواناکان\n✔",
                "headline_ckb": "کاری خێرا\nو پاک ✔",
                "stat_hero": "",
                "bullets_ckb": ["✓ کاری خێرا\nبۆ بازاڕ", "✔ داهاتی زیاتر\nلە کوردستان"],
            }
        ],
        "visual_cues": [],
    }
    res = polish_clip_editorial_ckb(
        words,
        duration_ms=12_000,
        backend="local-omni",
        model_id="qwen-test",
        base_url="http://127.0.0.1:9999/v1",
        transport=lambda _u, _b, _h: (
            200,
            json.dumps({"choices": [{"message": {"content": json.dumps(payload)}}]}).encode(
                "utf-8"
            ),
        ),
    )
    assert "\n" not in res.hook_title_ckb
    assert "✓" not in res.hook_title_ckb and "✔" not in res.hook_title_ckb
    assert res.insight_interrupts
    for vi in res.insight_interrupts:
        assert "\n" not in vi.text_ckb
        assert "✓" not in vi.text_ckb and "✔" not in vi.text_ckb


# ---------------------------------------------------------------------------
# 2. hyperframes_subs.py (C4, H4)
# ---------------------------------------------------------------------------


def test_hyperframes_strict_kurdish_font_css_and_atomic_tmp_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C4 + H4: HyperFrames validates Kurdish font coverage, avoids CSS fallback, cleans .tmp."""
    words = _make_words(["کۆمەڵگەی", "کوردی", "گرنگە"])
    chunks = pace_viral_captions(words, duration_ms=3_000)

    # C4a: Fake/corrupt font bytes must fail-stop via assert_font_covers_kurdish.
    bad_font = tmp_path / "bad.ttf"
    bad_font.write_bytes(b"not-a-valid-ttf")
    with pytest.raises(FontCoverageError):
        hyperframes_subs.render_hyperframes_overlay_video(
            chunks,
            duration_ms=3_000,
            output_mov_or_webm=tmp_path / "out.mov",
            font_path=bad_font,
        )

    # C4b: Generated CSS declares ONLY "HawEditKurdish" with zero system fallback font stack.
    html_doc = hyperframes_subs.build_hyperframes_overlay_html(
        chunks,
        duration_ms=3_000,
        font_filename=_VAZIRMATN_TTF.name,
        gsap_filename="gsap.min.js",
    )
    assert 'font-family: "HawEditKurdish";' in html_doc
    assert "sans-serif" not in html_doc
    assert '"Noto Naskh Arabic"' not in html_doc

    # H4: Renders to sibling .tmp.mov and removes it on CLI failure.
    fake_cli = tmp_path / "hyperframes.cmd"
    fake_cli.write_text("@echo off\n", encoding="utf-8")
    fake_gsap = tmp_path / "gsap.min.js"
    fake_gsap.write_text("window.gsap={};", encoding="utf-8")
    monkeypatch.setattr(hyperframes_subs, "_find_vendored_gsap", lambda _cli: fake_gsap)

    out_mov = tmp_path / "hf.v8.overlay.mov"
    seen_out: list[Path] = []

    def _fail_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        target = Path(cmd[cmd.index("-o") + 1])
        seen_out.append(target)
        target.write_bytes(b"corrupt-partial")
        return subprocess.CompletedProcess(cmd, 1, "", "render failure")

    monkeypatch.setattr(subprocess, "run", _fail_run)
    with pytest.raises(TikTokSubtitleError, match="render failure"):
        hyperframes_subs.render_hyperframes_overlay_video(
            chunks,
            duration_ms=3_000,
            output_mov_or_webm=out_mov,
            font_path=_VAZIRMATN_TTF,
            cli_path=fake_cli,
        )
    assert len(seen_out) == 1
    assert seen_out[0].parent == tmp_path
    assert seen_out[0].name.startswith("hf.v8.overlay.") and seen_out[0].name.endswith(".tmp.mov")
    assert not seen_out[0].exists()
    assert not out_mov.exists()


# ---------------------------------------------------------------------------
# 3. story_editor.py (H5, H6)
# ---------------------------------------------------------------------------


def test_story_editor_tail_pop_prunes_maps_and_cold_open_respects_prev_word() -> None:
    """H5: Popping <900ms tail span prunes index/ms maps; mid-episode cold open obeys prev_end."""
    # Word 0..1 precede the story; words 2..7 are main beat (>=2s);
    # words 8..9 are a separated <900ms trailing beat after a long gap;
    # words 5..7 form a mid-episode cold open (first_idx=5 > 0, close to word 4's end_ms).
    words = (
        Word("پێشەکی", 0, 500, 0.99),
        Word("کۆن.", 520, 1_000, 0.99),
        Word("ئەمە", 1_040, 1_400, 0.99),
        Word("چیرۆکێکی", 1_420, 1_900, 0.99),
        Word("گرنگە", 1_920, 2_400, 0.99),
        Word("بەڕاستی", 2_410, 2_900, 0.99),
        Word("هەمووان", 2_920, 3_400, 0.99),
        Word("دەگۆڕێت.", 3_420, 3_950, 0.99),
        # Trailing separate beat after a jump (>5s later) with duration < 900 ms.
        Word("کۆتایی", 9_000, 9_220, 0.99),
        Word("بوو.", 9_240, 9_450, 0.99),
    )
    recipe = MultiCutStoryRecipe(
        story_id="h5-test",
        hook_title_ckb="چیرۆکێکی گرنگە بۆ هەمووان",
        keep_spans=(WordSpan(2, 7, "hook"), WordSpan(8, 9, "payoff")),
        drop_ranges=(),
        visual_cues=(),
        cold_open_span=WordSpan(5, 7, "cold_open"),
        viral_score=0.9,
        rationale_ckb="test",
    )
    compiled = compile_story_to_assembly_spans(
        words,
        recipe,
        audio_wav=None,
        clip_pad_before_ms=120,
        clip_pad_after_ms=100,
        auto_prune_fillers=False,
    )

    # H5b: Cold open is run_pos == 0 with first_idx == 5; prev word 4 ends at 2400 ms.
    assert compiled.assembly_spans[0].role == "cold_open"
    assert compiled.assembly_spans[0].source_in_ms >= words[4].end_ms

    # H5a: Trailing <900ms span (words 8..9) was popped and pruned from both maps.
    assert set(compiled.original_to_output_word_idx.keys()) == set(
        compiled.word_idx_to_output_ms.keys()
    )
    assert 8 not in compiled.original_to_output_word_idx
    assert 9 not in compiled.original_to_output_word_idx
    assert all(
        0 <= out_idx < len(compiled.remapped_words)
        for out_idx in compiled.original_to_output_word_idx.values()
    )
    assert all(
        0 <= out_ms <= compiled.total_duration_ms
        for out_ms in compiled.word_idx_to_output_ms.values()
    )


def test_story_editor_corrupt_audio_wav_and_llm_errors_propagate(tmp_path: Path) -> None:
    """H6: Explicit missing/corrupt audio_wav and StoryEditorError never silently swallow."""
    words = _make_words(
        [
            "یەکەم",
            "دووەم",
            "سێیەم",
            "چوارەم",
            "پێنجەم",
            "شەشەم",
            "حەوتەم",
            "هەشتەم",
            "نۆیەم",
            "دەیەم.",
        ]
    )
    missing_wav = tmp_path / "missing.wav"
    corrupt_wav = tmp_path / "corrupt.wav"
    corrupt_wav.write_bytes(b"RIFF_CORRUPT_HEADER")

    # audio_wav=None stays optional and succeeds.
    dom_text, blocks = format_episode_transcript_dom(words, audio_wav=None)
    assert dom_text and blocks

    # Explicit missing/corrupt audio_wav raises loudly.
    with pytest.raises((OSError, ValueError)):
        format_episode_transcript_dom(words, audio_wav=missing_wav)
    with pytest.raises((OSError, ValueError)):
        format_episode_transcript_dom(words, audio_wav=corrupt_wav)

    recipe = MultiCutStoryRecipe(
        story_id="s1",
        hook_title_ckb="چیرۆکی سەرەکی ئەمڕۆ",
        keep_spans=(WordSpan(0, len(words) - 1, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        viral_score=0.85,
        rationale_ckb="test",
    )
    with pytest.raises((OSError, ValueError)):
        compile_story_to_assembly_spans(words, recipe, audio_wav=corrupt_wav)

    # StoryEditorError propagates cleanly from word-level boundary cure and finalist rerank.
    def failing_tx(_url: str, _body: bytes | None, _headers: Mapping[str, str]) -> tuple[int, str]:
        return 500, "llm down"

    with pytest.raises(StoryEditorError):
        _cure_local_story_boundaries_word_level(
            words,
            recipe,
            min_duration_ms=2_000,
            max_duration_ms=10_000,
            model_id="qwen-test",
            base_url="http://127.0.0.1:9999/v1",
            transport=failing_tx,
        )

    recipe2 = MultiCutStoryRecipe(
        story_id="s2",
        hook_title_ckb="چیرۆکی دووەم ئەمڕۆ",
        keep_spans=(WordSpan(0, len(words) - 1, "hook"),),
        drop_ranges=(),
        visual_cues=(),
        viral_score=0.80,
        rationale_ckb="test2",
    )
    dummy_blocks = (
        TranscriptBlock(
            block_id=0,
            start_word_idx=0,
            end_word_idx=len(words) - 1,
            start_ms=words[0].start_ms,
            end_ms=words[-1].end_ms,
            text=" ".join(w.w for w in words),
        ),
    )
    with pytest.raises(StoryEditorError):
        _rerank_multicut_finalists(
            words,
            (recipe, recipe2),
            blocks=dummy_blocks,
            model_id="qwen-test",
            base_url="http://127.0.0.1:9999/v1",
            transport=failing_tx,
        )


# ---------------------------------------------------------------------------
# 4. omni_http_asr.py (C1, C5)
# ---------------------------------------------------------------------------


def test_omni_http_asr_20_segment_pool_aborts_immediately_on_first_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C5a: 20-segment ASR pool cancels remaining futures immediately on first failure."""
    fake_src = tmp_path / "episode.mp4"
    fake_src.write_bytes(b"mp4")
    fake_wav = tmp_path / "stage0" / "audio.wav"
    fake_wav.parent.mkdir(parents=True, exist_ok=True)
    fake_wav.write_bytes(b"RIFF\x00\x00\x00\x00WAVE")
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"")

    twenty_windows = [(i * 5_000, i * 5_000 + 4_000) for i in range(20)]
    monkeypatch.setattr(omni_http_asr, "extract_audio", lambda *_a, **_kw: fake_wav)
    monkeypatch.setattr(omni_http_asr, "detect_speech", lambda *_a, **_kw: twenty_windows)
    monkeypatch.setattr(
        omni_http_asr, "group_vad_regions_for_asr", lambda *_a, **_kw: twenty_windows
    )
    monkeypatch.setattr(omni_http_asr, "_cut_wav_slice", lambda *_a, **_kw: b"RIFF0000WAVE")

    call_count = 0
    lock = threading.Lock()

    def _boom_transport(_url: str, _body: bytes, _headers: Mapping[str, str]) -> tuple[int, bytes]:
        nonlocal call_count
        with lock:
            call_count += 1
        # Returns text without word timestamps -> _parse_segment_words raises OmniHttpAsrError
        # immediately inside _run_one, setting abort and cancelling the remaining 18+ futures.
        return 200, b'{"text": "no word timestamps"}'

    with pytest.raises(OmniHttpAsrError, match="without word timestamps"):
        transcribe_episode_via_omni_http(
            fake_src,
            tmp_path,
            endpoints=("http://127.0.0.1:8001", "http://127.0.0.1:8002"),
            ffmpeg=fake_ffmpeg,
            transport=_boom_transport,
        )
    assert 1 <= call_count <= 2


def test_omni_http_asr_parse_segment_words_clamps_overflow_and_rejects_nonfinite() -> None:
    """C5b: _parse_segment_words clamps slight edge drift and rejects out-of-window/non-finite."""
    clamped = _parse_segment_words(
        {
            "words": [
                {"word": "پێش", "start": -0.1, "end": 0.9, "confidence": 1.4},
                {"word": "کۆتایی", "start": 1.1, "end": 2.2, "confidence": float("nan")},
            ]
        },
        seg_start_ms=1_000,
        seg_end_ms=3_000,
    )
    assert len(clamped) == 2
    for w in clamped:
        assert 1_000 <= w.start_ms < w.end_ms <= 3_000
        assert 0.0 <= w.conf <= 1.0

    for bad_item in (
        {"word": "پێش", "start": -5.0, "end": -1.0},
        {"word": "کۆتایی", "start": 99.0, "end": 120.0},
        {"word": "پێچەوانە", "start": 1.5, "end": 0.5},
    ):
        with pytest.raises(OmniHttpAsrError, match="outside segment duration"):
            _parse_segment_words({"words": [bad_item]}, seg_start_ms=1_000, seg_end_ms=3_000)

    for bad_val in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(OmniHttpAsrError, match="non-finite"):
            _parse_segment_words(
                {"words": [{"word": "خراپ", "start": bad_val, "end": 1.0}]},
                seg_start_ms=0,
                seg_end_ms=2_000,
            )
        with pytest.raises(OmniHttpAsrError, match="non-finite"):
            _parse_segment_words(
                {"words": [{"word": "خراپ", "start": 0.1, "end": bad_val}]},
                seg_start_ms=0,
                seg_end_ms=2_000,
            )


# ---------------------------------------------------------------------------
# 5. visual_aware.py (C1, C4)
# ---------------------------------------------------------------------------


def test_visual_aware_gpu_worker_utf8_env_and_zero_silent_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C1 + C4: Subprocess forces UTF-8 env/replace; worker has no cuda:0 fallback or pass."""
    fake_mp4 = tmp_path / "clip.mp4"
    fake_mp4.write_bytes(b"mp4")
    fake_py = tmp_path / "python.exe"
    fake_py.write_bytes(b"")
    fake_tl = tmp_path / "timelens2"
    fake_tl.mkdir()

    monkeypatch.setattr(
        visual_aware,
        "resolve_local_visual_models",
        lambda **_kw: (None, fake_tl, fake_py),
    )
    monkeypatch.setattr(visual_aware, "select_local_vlm_device", lambda *_a, **_kw: "cuda:1")

    captured_kwargs: dict[str, Any] = {}

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_kwargs.update(kwargs)
        payload = json.dumps(
            {
                "sv6d_lines": [],
                "gesture_intervals_ms": [[1_000, 2_000, "gesturing"]],
                "reaction_intervals_ms": [],
                "models_used": ["MCG-NJU/TimeLens2-4B"],
            }
        )
        return subprocess.CompletedProcess(cmd, 0, stdout=payload, stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    res = run_local_video_awareness(fake_mp4, 4_000, strict=True)
    assert res is not None
    assert captured_kwargs["encoding"] == "utf-8"
    assert captured_kwargs["errors"] == "replace"
    assert captured_kwargs["env"]["PYTHONUTF8"] == "1"
    assert captured_kwargs["env"]["PYTHONIOENCODING"] == "utf-8"

    # Worker source AST audit: zero silent cuda:0 fallback and zero bare except-pass.
    tree = ast.parse(_LOCAL_GPU_GROUNDING_WORKER)
    assert '"cuda:0"' not in _LOCAL_GPU_GROUNDING_WORKER
    assert "'cuda:0'" not in _LOCAL_GPU_GROUNDING_WORKER
    assert "torch.cuda.device_count()" in _LOCAL_GPU_GROUNDING_WORKER
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            is_silent_pass = len(node.body) == 1 and isinstance(node.body[0], ast.Pass)
            assert not is_silent_pass, "Silent `except: pass` found in GPU grounding worker"


# ---------------------------------------------------------------------------
# 6. asd.py (C1, C4, M2)
# ---------------------------------------------------------------------------


def test_asd_onnx_cuda_strict_no_cpu_fallback_and_explicit_cpu_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C4: CUDA-requested ONNX fails without CPU fallback; explicit use_gpu=False uses CPU."""
    dummy_model = tmp_path / "light_asd.onnx"
    dummy_model.write_bytes(b"onnx")

    # 1. Missing CUDA provider when GPU requested -> ActiveSpeakerError.
    fake_ort_cpu = types.SimpleNamespace(
        get_available_providers=lambda: ["CPUExecutionProvider"],
        InferenceSession=lambda *_a, **_kw: pytest.fail("Should not instantiate without CUDA"),
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort_cpu)
    with pytest.raises(ActiveSpeakerError, match="CUDAExecutionProvider unavailable"):
        _load_onnx_session(dummy_model, gpu_device_id=1, use_gpu=True)

    # 2. CUDA advertised but InferenceSession silently drops to CPU -> ActiveSpeakerError.
    seen_providers: list[Any] = []

    class _SilentCpuFallbackSession:
        def __init__(self, _path: str, providers: list[Any]) -> None:
            seen_providers.append(providers)

        def get_providers(self) -> list[str]:
            return ["CPUExecutionProvider"]

    fake_ort_sneaky = types.SimpleNamespace(
        get_available_providers=lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"],
        InferenceSession=_SilentCpuFallbackSession,
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort_sneaky)
    with pytest.raises(ActiveSpeakerError, match="did not activate CUDAExecutionProvider"):
        _load_onnx_session(dummy_model, gpu_device_id=1, use_gpu=True)
    assert seen_providers == [[("CUDAExecutionProvider", {"device_id": 1})]]

    # 3. Explicit use_gpu=False uses CPUExecutionProvider cleanly.
    cpu_providers: list[Any] = []

    class _CpuSession:
        def __init__(self, _path: str, providers: list[Any]) -> None:
            cpu_providers.append(providers)

        def get_providers(self) -> list[str]:
            return ["CPUExecutionProvider"]

    fake_ort_ok_cpu = types.SimpleNamespace(
        get_available_providers=lambda: ["CPUExecutionProvider"],
        InferenceSession=_CpuSession,
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort_ok_cpu)
    sess = _load_onnx_session(dummy_model, gpu_device_id=1, use_gpu=False)
    assert isinstance(sess, _CpuSession)
    assert cpu_providers == [["CPUExecutionProvider"]]


def test_asd_single_frame_two_class_logits_margin() -> None:
    """M2a: 1-frame (1, 2) ONNX logits compute arr[..., 1] - arr[..., 0], not arr[0, 0]."""

    class _Input:
        def __init__(self, name: str, shape: list[Any]) -> None:
            self.name = name
            self.shape = shape

    class _SingleFrameSession:
        def get_inputs(self) -> list[_Input]:
            return [_Input("video", [1, "T", 112, 112]), _Input("audio", [1, "4T", 13])]

        def run(
            self, _outputs: Any, _feed: dict[str, NDArray[np.float32]]
        ) -> list[NDArray[np.float32]]:
            return [np.array([[-4.0, 5.0]], dtype=np.float32)]

    gray_frames: dict[int, NDArray[np.uint8]] = {100: np.full((240, 320), 128, dtype=np.uint8)}
    audio_16k = np.zeros(8_000, dtype=np.float32)
    dets = (FaceDetectionFrame(at_ms=100, track_id=0, cx=160.0, cy=120.0, w=80.0, h=80.0),)
    scores = _score_with_light_asd_onnx(
        _SingleFrameSession(),
        gray_frames,
        audio_16k,
        dets,
        speaking_threshold=0.0,
    )
    assert len(scores) == 1
    assert scores[0].score == pytest.approx(9.0)
    assert scores[0].is_speaking is True


def test_asd_detect_exact_assembled_cuts_opens_single_input_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M2b + C1: Multi-span detect_exact_assembled_cuts_ms opens -i src ONCE with UTF-8 replace."""
    src = tmp_path / "episode.mp4"
    src.write_bytes(b"mp4")
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"")

    captured_cmd: list[str] = []
    captured_kw: dict[str, Any] = {}

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_cmd.extend(cmd)
        captured_kw.update(kwargs)
        stderr = "[Parsed_showinfo_1] n:0 pts:37 pts_time:1.500 pos:100\n"
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=stderr)

    monkeypatch.setattr(subprocess, "run", _fake_run)
    cuts = detect_exact_assembled_cuts_ms(
        src,
        [(2_000, 3_500), (5_000, 7_000), (9_000, 11_000)],
        fps=25.0,
        include_audio=True,
        ffmpeg=fake_ffmpeg,
    )
    assert cuts == (1_500,)
    assert captured_cmd.count("-i") == 1
    assert captured_cmd[captured_cmd.index("-i") + 1] == str(src)
    fc = captured_cmd[captured_cmd.index("-filter_complex") + 1]
    assert "scale=320:-2,split=3" in fc
    assert "asplit=3" in fc
    assert captured_kw["encoding"] == "utf-8"
    assert captured_kw["errors"] == "replace"


# ---------------------------------------------------------------------------
# 7. broll.py + director.py (C1, C4, M1, M3)
# ---------------------------------------------------------------------------


def test_broll_fail_closed_short_clip_seek_and_atomic_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C1 + C4 + M3: B-roll verifier fails closed, short clips seek <dur, cache writes atomic."""
    broll_dir = tmp_path / "broll_stock"
    broll_dir.mkdir()
    img = broll_dir / "kurdish_market_coffee.jpg"
    img.write_bytes(b"\xff\xd8\xff\xd9")

    cues = (
        VisualCue(
            anchor_word_idx=0,
            duration_ms=2_500,
            layout="broll_pip",
            query_en="kurdish market coffee",
        ),
    )

    # C4a: Gemini verification BRollError propagates (strict fail-stop on backend/transport outage),
    # while clean verification rejection (passed=False) skips the candidate without raising.
    monkeypatch.setattr(
        broll,
        "verify_broll_relevance",
        lambda *_a, **_kw: (_ for _ in ()).throw(BRollError("gemini timeout")),
    )
    with pytest.raises(BRollError, match="gemini timeout"):
        resolve_visual_cues_to_broll(
            cues,
            {0: 5_000},
            duration_ms=15_000,
            cache_dir=tmp_path / "cache1",
            broll_dir=broll_dir,
            enable_web_stock=False,
            enable_ai_images=False,
            verify_with_gemini=True,
            verify_with_local_vision=False,
        )
    monkeypatch.setattr(broll, "verify_broll_relevance", lambda *_a, **_kw: (False, 0.12))
    items_gem_rejected, _ = resolve_visual_cues_to_broll(
        cues,
        {0: 5_000},
        duration_ms=15_000,
        cache_dir=tmp_path / "cache1",
        broll_dir=broll_dir,
        enable_web_stock=False,
        enable_ai_images=False,
        verify_with_gemini=True,
        verify_with_local_vision=False,
    )
    assert items_gem_rejected == ()

    # C4b: Local vision verification BRollError propagates loudly; passed=False skips cleanly.
    monkeypatch.setattr(
        broll,
        "verify_broll_relevance_local",
        lambda *_a, **_kw: (_ for _ in ()).throw(BRollError("local vision down")),
    )
    with pytest.raises(BRollError, match="local vision down"):
        resolve_visual_cues_to_broll(
            cues,
            {0: 5_000},
            duration_ms=15_000,
            cache_dir=tmp_path / "cache2",
            broll_dir=broll_dir,
            enable_web_stock=False,
            enable_ai_images=False,
            verify_with_gemini=False,
            verify_with_local_vision=True,
        )
    monkeypatch.setattr(broll, "verify_broll_relevance_local", lambda *_a, **_kw: (False, 0.25))
    items_loc_rejected, _ = resolve_visual_cues_to_broll(
        cues,
        {0: 5_000},
        duration_ms=15_000,
        cache_dir=tmp_path / "cache2",
        broll_dir=broll_dir,
        enable_web_stock=False,
        enable_ai_images=False,
        verify_with_gemini=False,
        verify_with_local_vision=True,
    )
    assert items_loc_rejected == ()

    # M3a + C1: < 1.0 s clip seeks to dur/2 (< dur) with UTF-8 errors="replace".
    short_clip = tmp_path / "short.mp4"
    short_clip.write_bytes(b"mp4")
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"")
    monkeypatch.setattr(broll, "probe_duration_ms", lambda *_a, **_kw: 400)
    seen_cmd: list[str] = []
    seen_kw: dict[str, Any] = {}

    def _fake_extract(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_cmd.extend(cmd)
        seen_kw.update(kwargs)
        Path(cmd[-1]).write_bytes(b"\xff\xd8\xff\xe0JPEG")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", _fake_extract)
    jpg_bytes = _extract_middle_frame_jpeg(short_clip, ffmpeg=fake_ffmpeg)
    assert jpg_bytes.startswith(b"\xff\xd8")
    seek_val = float(seen_cmd[seen_cmd.index("-ss") + 1])
    assert 0.0 < seek_val < 0.4 and math.isclose(seek_val, 0.2, abs_tol=1e-3)
    assert seen_kw["encoding"] == "utf-8"
    assert seen_kw["errors"] == "replace"

    # M3b: _write_bytes_atomic leaves no corrupt target or temp file when os.replace fails.
    cache_target = tmp_path / "asset.bin"
    monkeypatch.setattr(
        os, "replace", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full"))
    )
    with pytest.raises(OSError, match="disk full"):
        _write_bytes_atomic(cache_target, b"payload")
    assert not cache_target.exists()
    assert list(tmp_path.glob(".asset.bin.*.tmp")) == []


def test_offline_director_critique_clip_uses_0_to_100_scale(tmp_path: Path) -> None:
    """M1: OfflineRestrainedDirector.critique_clip scores on 0..100 (100.0 clean, 82.0 1 issue)."""
    director = OfflineRestrainedDirector()
    words = _make_words(["سڵاو", "کوردستان", "ئەمڕۆ", "باشە."])
    dummy_mp4 = tmp_path / "clip.mp4"
    dummy_mp4.write_bytes(b"mp4")

    clean_script = DirectorScript(clip_id="c-ok", hook_title_ckb="سڵاو کوردستان ئەمڕۆ")
    verdict_ok = director.critique_clip(rendered_mp4=dummy_mp4, script=clean_script, words=words)
    assert verdict_ok.approved is True
    assert verdict_ok.score == 100.0

    bad_hook_script = DirectorScript(clip_id="c-bad", hook_title_ckb="سڵاو")
    verdict_bad = director.critique_clip(
        rendered_mp4=dummy_mp4, script=bad_hook_script, words=words
    )
    assert verdict_bad.approved is False
    assert len(verdict_bad.issues) == 1
    assert verdict_bad.score == 82.0


# ---------------------------------------------------------------------------
# 8. compiler.py + episode.py + delivery_pack.py + __main__.py
# ---------------------------------------------------------------------------


def test_compiler_asd_zero_faces_and_renderer_zero_crops_fail_stop(tmp_path: Path) -> None:
    """C4: Zero faces with ASD enabled raises ActiveSpeakerError; renderer refuses 0 crops."""
    src = _make_solid_mp4(tmp_path / "no_face.mp4", duration_s=1.5)
    tracker = DefaultV8ActiveSpeakerTracker()
    with pytest.raises(ActiveSpeakerError, match="zero faces"):
        tracker.plan_locked_crops(
            source_mp4=src,
            clip_in_ms=0,
            clip_out_ms=1_500,
        )

    ass_path = tmp_path / "subs.ass"
    ass_path.write_text("[Script Info]\n", encoding="utf-8")
    renderer = DefaultV8ClipRenderer(source_width=320, source_height=180)
    with pytest.raises(V8CompileError, match="zero tracked face crops"):
        renderer.render_clip_media(
            source_mp4=src,
            clip_in_ms=0,
            clip_out_ms=1_500,
            script=DirectorScript(clip_id="no-crops", hook_title_ckb="سڵاو کوردستان"),
            words=_make_words(["سڵاو", "کوردستان"]),
            camera_filter="",
            camera_jump_cuts_ms=(),
            subtitles=SubtitleArtifact(engine="libass", ass_path=ass_path, overlay_path=None),
            locked_crops=(),
            output_mp4=tmp_path / "out.mp4",
            config=V8CompileConfig(enable_asd=True, encoder="libx264"),
        )


def test_compiler_normalize_critique_word_repairs_and_cuts_fail_stop(tmp_path: Path) -> None:
    """H1: Pass-2 word repairs re-anchor to effective_words; cuts/cold_open_span_ms fail-stop."""
    effective_words = _make_words(["مۆدەی", "کوردی"])
    prior_repaired = (
        Word("مۆدێل", effective_words[0].start_ms, effective_words[0].end_ms, 0.98),
        effective_words[1],
    )
    script_in = DirectorScript(
        clip_id="h1-repair",
        hook_title_ckb="مۆدێلی کوردی",
        word_repairs=(
            WordRepair(word_index=0, original="مۆدێل", repaired="مۆدێلی", reason="pass2"),
            WordRepair(word_index=1, original="HALLUCINATED", repaired="کوردستان", reason="bogus"),
        ),
    )
    norm = _normalize_critique_word_repairs(
        script_in, effective_words=effective_words, prior_repaired_words=prior_repaired
    )
    assert norm.word_repairs[0].original == "مۆدەی"
    assert norm.word_repairs[0].repaired == "مۆدێلی"
    # Bogus repair original not matching prior_repaired_words is never masked.
    assert norm.word_repairs[1].original == "HALLUCINATED"

    # Real-media compilation rejects unexecuted DirectorScript.cuts and cold_open_span_ms.
    src = _make_solid_mp4(tmp_path / "h1_src.mp4", duration_s=3.0)
    words = _make_words(["کۆمەڵگەی", "کوردی", "ئەمڕۆ", "زۆر", "گرنگە."])
    base_cfg = V8CompileConfig(
        director_backend="offline",
        sub_engine="libass",
        encoder="libx264",
        silence_threshold_ms=0,
        deliverable=False,
        enable_asd=False,
        enable_local_vlm=False,
        enable_critique=False,
    )

    class _StaticDirector:
        def __init__(self, script: DirectorScript) -> None:
            self._script = script

        def direct_clip(self, **_kwargs: Any) -> DirectorScript:
            return self._script

        def critique_clip(self, **_kwargs: Any) -> Any:
            raise AssertionError("critique should not be called")

    cuts_script = DirectorScript(
        clip_id="h1-cuts",
        hook_title_ckb="کۆمەڵگەی کوردی ئەمڕۆ",
        cuts=(CutRegion(start_ms=1_220, end_ms=1_580, kind="filler", reason="filler"),),
    )
    with pytest.raises(V8CompileError, match=r"DirectorScript\.cuts"):
        compile_v8_clip(
            source_mp4=src,
            clip_id="h1-cuts",
            clip_in_ms=0,
            clip_out_ms=3_000,
            words=words,
            out_dir=tmp_path / "out_cuts",
            config=base_cfg,
            director=_StaticDirector(cuts_script),
        )

    co_script = DirectorScript(
        clip_id="h1-co",
        hook_title_ckb="کۆمەڵگەی کوردی ئەمڕۆ",
        cold_open_span_ms=(1_220, 2_400),
    )
    with pytest.raises(V8CompileError, match=r"DirectorScript\.cold_open_span_ms"):
        compile_v8_clip(
            source_mp4=src,
            clip_id="h1-co",
            clip_in_ms=0,
            clip_out_ms=3_000,
            words=words,
            out_dir=tmp_path / "out_co",
            config=base_cfg,
            director=_StaticDirector(co_script),
        )


def test_compiler_select_span_clamp_crop_projection_and_result_fields(tmp_path: Path) -> None:
    """H2 + C2 + H3: max_duration_ms clamp, _project_crops_to_intervals, V8CompileResult fields."""
    words = (
        Word("سڵاو", 100, 500, 0.99),
        Word("کوردستان.", 550, 1_900, 0.99),
    )
    clip_in, clip_out, rebased = select_clip_span_from_sentences(
        words, (0,), pad_before_ms=100, pad_after_ms=300, max_duration_ms=2_000
    )
    assert clip_in == 0
    assert clip_out == 2_000
    assert rebased[-1].end_ms <= 2_000

    with pytest.raises(V8CompileError, match="empty after clamping"):
        select_clip_span_from_sentences(
            (Word("دوا", 5_000, 5_600, 0.99),),
            (0,),
            pad_before_ms=0,
            pad_after_ms=100,
            max_duration_ms=4_000,
        )

    # C2: Project pre-trim crops across two spliced intervals onto 0-based post-trim timeline.
    raw_crops = (
        LockedCropWindow(0, 3_000, 400, 300, 180, active_track_id=1),
        LockedCropWindow(3_000, 8_000, 1_400, 320, 200, active_track_id=2),
    )
    projected = _project_crops_to_intervals(raw_crops, [(1_000, 3_000), (5_000, 7_500)])
    assert len(projected) == 2
    assert (projected[0].start_ms, projected[0].end_ms, projected[0].active_track_id) == (
        0,
        2_000,
        1,
    )
    assert (projected[1].start_ms, projected[1].end_ms, projected[1].active_track_id) == (
        2_000,
        4_500,
        2,
    )

    # H3: V8CompileResult exposes effective_fps and cold_open_end_ms.
    res = V8CompileResult(
        clip_id="r1",
        output_mp4=tmp_path / "r1.mp4",
        script=DirectorScript(clip_id="r1", hook_title_ckb="سڵاو کوردستان"),
        script_path=tmp_path / "r1.json",
        repaired_words=words,
        camera_filter="",
        camera_jump_cuts_ms=(),
        subtitles=SubtitleArtifact(
            engine="libass", ass_path=tmp_path / "r1.ass", overlay_path=None
        ),
        locked_crops=projected,
        critique=None,
        critique_revisions=0,
        director_backend="offline",
        sub_engine="libass",
        effective_fps=30.0,
        cold_open_end_ms=2_000,
    )
    assert res.effective_fps == 30.0
    assert res.cold_open_end_ms == 2_000


def test_delivery_pack_hard_breaks_multi_span_otio_rel_href_and_loudness_fail_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H3 + H6: SRT cold-open hard breaks, multi-span OTIO markers, cross-drive URI, loudness."""
    words = (
        Word("سەرەتا", 200, 900, 0.99),
        Word("تەواو", 950, 1_900, 0.99),
        Word("بەشی", 2_050, 2_800, 0.99),
        Word("دووەم.", 2_850, 3_800, 0.99),
    )
    out_mp4 = tmp_path / "c1.v8.mp4"
    out_mp4.write_bytes(b"mp4-bytes")
    script = DirectorScript(
        clip_id="c1",
        hook_title_ckb="سەرەتا و بەشی دووەم",
        camera_moves=(
            CameraMove(
                start_ms=5_500,
                end_ms=6_500,
                kind="punch_cut",
                scale_start=1.10,
                scale_end=1.10,
                reason="beat",
            ),
        ),
        visual_interrupts=(
            VisualInterrupt(start_ms=6_000, end_ms=7_200, text_ckb="خاڵی دووەم", position="chest"),
        ),
    )
    script_path = tmp_path / "c1.director.json"
    script_path.write_text(script.to_json(indent=2), encoding="utf-8")
    res = V8CompileResult(
        clip_id="c1",
        output_mp4=out_mp4,
        script=script,
        script_path=script_path,
        repaired_words=words,
        camera_filter="",
        camera_jump_cuts_ms=(),
        subtitles=SubtitleArtifact(
            engine="libass", ass_path=tmp_path / "c1.v8.ass", overlay_path=None
        ),
        locked_crops=(),
        critique=None,
        critique_revisions=0,
        director_backend="offline",
        sub_engine="libass",
        effective_fps=25.0,
        cold_open_end_ms=2_000,
    )

    # 1. _sentences_for_v8_srt forwards cold_open_end_ms -> hard_breaks_ms (no straddling 2000ms).
    srt_sents = _sentences_for_v8_srt(res, None, 4_000, cold_open_end_ms=2_000)
    assert srt_sents
    for sent in srt_sents:
        assert not (sent.start_ms < 2_000 < sent.end_ms)

    # 2. Multi-span OTIO attaches markers to the enclosing video_items[i] with relative frames.
    otio = build_v8_otio_timeline(
        res,
        source_mp4=tmp_path / "src.mp4",
        clip_in_ms=0,
        clip_out_ms=14_000,
        fps=25.0,
        media_id="ep",
        hook_title_ckb=script.hook_title_ckb,
        duration_ms=8_000,
        retained_intervals_ms=((0, 4_000), (10_000, 14_000)),
    )
    video_items = otio["tracks"]["children"][0]["children"]
    assert len(video_items) == 2
    span0_names = [m["name"] for m in video_items[0]["markers"]]
    span1_markers = video_items[1]["markers"]
    assert any("Hook" in n for n in span0_names)
    assert not any("Camera:" in n for n in span0_names)
    cam_m = next(m for m in span1_markers if m["name"].startswith("Camera:"))
    # OTIO Clip.markers use source_range coordinates: span1 starts at 10_000 ms (250 frames) +
    # 1500 ms relative (38 frames) = 288 frames at 25 fps.
    span1_in_frame = video_items[1]["source_range"]["start_time"]["value"]
    span1_dur_frame = video_items[1]["source_range"]["duration"]["value"]
    assert cam_m["marked_range"]["start_time"]["value"] == span1_in_frame + round(1.5 * 25.0)
    assert (
        span1_in_frame
        <= cam_m["marked_range"]["start_time"]["value"]
        < (span1_in_frame + span1_dur_frame)
    )
    assert any(m["name"].startswith("Callout") for m in span1_markers)

    # 3. _rel_href falls back to file:// URI on cross-drive ValueError.
    target = tmp_path / "file.mp4"
    monkeypatch.setattr(
        os.path, "relpath", lambda *_a, **_kw: (_ for _ in ()).throw(ValueError("different drives"))
    )
    href = _rel_href(tmp_path, target)
    assert href == target.resolve().as_uri()

    # 4. write_client_delivery_pack propagates loudness RenderError as DeliveryPackError.
    import hawedit.render as render_mod

    monkeypatch.setattr(
        delivery_pack,
        "extract_v8_cover_png",
        lambda _mp4, out_png, **_kw: (out_png.write_bytes(b"\x89PNG\r\n\x1a\n"), out_png)[1],
    )
    monkeypatch.setattr(
        render_mod,
        "measure_audio_loudness",
        lambda *_a, **_kw: (_ for _ in ()).throw(RenderError("ebur128 failed")),
    )
    with pytest.raises(DeliveryPackError, match="Loudness/true-peak verification failed"):
        write_client_delivery_pack(
            res,
            source_mp4=tmp_path / "src.mp4",
            clip_in_ms=0,
            clip_out_ms=4_000,
        )


def test_compiler_overlay_cleanup_on_error_and_single_clip_no_local_vlm_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H4 + CLI: compile_v8_clip unlinks .v8.overlay.mov on failure; --no-local-vlm parses."""
    # CLI flag verification.
    parser = build_parser()
    ns_default = parser.parse_args(
        ["ep.mp4", "--transcript", "t.json", "--sentences", "0", "--out-dir", "out"]
    )
    assert ns_default.no_local_vlm is False
    ns_disabled = parser.parse_args(
        [
            "ep.mp4",
            "--transcript",
            "t.json",
            "--sentences",
            "0",
            "--out-dir",
            "out",
            "--no-local-vlm",
        ]
    )
    assert ns_disabled.no_local_vlm is True

    # Real-media compile_v8_clip unlinks .v8.overlay.mov when render_clip_media raises.
    src = _make_solid_mp4(tmp_path / "ov_src.mp4", duration_s=2.5)
    words = _make_words(["کۆمەڵگەی", "کوردی", "گرنگە", "زۆر."])
    out_dir = tmp_path / "out_ov"

    def _fail_render(self: Any, **kwargs: Any) -> Path:
        _ = (self, kwargs)
        raise V8CompileError("simulated render crash after overlay")

    monkeypatch.setattr(DefaultV8ClipRenderer, "render_clip_media", _fail_render)
    with pytest.raises(V8CompileError, match="simulated render crash after overlay"):
        compile_v8_clip(
            source_mp4=src,
            clip_id="ov-boom",
            clip_in_ms=0,
            clip_out_ms=2_500,
            words=words,
            out_dir=out_dir,
            config=V8CompileConfig(
                director_backend="offline",
                sub_engine="skia",
                fps=10.0,
                encoder="libx264",
                silence_threshold_ms=0,
                deliverable=False,
                enable_asd=False,
                enable_local_vlm=False,
                enable_critique=False,
                keep_overlay=True,
            ),
        )
    assert not (out_dir / "ov-boom.v8.overlay.mov").exists()
    assert list(out_dir.glob("*.tmp.mov")) == []


# ---------------------------------------------------------------------------
# 9. Wave 4 Round-2 Adversarial Review & Live E2E Regression Tests
# ---------------------------------------------------------------------------


def test_asd_detect_exact_assembled_cuts_real_ffmpeg_zero_cut_and_stderr_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CRITICAL #1: Real-FFmpeg 0-cut assembled clip with audio returns () and keeps tail stderr."""
    src = _make_solid_mp4(tmp_path / "zero_cut.mp4", duration_s=3.0)
    # Single-span and multi-span assembled runs on a constant-color clip with include_audio=True
    # must exit 0 and return () under FFmpeg 8 (sinking [ac] via anullsink).
    assert detect_exact_assembled_cuts_ms(src, [(200, 2_600)], fps=25.0, include_audio=True) == ()
    assert (
        detect_exact_assembled_cuts_ms(
            src, [(200, 1_300), (1_700, 2_700)], fps=25.0, include_audio=True
        )
        == ()
    )

    # Error diagnostic preserves stderr[-400:] rather than banner head [:400].
    banner_head = "Input #0, mov,mp4 metadata " + ("x" * 500)
    tail_error = "REAL_FFMPEG_TAIL_FAILURE_SENTINEL"
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr=f"{banner_head}\n{tail_error}"
        ),
    )
    with pytest.raises(ActiveSpeakerError) as exc_info:
        detect_exact_assembled_cuts_ms(src, [(200, 1_300)], fps=25.0, include_audio=True)
    assert tail_error in str(exc_info.value)
    assert "Input #0" not in str(exc_info.value)


def test_single_clip_cli_clamps_tail_padding_and_maps_ingest_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HIGH #2 (CLI): Single-clip main() clamps tail pad to source duration; IngestError -> 2."""
    src = _make_solid_mp4(tmp_path / "tail_2s.mp4", duration_s=2.0)
    # Final word ends at 1950 ms so default +150 ms pad would exceed 2000 ms without clamping.
    words = (
        Word("کۆمەڵگەی", 200, 700, 0.99),
        Word("کوردی", 750, 1_300, 0.99),
        Word("گرنگە.", 1_350, 1_950, 0.99),
    )
    transcript_json = tmp_path / "transcript.json"
    transcript_json.write_text(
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
    out_dir = tmp_path / "out_clamped"
    rc = v8_cli_main(
        [
            str(src),
            "--transcript",
            str(transcript_json),
            "--sentences",
            "0-0",
            "--out-dir",
            str(out_dir),
            "--director",
            "offline",
            "--sub-engine",
            "libass",
            "--encoder",
            "libx264",
            "--silence-threshold-ms",
            "0",
            "--no-asd",
            "--no-local-vlm",
            "--no-critique",
        ]
    )
    assert rc == 0
    assert (out_dir / "tail_2s-s0-0.v8.mp4").is_file()

    # IngestError raised during duration probe must map cleanly to CLI exit code 2.
    monkeypatch.setattr(
        v8_main_mod,
        "probe_duration_ms",
        lambda *_a, **_kw: (_ for _ in ()).throw(IngestError("corrupt moov atom")),
    )
    rc_err = v8_cli_main(
        [
            str(src),
            "--transcript",
            str(transcript_json),
            "--sentences",
            "0-0",
            "--out-dir",
            str(tmp_path / "out_err"),
            "--director",
            "offline",
            "--no-asd",
            "--no-local-vlm",
        ]
    )
    assert rc_err == 2


def test_legacy_episode_clamps_clip_words_and_selected_sentences_to_source_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HIGH #2 (episode): Legacy compile_v8_episode clamps clip_words & source_sentences."""
    src = _make_solid_mp4(tmp_path / "ep_2s.mp4", duration_s=2.0)
    # Final word ends slightly past the 2000 ms container duration (2080 ms).
    words = (
        Word("سەرەتا", 200, 800, 0.99),
        Word("کوردی", 850, 1_400, 0.99),
        Word("کۆتایی.", 1_450, 2_080, 0.99),
    )
    transcript_json = tmp_path / "ep_transcript.json"
    transcript_json.write_text(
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

    captured: dict[str, Any] = {}

    def _spy_compile_v8_clip(**kwargs: Any) -> V8CompileResult:
        captured.update(kwargs)
        out_dir = Path(kwargs["out_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        cid = str(kwargs["clip_id"])
        mp4 = out_dir / f"{cid}.v8.mp4"
        mp4.write_bytes(b"fake-mp4")
        ass = out_dir / f"{cid}.v8.ass"
        ass.write_text("[Script Info]\n", encoding="utf-8")
        script = DirectorScript(clip_id=cid, hook_title_ckb="سەرەتا و کۆتایی")
        sp = out_dir / f"{cid}.director.json"
        sp.write_text(script.to_json(indent=2), encoding="utf-8")
        return V8CompileResult(
            clip_id=cid,
            output_mp4=mp4,
            script=script,
            script_path=sp,
            repaired_words=tuple(kwargs["words"]),
            camera_filter="",
            camera_jump_cuts_ms=(),
            subtitles=SubtitleArtifact(engine="libass", ass_path=ass, overlay_path=None),
            locked_crops=(),
            critique=None,
            critique_revisions=0,
            director_backend="offline",
            sub_engine="libass",
            effective_fps=25.0,
        )

    # Monkeypatch episode.compile_v8_clip (clip_compiler=None) so legacy_source_ms is probed.
    monkeypatch.setattr(episode, "compile_v8_clip", _spy_compile_v8_clip)

    def _fake_cover(_mp4: Path, dst: Path, _at: float) -> Path:
        dst.write_bytes(b"\x89PNG\r\n\x1a\n")
        return dst

    out_dir = tmp_path / "ep_out"
    res = compile_v8_episode(
        src,
        out_dir,
        transcript_path=transcript_json,
        sentence_ranges=[(0,)],
        config=V8EpisodeConfig(
            director="offline",
            story_mode="legacy",
            max_clips=1,
            enable_asd=False,
            enable_local_vlm=False,
        ),
        cover_extractor=_fake_cover,
    )
    assert len(res.clips) == 1
    clip_in = int(captured["clip_in_ms"])
    clip_out = int(captured["clip_out_ms"])
    assert clip_out == 2_000
    rebased_words: tuple[Word, ...] = tuple(captured["words"])
    assert rebased_words and max(w.end_ms for w in rebased_words) <= (clip_out - clip_in)
    src_sents: tuple[Sentence, ...] = tuple(captured["source_sentences"])
    assert src_sents
    for sent in src_sents:
        for w in sent.words:
            assert clip_in <= w.start_ms < w.end_ms <= clip_out


def test_semantic_episode_quarantines_active_speaker_error_but_propagates_visual_aware_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HIGH #3: Semantic quarantine catches ActiveSpeakerError while VisualAwareError is fatal."""
    src = _make_solid_mp4(tmp_path / "sem_ep.mp4", duration_s=3.0)
    words = _make_words(
        ["ئەمە", "چیرۆکی", "یەکەمە", "بەڕاستی.", "ئەمە", "چیرۆکی", "دووەمە", "تەواو."],
        start_ms=100,
        step_ms=300,
    )
    transcript_json = tmp_path / "sem_transcript.json"
    transcript_json.write_text(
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

    monkeypatch.setattr(episode, "refine_story_pruning", lambda _w, rec, **_kw: rec)
    monkeypatch.setattr(
        episode,
        "verify_story_meaning_preservation",
        lambda _w, rec, **_kw: (rec, types.SimpleNamespace(restored_drop_indices=())),
    )

    recipes = (
        MultiCutStoryRecipe(
            story_id="cand-zero-face",
            hook_title_ckb="چیرۆکی یەکەم بەڕاستی",
            keep_spans=(WordSpan(0, 3, "hook"),),
            drop_ranges=(),
            visual_cues=(),
            viral_score=0.95,
            rationale_ckb="c1",
        ),
        MultiCutStoryRecipe(
            story_id="cand-good",
            hook_title_ckb="چیرۆکی دووەم تەواو",
            keep_spans=(WordSpan(4, 7, "hook"),),
            drop_ranges=(),
            visual_cues=(),
            viral_score=0.90,
            rationale_ckb="c2",
        ),
    )

    def _fake_cover(_mp4: Path, dst: Path, _at: float) -> Path:
        dst.write_bytes(b"\x89PNG\r\n\x1a\n")
        return dst

    # 1. ActiveSpeakerError on candidate 1 -> quarantined, candidate 2 promoted cleanly.
    attempts: list[str] = []

    def _compiler_asd_then_ok(**kwargs: Any) -> V8CompileResult:
        attempts.append(str(kwargs["semantic_hook_title_ckb"]))
        if len(attempts) == 1:
            raise ActiveSpeakerError("zero faces in candidate 1 slide")
        out_dir = Path(kwargs["out_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        cid = str(kwargs["clip_id"])
        mp4 = out_dir / f"{cid}.v8.mp4"
        mp4.write_bytes(b"mp4")
        ass = out_dir / f"{cid}.v8.ass"
        ass.write_text("[Script Info]\n", encoding="utf-8")
        script = DirectorScript(clip_id=cid, hook_title_ckb=str(kwargs["semantic_hook_title_ckb"]))
        sp = out_dir / f"{cid}.director.json"
        sp.write_text(script.to_json(indent=2), encoding="utf-8")
        return V8CompileResult(
            clip_id=cid,
            output_mp4=mp4,
            script=script,
            script_path=sp,
            repaired_words=tuple(kwargs["words"]),
            camera_filter="",
            camera_jump_cuts_ms=(),
            subtitles=SubtitleArtifact(engine="libass", ass_path=ass, overlay_path=None),
            locked_crops=(),
            critique=None,
            critique_revisions=0,
            director_backend="local-omni",
            sub_engine="libass",
            effective_fps=25.0,
        )

    out_q = tmp_path / "sem_out_q"
    ep_res = compile_v8_episode(
        src,
        out_q,
        transcript_path=transcript_json,
        story_recipes=recipes,
        config=V8EpisodeConfig(
            director="local-omni",
            story_mode="semantic-multicut",
            max_clips=1,
            overgenerate_candidates=True,
            cold_open=False,
        ),
        clip_compiler=_compiler_asd_then_ok,
        cover_extractor=_fake_cover,
    )
    assert len(ep_res.clips) == 1
    assert len(ep_res.quarantined) == 1
    assert len(attempts) == 2
    q_files = list((out_q / "quarantine").glob("*.quarantine.json"))
    assert len(q_files) == 1
    q_doc = json.loads(q_files[0].read_text(encoding="utf-8"))
    assert "zero faces in candidate 1 slide" in q_doc["error"]

    # 2. VisualAwareError is episode-fatal and MUST NOT be quarantined.
    def _compiler_vlm_fatal(**_kwargs: Any) -> V8CompileResult:
        raise VisualAwareError("VRAM below 9000 MiB")

    with pytest.raises(VisualAwareError, match="VRAM below 9000 MiB"):
        compile_v8_episode(
            src,
            tmp_path / "sem_out_vlm_fatal",
            transcript_path=transcript_json,
            story_recipes=recipes,
            config=V8EpisodeConfig(
                director="local-omni",
                story_mode="semantic-multicut",
                max_clips=1,
                overgenerate_candidates=True,
                cold_open=False,
            ),
            clip_compiler=_compiler_vlm_fatal,
            cover_extractor=_fake_cover,
        )


def test_episode_parser_format_help_renders_calibration_percent_cleanly() -> None:
    """LIVE BUG #94: build_episode_parser().format_help() renders ±15% with zero Action dict."""
    help_text = build_episode_parser().format_help()
    assert "±15%" in help_text
    assert "{'option_strings'" not in help_text


def test_wire_token_edge_cases_skia_libass_and_hyperframes() -> None:
    """MEDIUM #4: '50% | ;;', bare ';;', and 1-item LIST:/VS: never crash or leak raw tokens."""
    # Skia & libass edge cases.
    parsed_50 = _parse_visual_interrupt_card("50% | ;;")
    assert parsed_50.kind == "plain"
    assert parsed_50.hero is None
    assert parsed_50.body_lines == ("50%",)

    shaper = _SkiaHarfBuzzShaper(_VAZIRMATN_TTF)
    preset = get_client_style_preset("viral_gold")
    lay_50 = shaper.layout_visual_interrupt(
        3_000,
        5_000,
        "50% | ;;",
        "chest",
        width=1080,
        height=1920,
        y_center_px=1380,
        preset=preset,
    )
    assert len(lay_50.lines) == 1

    parsed_bare = _parse_visual_interrupt_card(";;")
    assert parsed_bare.body_lines == ()
    with pytest.raises(ValueError, match="no renderable content"):
        shaper.layout_visual_interrupt(
            3_000,
            5_000,
            ";;",
            "chest",
            width=1080,
            height=1920,
            y_center_px=1380,
            preset=preset,
        )

    words = _make_words(["کۆمەڵگەی", "کوردی", "گرنگە", "زۆر"])
    chunks = pace_viral_captions(words, duration_ms=8_000)
    ass_doc = build_viral_tiktok_ass(
        chunks,
        clip_duration_ms=8_000,
        visual_interrupts=((3_000, 4_500, "50% | ;;", "chest"), (5_000, 6_500, ";;", "top")),
    )
    assert ";;" not in ass_doc
    assert "50%" in ass_doc

    # HyperFrames _parse_stat_card and overlay payload edge cases.
    hf_list_1 = hyperframes_subs._parse_stat_card("LIST:تواناکان | یەکەم")
    assert hf_list_1["card_kind"] == "checklist"
    assert hf_list_1["hero"] == "تواناکان"
    assert hf_list_1["items"] == ["یەکەم"]
    assert "LIST:" not in json.dumps(hf_list_1, ensure_ascii=False)

    hf_vs_1 = hyperframes_subs._parse_stat_card("VS:بەراورد | یەکەم")
    assert hf_vs_1["card_kind"] == "vs"
    assert hf_vs_1["hero"] == "بەراورد"
    assert hf_vs_1["items"] == ["یەکەم"]
    assert "VS:" not in json.dumps(hf_vs_1, ensure_ascii=False)

    for stray in ("یەکەم ;; دووەم", "50% | یەکەم ;; دووەم"):
        parsed_stray = hyperframes_subs._parse_stat_card(stray)
        assert ";;" not in json.dumps(parsed_stray, ensure_ascii=False)

    hf_bare = hyperframes_subs._parse_stat_card(";;")
    assert not hf_bare["hero"] and not hf_bare["label"] and not hf_bare["items"]

    hf_payload = hyperframes_subs._build_overlay_payload(
        chunks,
        duration_ms=8_000,
        hook_title_ckb=None,
        visual_interrupts=(
            (3_000, 4_500, "LIST:تواناکان | یەکەم", "chest"),
            (4_800, 6_000, "VS:بەراورد | یەکەم", "chest"),
            (6_200, 7_500, ";;", "top"),
        ),
        style=preset,
        speaker_bio=None,
        end_card=None,
        fps=25.0,
        width=1080,
        height=1920,
        y_center_px=1380,
        hook_y_top_px=160.0,
        split_screen_windows_ms=(),
        cold_open_end_ms=None,
    )
    # Bare ";;" interrupt is skipped completely (only 2 rendered interrupts).
    assert len(hf_payload["interrupts"]) == 2
    for item in hf_payload["interrupts"]:
        for rendered_val in (item["hero"], item["label"], *item["items"]):
            assert "LIST:" not in rendered_val
            assert "VS:" not in rendered_val
            assert ";;" not in rendered_val
    hf_html = hyperframes_subs.build_hyperframes_overlay_html(
        chunks,
        duration_ms=8_000,
        font_filename=_VAZIRMATN_TTF.name,
        gsap_filename="gsap.min.js",
        visual_interrupts=((6_200, 7_500, ";;", "top"),),
    )
    assert ";;" not in hf_html


def test_noto_standalone_decorative_tokens_and_libass_omits_bullet() -> None:
    """MEDIUM #5: Standalone decorative marks under Noto return empty _ShapedWord; ASS drops •."""
    noto = _SkiaHarfBuzzShaper(_NOTO_NASKH_TTF)
    for sym in ("—", "–", "-", "•", "✓", "✔"):
        shaped = noto.shape_token(sym, 48.0, base_rtl=True)
        assert shaped.blob is None
        assert shaped.advance_px == 0.0

    # Drawing a caption chunk containing a standalone em-dash under Noto succeeds cleanly.
    dash_words = _make_words(["کوردستان", "—", "هەولێر"])
    dash_chunks = pace_viral_captions(dash_words, duration_ms=3_000)
    layout = noto.layout_chunk(dash_chunks[0], width=1080, y_center_px=1380)
    surface = noto.skia.Surface.MakeRaster(
        noto.skia.ImageInfo.Make(
            1080,
            1920,
            noto.skia.ColorType.kRGBA_8888_ColorType,
            noto.skia.AlphaType.kPremul_AlphaType,
        )
    )
    assert surface is not None
    _draw_caption_chunk(
        noto.skia,
        surface.getCanvas(),
        layout,
        float(dash_chunks[0].start_ms + 80),
        get_client_style_preset("viral_gold"),
    )

    # Non-decorative uncovered glyphs still fail-stop strictly.
    with pytest.raises(TikTokSubtitleError, match=r"\.notdef"):
        noto.shape_token("𓀀", 48.0, base_rtl=True)

    # build_viral_tiktok_ass omits '• ' when font_name == 'Noto Naskh Arabic'.
    ass_noto = build_viral_tiktok_ass(
        dash_chunks,
        clip_duration_ms=6_000,
        font_name="Noto Naskh Arabic",
        visual_interrupts=((3_000, 5_000, "LIST:تواناکان | کاری خێرا ;; داهاتی زیاتر", "chest"),),
    )
    assert "•" not in ass_noto
    assert "کاری خێرا" in ass_noto and "داهاتی زیاتر" in ass_noto

    ass_vazir = build_viral_tiktok_ass(
        dash_chunks,
        clip_duration_ms=6_000,
        font_name="Vazirmatn",
        visual_interrupts=((3_000, 5_000, "LIST:تواناکان | کاری خێرا ;; داهاتی زیاتر", "chest"),),
    )
    assert "• کاری خێرا" in ass_vazir


def test_editorial_polish_strips_wire_delimiters_from_card_fields() -> None:
    """LOW: Stray '|' and ';;' in LLM-returned card fields are stripped before wire encoding."""
    assert _clean_single_line("توانا | یەکەم ;; دووەم", strip_wire_delims=True) == (
        "توانا یەکەم دووەم"
    )

    words = _make_words(
        [
            "سیستەمی",
            "زیرەکی",
            "دەستکرد",
            "ئابووری",
            "کوردستان",
            "بە",
            "خێرایی",
            "دەگۆڕێت",
            "لە",
            "داهاتوودا.",
        ]
    )
    payload = {
        "hook_title_ckb": "زیرەکی دەستکرد ئابووری کوردستان دەگۆڕێت",
        "word_repairs": [],
        "insight_cards": [
            {
                "anchor_word_idx": 4,
                "card_type": "checklist",
                "kicker_ckb": "توانا | گرنگ ;;",
                "headline_ckb": "کاری خێرا | پاک ;;",
                "stat_hero": "",
                "bullets_ckb": ["کاری | خێرا", "داهاتی ;; زیاتر"],
            }
        ],
        "visual_cues": [],
    }
    res = polish_clip_editorial_ckb(
        words,
        duration_ms=12_000,
        backend="local-omni",
        model_id="qwen-test",
        base_url="http://127.0.0.1:9999/v1",
        transport=lambda _u, _b, _h: (
            200,
            json.dumps({"choices": [{"message": {"content": json.dumps(payload)}}]}).encode(
                "utf-8"
            ),
        ),
    )
    assert res.insight_interrupts
    encoded = res.insight_interrupts[0].text_ckb
    # Wire format is "LIST:<kicker> | <b1> ;; <b2>": exactly 1 '|' and 1 ';;', none inside fields.
    assert encoded.startswith("LIST:")
    assert encoded.count("|") == 1
    assert encoded.count(";;") == 1
    parsed = _parse_visual_interrupt_card(encoded)
    assert parsed.hero is not None and "|" not in parsed.hero and ";;" not in parsed.hero
    assert all("|" not in line and ";;" not in line for line in parsed.body_lines)
