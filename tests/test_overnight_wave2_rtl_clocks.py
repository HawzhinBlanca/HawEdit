"""Regression tests for Overnight Wave 2: Kurdish RTL, .isdecimal(), and --assemble clocks."""

from __future__ import annotations

from pathlib import Path

import pytest

from hawedit import captions as captions_mod
from hawedit.assembly import AssemblySpan
from hawedit.captions import CaptionStyle, build_ass, verify_caption_geometry
from hawedit.pipeline import _remap_source_ms_to_spans
from hawedit.sentences import Sentence
from hawedit.transcripts import Word
from hawedit.v8.broll import extract_kurdish_stat_interrupts
from hawedit.v8.tiktok_subs import _esc_ass


def test_build_ass_forwards_ffmpeg_to_compute_rtl_word_positions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_ffmpeg = tmp_path / "custom_ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"bin")
    seen_ffmpegs: list[Path | None] = []
    orig_compute = captions_mod.compute_rtl_word_positions

    def _spy(*args: object, **kwargs: object) -> object:
        seen_ffmpegs.append(kwargs.get("ffmpeg"))  # type: ignore[arg-type]
        kwargs_copy = dict(kwargs)
        kwargs_copy["ffmpeg"] = None
        return orig_compute(*args, **kwargs_copy)  # type: ignore[arg-type]

    monkeypatch.setattr(captions_mod, "compute_rtl_word_positions", _spy)
    sentence = Sentence(
        words=(
            Word("سڵاو", 0, 500, 0.99),
            Word("کوردستان", 520, 1100, 0.99),
        ),
        complete=True,
    )
    for style in (CaptionStyle.KINETIC_POP, CaptionStyle.RTL_WORD_HIGHLIGHT):
        seen_ffmpegs.clear()
        ass = build_ass(
            (sentence,), style=style, clip_in_ms=0, clip_duration_ms=2000, ffmpeg=fake_ffmpeg
        )
        assert seen_ffmpegs, f"expected compute_rtl_word_positions call for {style}"
        assert all(p == fake_ffmpeg for p in seen_ffmpegs)
        assert r"\kf" not in ass


def test_esc_ass_neutralizes_ass_backslash_escapes() -> None:
    escaped = _esc_ass(r"سڵاو\N{evil}\nکورد\h")
    assert r"\N" not in escaped
    assert r"\n" not in escaped
    assert r"\h" not in escaped
    assert "{" not in escaped and "}" not in escaped
    assert "سڵاو" in escaped and "کورد" in escaped


def test_unicode_superscripts_never_crash_isdecimal_parsers() -> None:
    # Superscript '²' returns True for .isdigit() and crashes int(); .isdecimal() rejects it cleanly
    words = (
        Word("ڕووبەری", 0, 400, 0.99),
        Word("²", 420, 700, 0.99),
        Word("²%", 720, 1000, 0.99),
        Word("مەتر", 1020, 1500, 0.99),
    )
    cards = extract_kurdish_stat_interrupts(words, duration_ms=15_000)
    assert all("²" not in c.text_ckb for c in cards)

    # Dialogue MarginV field with superscript '²' must not crash verify_caption_bounds
    ass = (
        "[Script Info]\nPlayResX: 1080\nPlayResY: 1920\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, "
        "Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, "
        "MarginV, Encoding\n"
        "Style: Kurdish,Noto Naskh Arabic,64,&H00FFFFFF,&H0000FFFF,&H00000000,&H64000000,"
        "1,0,0,0,100,100,0,0,1,3,1,2,40,40,360,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, "
        "Effect, Text\n"
        "Dialogue: 0,0:00:00.00,0:00:01.00,Kurdish,,0,0,², ,سڵاو\n"
    )
    verify_caption_geometry(ass)


def test_remap_source_ms_to_spans_maps_non_monotonic_cold_open_payoff() -> None:
    # Cold open span [40_000..45_000] placed BEFORE early body span [10_000..25_000]
    s1 = Sentence(words=(Word("سڵاو", 40_000, 45_000, 0.99),), complete=True)
    s2 = Sentence(words=(Word("کوردستان", 10_000, 25_000, 0.99),), complete=True)
    spans = (
        AssemblySpan(
            span_index=0,
            source_in_ms=40_000,
            source_out_ms=45_000,
            duration_ms=5_000,
            sentences=(s1,),
        ),
        AssemblySpan(
            span_index=1,
            source_in_ms=10_000,
            source_out_ms=25_000,
            duration_ms=15_000,
            sentences=(s2,),
        ),
    )
    assert _remap_source_ms_to_spans(42_500, spans) == 2_500
    assert _remap_source_ms_to_spans(18_000, spans) == 5_000 + 8_000
    assert _remap_source_ms_to_spans(30_000, spans) is None
