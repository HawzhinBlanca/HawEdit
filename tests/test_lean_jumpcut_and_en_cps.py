"""Focused regression tests for lean pre-render shot-cut stability and fast-speech EN CPS relief."""

from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hawedit.transcripts import Word
from hawedit.v8 import compiler as comp_mod
from hawedit.v8 import post_compile as pc_mod
from hawedit.v8.compiler import LockedCropWindow
from hawedit.v8.tiktok_subs import ViralCaptionChunk, pace_viral_captions


def _p95_cps(chunks: tuple[ViralCaptionChunk, ...]) -> float:
    vals = sorted(
        len(" ".join(c.text.replace("\u200e", "").replace("\u200f", "").split()))
        / ((c.end_ms - c.start_ms) / 1000.0)
        for c in chunks
        if c.end_ms > c.start_ms
    )
    assert vals
    pos = 0.95 * (len(vals) - 1)
    lo = int(math.floor(pos))
    hi = min(len(vals) - 1, lo + 1)
    return round(vals[lo] + (pos - lo) * (vals[hi] - vals[lo]), 2)


def test_grill_rendered_v8_video_uses_shot_cuts_for_crop_stability_not_audio_seams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Native studio camera cuts suppress false jitter while true intra-shot jumps register."""
    mp4 = tmp_path / "r06.v8.mp4"
    mp4.write_bytes(b"fake-mp4")

    monkeypatch.setattr(comp_mod, "_resolve_ffmpeg", lambda _ff: Path("ffmpeg"))
    monkeypatch.setattr(comp_mod, "probe_duration_ms", lambda _p, _b: 40_000)
    monkeypatch.setattr(comp_mod, "frame_rate", lambda _p, _b: 25.0)

    gray_frame = bytes([100]) * (comp_mod._GRILL_SCAN_W * comp_mod._GRILL_SCAN_H)
    audio_stderr = (
        "[Parsed_astats_2] Flat factor: 0.000000\n"
        "[Parsed_astats_2] Peak level dB: -2.0\n"
        '"input_i" : "-14.0",\n'
        '"input_lra" : "4.2",\n'
    )
    seam_calls: list[tuple[int, ...]] = []

    def _fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        if "rawvideo" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=gray_frame * 4, stderr=b"")
        return subprocess.CompletedProcess(
            cmd, 0, stdout=b"\x00\x00" * 48_000, stderr=audio_stderr.encode("utf-8")
        )

    def _spy_seam(_pcm: Any, _sr: int, cuts_ms: Any) -> tuple[float, tuple[str, ...]]:
        seam_calls.append(tuple(int(x) for x in cuts_ms))
        return 0.0, ()

    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr(comp_mod, "measure_audio_seam_clicks_db", _spy_seam)

    # Mirrors real R8-v4 r06: native studio cut at 36680 ms between two track_14 closeup crops.
    crops = (
        LockedCropWindow(
            start_ms=35_640,
            end_ms=36_680,
            focus_x_px=1572,
            face_center_y_px=729,
            face_height_px=635,
            active_track_id=14,
        ),
        LockedCropWindow(
            start_ms=36_680,
            end_ms=38_566,
            focus_x_px=1464,
            face_center_y_px=638,
            face_height_px=608,
            active_track_id=14,
        ),
    )

    rep_with_shot_cut = comp_mod.grill_rendered_v8_video(
        mp4,
        cut_times_ms=(35_593,),
        shot_cuts_ms=(35_640, 36_680, 38_566),
        locked_crops=crops,
        source_height=2160,
    )
    assert rep_with_shot_cut.crop_jitter_px_rms == 0.0
    # Audio seam clicks stay strictly scoped to cut_times_ms (audio seams), never camera cuts.
    assert seam_calls[-1] == (35_593,)

    # Genuine intra-shot crop jump with NO pre-render shot cut within <= 80 ms STILL reports jitter.
    rep_without_shot_cut = comp_mod.grill_rendered_v8_video(
        mp4,
        cut_times_ms=(35_593,),
        shot_cuts_ms=(35_640, 38_566),
        locked_crops=crops,
        source_height=2160,
    )
    assert rep_without_shot_cut.crop_jitter_px_rms is not None
    assert rep_without_shot_cut.crop_jitter_px_rms > 140.0


def test_remux_forwards_camera_shot_cuts_to_grill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """remux_v8_clip_subtitles reads camera_shot_cuts_ms from words.json and passes shot_cuts_ms."""
    mp4 = tmp_path / "clip01.v8.mp4"
    clean = tmp_path / "clip01.v8.clean.mp4"
    mp4.write_bytes(b"mp4")
    clean.write_bytes(b"clean")
    (tmp_path / "clip01.director.json").write_text(
        json.dumps(
            {
                "clip_id": "clip01",
                "hook_title_ckb": "Old Hook",
                "word_repairs": [],
                "camera_moves": [],
                "visual_interrupts": [],
            }
        ),
        encoding="utf-8",
    )
    words_json = tmp_path / "clip01.words.json"
    words_json.write_text(
        json.dumps(
            {
                "clip_id": "clip01",
                "duration_ms": 4000,
                "width": 1080,
                "height": 1920,
                "fps": 25.0,
                "source_height": 2160,
                "sub_engine": "skia",
                "seam_cuts_ms": [2000],
                "camera_shot_cuts_ms": [2000, 3000],
                "clean_base_mp4": clean.name,
                "words": [{"w": "hello", "start_ms": 100, "end_ms": 600, "conf": 0.99}],
            }
        ),
        encoding="utf-8",
    )

    seen_shot_cuts: list[tuple[int, ...]] = []

    class _FakeSub:
        def __init__(self, ass: Path) -> None:
            self.ass_path = ass
            self.overlay_path = ass.with_suffix(".mov")
            self.overlay_path.write_bytes(b"ov")
            self.chunks: tuple[ViralCaptionChunk, ...] = ()

    class _FakeSubRenderer:
        def __init__(self, **_kw: Any) -> None:
            pass

        def render_subtitles(self, *_a: Any, **_kw: Any) -> Any:
            p = tmp_path / "s.ass"
            p.write_text("[Script Info]\n", encoding="utf-8")
            return _FakeSub(p)

    import hawedit.v8.delivery_pack as dp_mod

    monkeypatch.setattr(
        dp_mod,
        "extract_v8_cover_png",
        lambda _mp4, out_png, **_kw: (out_png.write_bytes(b"\x89PNG\r\n\x1a\n"), out_png)[1],
    )

    def _fake_social(staged_mp4: Path, *_a: Any, **_kw: Any) -> Path:
        z = staged_mp4.with_suffix(".social.zip")
        z.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
        return z

    monkeypatch.setattr(dp_mod, "write_social_handoff", _fake_social)
    monkeypatch.setattr(
        comp_mod,
        "composite_subtitle_overlay_onto_clean_base",
        lambda _clean, _ov, out_mp4, **_kw: (out_mp4.write_bytes(b"new-mp4"), out_mp4)[1],
    )

    def _fake_grill(_p: Path, **kw: Any) -> comp_mod.VideoGrillReport:
        seen_shot_cuts.append(tuple(kw.get("shot_cuts_ms", ())))
        return comp_mod.VideoGrillReport(
            mp4_path=mp4,
            duration_ms=4000,
            fps=25.0,
            frame_count=100,
            cut_times_s=(),
            double_cuts=(),
            trailing_cuts=(),
            long_silences=(),
            audio_flat_factor=0.0,
            passed=True,
            defects=(),
            crop_jitter_px_rms=0.0,
        )

    monkeypatch.setattr(comp_mod, "grill_rendered_v8_video", _fake_grill)
    monkeypatch.setattr(pc_mod, "_c", lambda: comp_mod)

    res = pc_mod.remux_v8_clip_subtitles(
        mp4,
        (),
        hook_title_ckb="New Hook",
        enable_grill=True,
        subtitle_renderer=_FakeSubRenderer(),
    )
    assert res.grill_passed is True
    assert seen_shot_cuts == [(2000, 3000)]


def test_pace_viral_captions_fast_english_cps_relief_and_break_safety() -> None:
    """Rapid English bursts (>26.5 CPS) borrow donor slack and open silence safely."""
    # Mirrors real EN-R2 r06-mc fast clause followed by open silence after 'flash floods.'
    words = (
        Word("So", 14_640, 14_720, 0.99),
        Word("some", 14_720, 14_860, 0.99),
        Word("of", 14_860, 14_960, 0.99),
        Word("the", 14_960, 15_040, 0.99),
        Word("things", 15_040, 15_200, 0.99),
        Word("we're", 15_200, 15_380, 0.99),
        Word("most", 15_380, 15_740, 0.99),
        Word("worried", 15_740, 16_000, 0.99),
        Word("about,", 16_000, 16_240, 0.99),
        Word("are", 16_240, 16_241, 0.99),
        Word("flash", 16_241, 16_600, 0.99),
        Word("floods.", 16_600, 16_900, 0.99),
        Word("Those", 17_360, 17_520, 0.99),
        Word("ones", 17_520, 17_700, 0.99),
        Word("that", 17_700, 17_880, 0.99),
        Word("are", 17_880, 17_960, 0.99),
        Word("really", 17_960, 18_260, 0.99),
        Word("difficult", 18_260, 18_700, 0.99),
    )
    hard_breaks = (18_000,)
    chunks = pace_viral_captions(
        words,
        duration_ms=19_200,
        hard_breaks_ms=hard_breaks,
        soft_breaks_ms=hard_breaks,
    )
    # Exact token parity (Invariant #1) and monotonic non-overlapping bounds.
    assert [w.text for c in chunks for w in c.words] == [w.w for w in words]
    for idx, ch in enumerate(chunks):
        assert ch.start_ms < ch.end_ms
        if idx > 0:
            assert chunks[idx - 1].end_ms <= ch.start_ms
        # Never straddle the 18_000 ms hard break.
        assert not (ch.start_ms < 18_000 < ch.end_ms)
        for cw in ch.words:
            assert ch.start_ms <= cw.start_ms < cw.end_ms <= ch.end_ms
    # Rapid burst stays comfortably below the 27.0 CPS monitor cap.
    assert _p95_cps(chunks) <= 26.5


def test_pace_viral_captions_preserves_normal_kurdish_pacing_untouched() -> None:
    """Kurdish cues already <= 26.5 CPS keep exact timing and proclitic grouping intact."""
    words = (
        Word("ئەم", 0, 260, 0.99),
        Word("بابەتە", 260, 720, 0.99),
        Word("لە", 740, 960, 0.99),
        Word("داهاتوودا", 960, 1600, 0.99),
        Word("گرنگە.", 1620, 2200, 0.99),
    )
    chunks = pace_viral_captions(words, duration_ms=2500)
    assert [w.text for c in chunks for w in c.words] == [w.w for w in words]
    assert all(c.words[-1].text.strip() not in {"لە", "ئەم"} for c in chunks[:-1])
    assert _p95_cps(chunks) <= 25.0


def test_remux_preserves_language_hashtags_and_soft_breaks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """English remux writes English social hashtags (never Kurdish) and forwards soft_breaks_ms."""
    import hawedit.v8.delivery_pack as dp_mod

    mp4 = tmp_path / "en01.v8.mp4"
    clean = tmp_path / "en01.v8.clean.mp4"
    mp4.write_bytes(b"mp4")
    clean.write_bytes(b"clean")
    (tmp_path / "en01.director.json").write_text(
        json.dumps(
            {
                "clip_id": "en01",
                "hook_title_ckb": "Climate Reality",
                "word_repairs": [],
                "camera_moves": [],
                "visual_interrupts": [],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "en01.words.json").write_text(
        json.dumps(
            {
                "clip_id": "en01",
                "language": "en",
                "duration_ms": 4000,
                "width": 1080,
                "height": 1920,
                "fps": 25.0,
                "source_height": 1080,
                "sub_engine": "skia",
                "hard_breaks_ms": [1500],
                "soft_breaks_ms": [1500, 2800],
                "clean_base_mp4": clean.name,
                "words": [{"w": "hello", "start_ms": 100, "end_ms": 600, "conf": 0.99}],
            }
        ),
        encoding="utf-8",
    )

    seen_posts: list[str] = []
    seen_soft: list[tuple[int, ...]] = []

    class _FakeSub:
        def __init__(self, ass: Path) -> None:
            self.ass_path = ass
            self.overlay_path = ass.with_suffix(".mov")
            self.overlay_path.write_bytes(b"ov")
            self.chunks: tuple[ViralCaptionChunk, ...] = ()

    class _FakeSubRenderer:
        def render_subtitles(self, *_a: Any, **_kw: Any) -> Any:
            p = tmp_path / "s.ass"
            p.write_text("[Script Info]\n", encoding="utf-8")
            return _FakeSub(p)

    orig_pace = pace_viral_captions

    def _spy_pace(*a: Any, **kw: Any) -> tuple[ViralCaptionChunk, ...]:
        seen_soft.append(tuple(kw.get("soft_breaks_ms", ())))
        return orig_pace(*a, **kw)

    def _spy_social(staged_mp4: Path, _srt: Path, _cov: Path, post_text: str, **_kw: Any) -> Path:
        seen_posts.append(post_text)
        z = staged_mp4.with_suffix(".social.zip")
        z.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
        return z

    monkeypatch.setattr(pc_mod, "pace_viral_captions", _spy_pace)
    monkeypatch.setattr(
        dp_mod,
        "extract_v8_cover_png",
        lambda _mp4, out_png, **_kw: (out_png.write_bytes(b"\x89PNG\r\n\x1a\n"), out_png)[1],
    )
    monkeypatch.setattr(dp_mod, "write_social_handoff", _spy_social)
    monkeypatch.setattr(
        comp_mod,
        "composite_subtitle_overlay_onto_clean_base",
        lambda _clean, _ov, out_mp4, **_kw: (out_mp4.write_bytes(b"new-mp4"), out_mp4)[1],
    )
    monkeypatch.setattr(pc_mod, "_c", lambda: comp_mod)

    pc_mod.remux_v8_clip_subtitles(
        mp4,
        (),
        hook_title_ckb="Flood Predictions",
        enable_grill=False,
        subtitle_renderer=_FakeSubRenderer(),
    )
    assert seen_soft == [(1500, 2800)]
    assert seen_posts and "#podcast #reels #shorts" in seen_posts[0]
    assert "#کوردی" not in seen_posts[0]


def test_story_editor_en_snaps_mid_sentence_keep_spans_without_overlapping() -> None:
    """English keep_spans starting mid-clause recover full sentence starts cleanly."""
    from hawedit.v8.story_editor import WordSpan, _snap_keep_spans_to_clause_bounds

    # Mirrors real EN-R2 r06-mc transcript where spans began on 'these' and 'flood,'.
    tokens = [
        "Earlier.",
        "And",
        "what",
        "kind",
        "of",
        "timescales",
        "are",
        "you",
        "able",
        "to",
        "make",
        "these",
        "predictions",
        "on",
        "now?",
        "So",
        "when",
        "we're",
        "thinking",
        "about",
        "an",
        "upcoming",
        "flood,",
        "it's",
        "going",
        "to",
        "flood",
        "tomorrow",
        "morning.",
    ]
    words = tuple(Word(tok, i * 220, i * 220 + 200, 0.99) for i, tok in enumerate(tokens))
    # Span 0 chopped at 'these' (11..14), Span 1 chopped at 'flood,' (22..26, missing 'morning.').
    snapped = _snap_keep_spans_to_clause_bounds(
        words,
        (WordSpan(11, 14, "setup"), WordSpan(22, 26, "payoff")),
        language="en",
    )
    assert words[snapped[0].start_word_idx].w == "And"
    assert words[snapped[0].end_word_idx].w == "now?"
    assert words[snapped[1].start_word_idx].w == "So"
    assert words[snapped[1].end_word_idx].w == "morning."
    assert snapped[0].end_word_idx < snapped[1].start_word_idx
