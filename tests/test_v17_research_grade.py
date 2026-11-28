"""V17 research-grade quality, visual fidelity, editorial precision, and UX regression tests."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from hawedit.studio_ui import DASHBOARD_HTML
from hawedit.transcripts import Word
from hawedit.v8.broll import extract_kurdish_insight_callouts
from hawedit.v8.delivery_pack import ClientDeliveryPack, write_client_review_html
from hawedit.v8.editorial_polish import polish_clip_editorial_ckb
from hawedit.v8.hyperframes_subs import build_hyperframes_overlay_html
from hawedit.v8.story_editor import (
    WordSpan,
    _snap_keep_spans_to_clause_bounds,
    _trim_cold_open_leading_orphan,
)
from hawedit.v8.styles import CLIENT_STYLE_PRESETS
from hawedit.v8.tiktok_subs import ViralCaptionChunk, ViralCaptionWord
from hawedit.v8.visual_aware import compute_two_person_split_crops


def _mk_words(
    tokens: list[str], step_ms: int = 380, gaps: dict[int, int] | None = None
) -> list[Word]:
    out: list[Word] = []
    t = 0
    for i, tok in enumerate(tokens):
        if gaps and i in gaps:
            t += gaps[i]
        out.append(Word(w=tok, start_ms=t, end_ms=t + 300, conf=0.95))
        t += step_ms
    return out


def test_v17_cold_open_orphan_trim_and_cataphoric_tail_pruning() -> None:
    # Leading 1-word stub separated by >= 420ms pause is trimmed so cold open opens cleanly.
    co_words = _mk_words(
        ["شناوەکەن", "بە", "مەوعید", "سەردان", "دەکەن", "ئێستا"],
        gaps={1: 740},
    )
    assert _trim_cold_open_leading_orphan(co_words, 0, len(co_words) - 1) == 1

    # Trailing cataphoric turn ('ئیتر ئەوی تریش دەگەڕێتەوە') trims back to the mic-drop closer.
    body_toks = [
        "ئەوەی",
        "گرنگە",
        "ئەوەیە",
        "کە",
        "من",
        "بابەتە",
        "زانستییەکان",
        "بە",
        "شێوەیەکی",
        "دروست",
        "لە",
        "سەرچاوە",
        "ڕەسەنەکانەوە",
        "بگوازمەوە",
        "دەستی",
        "بینەرەکان",
        "ئیتر",
        "ئەوی",
        "تریش",
        "دەگەڕێتەوە",
    ]
    words = _mk_words(body_toks, gaps={16: 120})
    snapped = _snap_keep_spans_to_clause_bounds(words, [WordSpan(0, len(words) - 1, "payoff")])
    assert words[snapped[-1].end_word_idx].w == "بینەرەکان"
    # Also works on short final multi-cut spans (< 12 words).
    short_tail = _mk_words(
        ["بگوازمەوە", "دەستی", "بینەرەکان", "ئیتر", "ئەوی", "تریش", "دەگەڕێتەوە"],
        gaps={3: 80},
    )
    snapped_short = _snap_keep_spans_to_clause_bounds(
        short_tail, [WordSpan(0, len(short_tail) - 1, "payoff")]
    )
    assert short_tail[snapped_short[-1].end_word_idx].w == "بینەرەکان"
    # Second snap pass must stay idempotent and never re-extend into 'ئیتر ... دەگەڕێتەوە'.
    snapped_twice = _snap_keep_spans_to_clause_bounds(short_tail, snapped_short)
    assert short_tail[snapped_twice[-1].end_word_idx].w == "بینەرەکان"
    # Extra spillover ('بە بینەر چۆن بڕیاری لەسەردان') after 'دەگەڕێتەوە' still trims cleanly.
    with_trailing_spill = _mk_words(
        [
            "بگوازمەوە",
            "دەستی",
            "بینەرەکان",
            "ئیتر",
            "ئەوی",
            "تریش",
            "دەگەڕێتەوە",
            "بە",
            "بینەر",
            "چۆن",
            "بڕیاری",
            "لەسەردان",
        ],
        gaps={3: 80},
    )
    snapped_spill = _snap_keep_spans_to_clause_bounds(
        with_trailing_spill, [WordSpan(0, len(with_trailing_spill) - 1, "payoff")]
    )
    assert with_trailing_spill[snapped_spill[-1].end_word_idx].w == "بینەرەکان"


def test_v17_zero_garbage_stat_and_filler_rejection() -> None:
    tokens = [f"وشە{i}" for i in range(40)]
    tokens[12] = "ژیری"
    tokens[13] = "دەستکرد"
    words = _mk_words(tokens, step_ms=700)

    def _fake_tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, bytes]:
        _ = (url, body, headers)
        content = json.dumps(
            {
                "hook_title_ckb": "چۆن ژیری دەستکرد کار دەکات؟",
                "word_repairs": [],
                "insight_cards": [
                    {
                        "anchor_word_idx": 12,
                        "card_type": "stat",
                        "kicker_ckb": "ئاماری گرنگ",
                        "headline_ckb": "کەسێکی گەورە",
                        "stat_hero": "گرنگ",  # Non-numeric! Must demote to insight & fix kicker.
                        "bullets_ckb": [],
                    },
                    {
                        "anchor_word_idx": 28,
                        "card_type": "insight",
                        "kicker_ckb": "خاڵی سەرەکی",
                        "headline_ckb": "دنیای با بڵێین",  # Filler! Must be rejected.
                        "stat_hero": "",
                        "bullets_ckb": [],
                    },
                ],
                "visual_cues": [],
            },
            ensure_ascii=False,
        )
        return 200, json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")

    res = polish_clip_editorial_ckb(
        words,
        duration_ms=30_000,
        backend="local-omni",
        model_id="test-model",
        transport=_fake_tx,
    )
    assert len(res.insight_interrupts) == 1
    assert res.insight_interrupts[0].text_ckb == "خاڵی سەرەکی | کەسێکی گەورە"

    # Rejects 2-word generic hooks and refuses insight cards that duplicate hook_title_ckb.
    def _dup_tx(url: str, body: bytes | None, headers: Mapping[str, str]) -> tuple[int, bytes]:
        _ = (url, body, headers)
        content = json.dumps(
            {
                "hook_title_ckb": "ژیری دەستکرد",  # Too short (2 words) -> keep current_hook_ckb.
                "word_repairs": [],
                "insight_cards": [
                    {
                        "anchor_word_idx": 16,
                        "card_type": "insight",
                        "kicker_ckb": "خاڵی سەرەکی",
                        "headline_ckb": "ژیری دەستکرد لە بازاڕدا",  # Duplicates current_hook_ckb!
                        "stat_hero": "",
                        "bullets_ckb": [],
                    }
                ],
                "visual_cues": [],
            },
            ensure_ascii=False,
        )
        return 200, json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")

    res_dup = polish_clip_editorial_ckb(
        words,
        duration_ms=30_000,
        backend="local-omni",
        current_hook_ckb="ژیری دەستکرد لە بازاڕدا",
        model_id="test-model",
        transport=_dup_tx,
    )
    assert res_dup.hook_synthesized is False
    assert res_dup.hook_title_ckb == "ژیری دەستکرد لە بازاڕدا"
    assert res_dup.insight_interrupts == ()

    # Rejects 1-word fragments, hanging prepositions, incomplete directional verbs, and ASR kickers.
    def _bad_bullets_tx(
        url: str, body: bytes | None, headers: Mapping[str, str]
    ) -> tuple[int, bytes]:
        _ = (url, body, headers)
        content = json.dumps(
            {
                "hook_title_ckb": "چۆن ژیری دەستکرد کار دەکات؟",
                "word_repairs": [],
                "insight_cards": [
                    {
                        "anchor_word_idx": 16,
                        "card_type": "vs",
                        "kicker_ckb": "توات",
                        "headline_ckb": "داتا بچێتە",
                        "stat_hero": "",
                        "bullets_ckb": ["بینەرەکانم", "لەسەر پشتی"],
                    },
                    {
                        "anchor_word_idx": 28,
                        "card_type": "checklist",
                        "kicker_ckb": "دروست",
                        "headline_ckb": "خاڵەکان",
                        "stat_hero": "",
                        "bullets_ckb": ["دانانی مەوعید", "وەڵامدانەوەی خێرا"],
                    },
                ],
                "visual_cues": [],
            },
            ensure_ascii=False,
        )
        return 200, json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")

    res_bul = polish_clip_editorial_ckb(
        words,
        duration_ms=30_000,
        backend="local-omni",
        model_id="test-model",
        transport=_bad_bullets_tx,
    )
    assert len(res_bul.insight_interrupts) == 1
    assert (
        res_bul.insight_interrupts[0].text_ckb
        == "LIST:تواناکان | دانانی مەوعید ;; وەڵامدانەوەی خێرا"
    )

    # Demoted VS card drops 'بەراورد' kicker, duplicates are deduped, and short stubs rejected.
    def _demote_dup_tx(
        url: str, body: bytes | None, headers: Mapping[str, str]
    ) -> tuple[int, bytes]:
        _ = (url, body, headers)
        content = json.dumps(
            {
                "hook_title_ckb": "ئەبمە کەسێکی گەورە ئەو گرنگە",  # Clause stitch -> keep draft.
                "word_repairs": [],
                "insight_cards": [
                    {
                        "anchor_word_idx": 14,
                        "card_type": "vs",
                        "kicker_ckb": "بەراورد",
                        "headline_ckb": "کەسێکی گەورە",
                        "stat_hero": "",
                        "bullets_ckb": ["یەک"],  # Too few / 1-word -> demotes to insight!
                    },
                    {
                        "anchor_word_idx": 28,
                        "card_type": "insight",
                        "kicker_ckb": "خاڵی سەرەکی",
                        "headline_ckb": "کەسێکی گەورە",  # Duplicate -> must skip!
                        "stat_hero": "",
                        "bullets_ckb": [],
                    },
                    {
                        "anchor_word_idx": 32,
                        "card_type": "insight",
                        "kicker_ckb": "خاڵی سەرەکی",
                        "headline_ckb": "ناو بانگەکە",  # < 12 chars stub -> skip!
                        "stat_hero": "",
                        "bullets_ckb": [],
                    },
                ],
                "visual_cues": [],
            },
            ensure_ascii=False,
        )
        return 200, json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")

    res_demote = polish_clip_editorial_ckb(
        words,
        duration_ms=30_000,
        backend="local-omni",
        current_hook_ckb="بابەتی زانستی بە زمانی کوردی",
        model_id="test-model",
        transport=_demote_dup_tx,
    )
    assert res_demote.hook_synthesized is False
    assert res_demote.hook_title_ckb == "بابەتی زانستی بە زمانی کوردی"
    assert len(res_demote.insight_interrupts) == 1
    assert res_demote.insight_interrupts[0].text_ckb == "خاڵی سەرەکی | کەسێکی گەورە"

    # Offline insight extractor also refuses 'با بڵێین' and colloquial directional 'ئەیاتە'.
    filler_words = _mk_words(
        ["ئەمە"] * 18
        + ["دنیای", "با", "بڵێین", "گرنگە", "شتەکان", "ئەیاتە", "کوردی"]
        + ["تەواو"] * 15,
        step_ms=800,
    )
    offline_cards = extract_kurdish_insight_callouts(filler_words, duration_ms=30_000)
    assert all("بڵێین" not in c.text_ckb and "ئەیاتە" not in c.text_ckb for c in offline_cards)


def test_v17_hyperframes_preset_fidelity_split_scrim_and_fit_cards() -> None:
    chunks = (
        ViralCaptionChunk(
            words=(
                ViralCaptionWord(0, "زانستی", 0, 500, is_power_word=True),
                ViralCaptionWord(1, "ڕاستەقینە", 500, 1000, is_power_word=False),
            ),
            start_ms=0,
            end_ms=1000,
            has_power_word=True,
        ),
    )
    for preset_name, preset in CLIENT_STYLE_PRESETS.items():
        html_doc = build_hyperframes_overlay_html(
            chunks,
            duration_ms=20_000,
            hook_title_ckb="بابەتی زانستی بە زمانی کوردی",
            visual_interrupts=((5_000, 7_600, "خاڵی سەرەکی | زانستی ڕاستەقینە", "chest"),),
            style_preset=preset_name,
            split_screen_windows_ms=((0, 6_000),),
        )
        assert f"--active-ink: {preset.active_text_hex}" in html_doc
        assert f"--power-ink: {preset.power_text_hex}" in html_doc
        assert "--accent-rgb:" in html_doc
        assert "--pill-bg:" in html_doc
        assert "--accent-ink:" in html_doc
        assert "rgba(255, 229, 0," not in html_doc
        assert "#ff9f1c" not in html_doc
        # Dark-glass pills (luxury_minimal, broadcast_news) must use a WCAG-AA (>= 4.5:1) --accent.
        from hawedit.v8.styles import wcag_contrast_ratio

        if preset_name in ("luxury_minimal", "broadcast_news"):
            assert f"--pill-bg: {preset.active_pill_hex}" in html_doc
            expected_accent = next(
                c
                for c in (preset.progress_bar_hex, preset.hook_border_hex, "#FFD700")
                if wcag_contrast_ratio(c, "#0E121B") >= 4.5
            )
            assert f"--accent: {expected_accent}" in html_doc
            assert wcag_contrast_ratio(expected_accent, "#0E121B") >= 4.5
        assert 'id="split-scrim"' in html_doc
        assert "splitScrimAlpha" in html_doc
        assert "z-index: 20;" in html_doc
        assert 'id="hook-underline"' in html_doc
        assert "width: fit-content;" in html_doc
        assert "beat_markers_pct" in html_doc


def test_v17_split_screen_matched_non_overlapping_portraits() -> None:
    left_c, right_c = compute_two_person_split_crops(
        left_cx=380.0,
        left_cy=420.0,
        left_h=110.0,
        right_cx=1520.0,
        right_cy=410.0,
        right_h=220.0,
        source_width=1920,
        source_height=1080,
    )
    lx, _ly, lw, lh = left_c
    rx, _ry, rw, rh = right_c
    # Panes must not overlap horizontally when speakers sit on opposite sides of the studio.
    assert lx + lw <= rx + 40
    # Heights are harmonized within 1.25x so neither speaker looks tiny beside a close-up.
    assert max(lh, rh) <= min(lh, rh) * 1.30
    assert lh < int(1080 * 0.45)

    # Sequential single-speaker closeups (never co-existing in the same frame) must NOT trigger
    # split-screen (prevents cropping studio plants/lamps across undetected shot cuts).
    from hawedit.v8.asd import ActiveSpeakerScore, FaceDetectionFrame, LockedShotCrop
    from hawedit.v8.visual_aware import analyze_shot_visual_profiles

    seq_dets = [
        FaceDetectionFrame(at_ms=t, track_id=1, cx=160.0, cy=140.0, w=60.0, h=80.0)
        for t in range(0, 3000, 200)
    ] + [
        FaceDetectionFrame(at_ms=t, track_id=2, cx=480.0, cy=140.0, w=60.0, h=80.0)
        for t in range(3000, 6000, 200)
    ]
    seq_scores = [
        ActiveSpeakerScore(
            at_ms=t, track_id=1, score=0.6, is_speaking=True, backend="light_asd_onnx"
        )
        for t in range(1800, 3000, 200)
    ] + [
        ActiveSpeakerScore(
            at_ms=t, track_id=2, score=0.6, is_speaking=True, backend="light_asd_onnx"
        )
        for t in range(3000, 4200, 200)
    ]
    seq_crops = (
        LockedShotCrop(
            start_ms=0,
            end_ms=6000,
            focus_x_px=960,
            face_center_y_px=420,
            face_height_px=240,
            active_track_id=1,
        ),
    )
    seq_profiles = analyze_shot_visual_profiles(
        seq_dets,
        seq_scores,
        seq_crops,
        source_width=1920,
        source_height=1080,
        proxy_width=640,
        proxy_height=360,
    )
    assert seq_profiles[0].shot_scale != "wide_2shot"
    assert seq_profiles[0].dual_active_banter is False
    assert seq_profiles[0].split_crops is None


def test_v17_studio_and_review_interactive_ux(tmp_path: Path) -> None:
    # Studio UI includes 1-click Copy Kurdish Post and J/L ±5s keyboard seek shortcuts.
    assert "copy-post-btn" in DASHBOARD_HTML
    assert "کۆپی پۆست" in DASHBOARD_HTML
    assert "event.key === 'j'" in DASHBOARD_HTML
    assert "event.key === 'l'" in DASHBOARD_HTML

    # Client review gallery syncs active cue highlights via timeupdate.
    mp4 = tmp_path / "c01.v8.mp4"
    mp4.write_bytes(b"\x00" * 32)
    cover = tmp_path / "c01.v8.cover.png"
    cover.write_bytes(b"\x89PNG\r\n\x1a\n")
    srt = tmp_path / "c01.v8.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nسڵاو\n", encoding="utf-8")
    edl = tmp_path / "c01.v8.edl"
    edl.write_text("TITLE: c01\n", encoding="utf-8")
    otio = tmp_path / "c01.v8.otio"
    otio.write_text("{}", encoding="utf-8")
    zpath = tmp_path / "c01.v8.social.zip"
    zpath.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    djson = tmp_path / "c01.director.json"
    djson.write_text(
        json.dumps(
            {
                "visual_interrupts": [
                    {"start_ms": 5000, "end_ms": 7500, "text_ckb": "خاڵی سەرەکی | زانست"}
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    pack = ClientDeliveryPack(
        clip_id="c01",
        mp4_path=mp4,
        srt_path=srt,
        edl_path=edl,
        otio_path=otio,
        cover_png_path=cover,
        director_json_path=djson,
        grill_json_path=None,
        social_zip_path=zpath,
        hook_title_ckb="زانستی ڕاستەقینە",
        duration_ms=32_000,
        grill_passed=True,
        grill_summary="ok",
    )
    review_html = write_client_review_html([pack], tmp_path / "client-review.html").read_text(
        encoding="utf-8"
    )
    assert "timeupdate" in review_html
    assert ".cue-btn.is-active" in review_html


def test_v17_audio_grill_distinguishes_true_clipping_from_sub_scale_quantization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    import hawedit.v8.compiler as comp

    mp4 = tmp_path / "sample.mp4"
    mp4.write_bytes(b"\x00" * 64)
    fake_frame = bytes([128] * (comp._GRILL_SCAN_W * comp._GRILL_SCAN_H * 4))

    def _run_case(stderr_text: str) -> bool:
        def _fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[Any]:
            if any("rawvideo" in str(a) for a in cmd):
                return subprocess.CompletedProcess(cmd, 0, stdout=fake_frame, stderr=b"")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=stderr_text)

        monkeypatch.setattr(comp, "probe_duration_ms", lambda *_a, **_k: 5000)
        monkeypatch.setattr(comp, "frame_rate", lambda *_a, **_k: 25.0)
        monkeypatch.setattr(subprocess, "run", _fake_run)
        rep = comp.grill_rendered_v8_video(mp4, ffmpeg=Path("ffmpeg"))
        return rep.passed

    # Sub-full-scale (-5.93 dBFS) quantization plateau is NOT digital clipping.
    assert _run_case("Peak level dB: -5.931321\nFlat factor: 4.436975\n") is True
    # Near-0 dBFS (-0.05 dBFS) flat plateau IS real digital clipping.
    assert _run_case("Peak level dB: -0.050000\nFlat factor: 4.436975\n") is False


def test_v17_local_director_sanitizes_overlapping_and_full_clip_visual_interrupts() -> None:
    from hawedit.v8.director import _parse_director_script_json

    words = _mk_words(
        ["ئەمە", "بابەتێکی", "زانستی", "زۆر", "گرنگە", "بۆ", "بینەرەکان"], step_ms=600
    )
    raw = json.dumps(
        {
            "clip_id": "c1",
            "hook_title_ckb": "بابەتی زانستی بە کوردی",
            "word_repairs": [],
            "cuts": [],
            "camera_moves": [],
            "caption_beats": [],
            "visual_interrupts": [
                {
                    "start_ms": 0,
                    "end_ms": 41303,
                    "text_ckb": "هەموو ڤیدیۆکە",
                    "position": "top",
                },
                {
                    "start_ms": 15000,
                    "end_ms": 17500,
                    "text_ckb": "خاڵی گرنگ",
                    "position": "chest",
                },
                {
                    "start_ms": 16000,
                    "end_ms": 18500,
                    "text_ckb": "خاڵی دووبارە",
                    "position": "chest",
                },
            ],
            "cold_open_span_ms": None,
        },
        ensure_ascii=False,
    )
    script = _parse_director_script_json(
        raw,
        clip_id="c1",
        duration_ms=41_303,
        words=words,
        sanitize_visual_interrupts=True,
    )
    assert len(script.visual_interrupts) == 1
    assert script.visual_interrupts[0].start_ms == 15_000
    assert script.visual_interrupts[0].end_ms == 17_500


def test_v17_spoken_restart_stutter_pruning_and_caption_beats_spread() -> None:
    from hawedit.v8.compiler import _normalize_and_spread_caption_beats
    from hawedit.v8.schema import CaptionBeat
    from hawedit.v8.story_editor import _detect_spoken_filler_indices

    # 1. Standalone preposition hesitation + 2-word self-repair restart + 1-char suffix stutter.
    words = _mk_words(
        [
            "لە",
            "بۆ",
            "نموونە",
            "لە",
            "ساڵۆنێکدا",
            "خەڵکەکان",
            "بە",
            "موعید",
            "ئێ",
            "شناوەکەن",
            "بە",
            "موعید",
            "سەردان",
            "دەکەن",
            "بەڕێ",
            "بەڕێی",
            "من",
            "باشتریش",
            "ئەبێت",
        ],
        step_ms=340,
    )
    dropped = _detect_spoken_filler_indices(words, [WordSpan(0, len(words) - 1, "setup")])
    kept_tokens = [w.w for i, w in enumerate(words) if i not in dropped]
    assert kept_tokens == [
        "بۆ",
        "نموونە",
        "لە",
        "ساڵۆنێکدا",
        "خەڵکەکان",
        "بە",
        "موعید",
        "سەردان",
        "دەکەن",
        "بەڕێی",
        "من",
        "باشتریش",
        "ئەبێت",
    ]

    # 2. Early-clustered caption_beats [0, 8] get supplemented with back-half Electric Lime beats.
    long_tokens = [f"وشەیی{i}" if i % 5 == 0 else "لە" for i in range(90)]
    long_tokens[0] = "بەرپرسیارێتی"
    long_tokens[65] = "زانستییەکان"
    long_tokens[80] = "ڕەسەنەکانەوە"
    long_words = _mk_words(long_tokens, step_ms=400)
    early_only = (
        CaptionBeat(word_indices=(0,), power_word_index=0, accent_color="#FFFFFF"),
        CaptionBeat(word_indices=(5,), power_word_index=5, accent_color="#FFFFFF"),
    )
    spread = _normalize_and_spread_caption_beats(early_only, long_words)
    assert len(spread) >= 3
    assert all(b.accent_color == "#B8FF2E" for b in spread)
    assert any((b.power_word_index or 0) >= 50 for b in spread)

    # 3. Colloquial bare verbs 'بات'/'باتەوە' and truncated 'کە پێویستە' clauses are rejected.
    bat_words = _mk_words(
        ["ئەمە"] * 18
        + [
            "بیرۆکەی",
            "ناوەڕۆکت",
            "بات",
            "بزنسەکەت",
            "جوابت",
            "باتەوە",
            "شوێنێکدا",
            "کە",
            "پێویستە",
            "خەڵکەکان",
        ]
        + ["تەواو"] * 12,
        step_ms=800,
    )
    cards = extract_kurdish_insight_callouts(bat_words, duration_ms=30_000)
    assert all("بات" not in c.text_ckb and "پێویستە" not in c.text_ckb for c in cards)

    # 4. OfflineRestrainedDirector rejects filler ('دنیایە با بڵێین') & unclosed relative cards.
    from hawedit.v8.director import OfflineRestrainedDirector

    off_words = _mk_words(
        ["ئەمە"] * 12
        + ["دنیایە", "با", "بڵێین", "هەیە", "ئەو", "پرسیارانەی", "زانستی", "دروست", "گرنگە"]
        + ["تەواو"] * 18,
        step_ms=800,
    )
    off_cards = OfflineRestrainedDirector._plan_visual_interrupts(
        repaired_words=off_words,
        chosen_power=[12, 15, 18],
        duration_ms=32_000,
    )
    assert all("بڵێین" not in c.text_ckb and "پرسیارانەی" not in c.text_ckb for c in off_cards)


def test_v17_social_zip_post_txt_includes_highlights_and_hashtags(tmp_path: Path) -> None:
    import zipfile

    from hawedit.v8.compiler import SubtitleArtifact, V8CompileResult
    from hawedit.v8.delivery_pack import write_client_delivery_pack
    from hawedit.v8.schema import DirectorScript, VisualInterrupt

    mp4 = tmp_path / "clip.v8.mp4"
    mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
    ass = tmp_path / "clip.v8.ass"
    ass.write_text("[Script Info]\n", encoding="utf-8")
    djson = tmp_path / "clip.director.json"
    djson.write_text('{"clip_id": "c1"}', encoding="utf-8")
    words = tuple(_mk_words(["ژیری", "دەستکرد", "سنووردارە", "لە", "کوردستان"], step_ms=600))
    script = DirectorScript(
        clip_id="c1",
        hook_title_ckb="ژیری دەستکرد سنووردارە",
        visual_interrupts=(
            VisualInterrupt(
                start_ms=1000,
                end_ms=2500,
                text_ckb="خاڵی سەرەکی | ورد و زانستی ڕاستەقینە",
                position="chest",
            ),
        ),
    )
    res = V8CompileResult(
        clip_id="c1",
        output_mp4=mp4,
        script=script,
        script_path=djson,
        repaired_words=words,
        camera_filter="",
        camera_jump_cuts_ms=(),
        subtitles=SubtitleArtifact(engine="libass", ass_path=ass, chunk_count=1),
        locked_crops=(),
        critique=None,
        critique_revisions=0,
        director_backend="local-omni",
        sub_engine="libass",
        grill_report=None,
    )

    def _fake_cover(_mp4: Path, out_png: Path, _sec: float) -> Path:
        out_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
        return out_png

    pack = write_client_delivery_pack(
        res,
        source_mp4=mp4,
        clip_in_ms=0,
        clip_out_ms=3000,
        cover_extractor=_fake_cover,
        loudness_lufs=-14.0,
        true_peak_dbtp=-1.5,
    )
    assert pack.social_zip_path is not None
    with zipfile.ZipFile(pack.social_zip_path) as zf:
        post = zf.read("post.txt").decode("utf-8")
    assert "ژیری دەستکرد سنووردارە" in post
    assert "• ورد و زانستی ڕاستەقینە" in post
    assert "#کوردی" in post

    # Stat cards preserve numeric hero in post.txt ('10 سەعات — کاتی بیرکردنەوە') and
    # _is_topically_grounded_hook rejects 1-stem hallucinated hooks ('سیستەمێکی نوێی هونەری').
    from hawedit.v8.editorial_polish import _is_topically_grounded_hook

    clip_w = _mk_words(["ژیری", "دەستکرد", "سیستەمەکە", "سنووردارە", "بەشداربووان"], step_ms=500)
    assert _is_topically_grounded_hook("سیستەمێکی نوێی هونەری", clip_w) is False
    assert _is_topically_grounded_hook("ژیری دەستکرد سنووردارە", clip_w) is True

    stat_script = DirectorScript(
        clip_id="c2",
        hook_title_ckb="ژیری دەستکرد سنووردارە",
        visual_interrupts=(
            VisualInterrupt(
                start_ms=1000,
                end_ms=2500,
                text_ckb="10 سەعات | کاتی بیرکردنەوە",
                position="chest",
            ),
        ),
    )
    stat_res = V8CompileResult(
        clip_id="c2",
        output_mp4=mp4,
        script=stat_script,
        script_path=djson,
        repaired_words=words,
        camera_filter="",
        camera_jump_cuts_ms=(),
        subtitles=SubtitleArtifact(engine="libass", ass_path=ass, chunk_count=1),
        locked_crops=(),
        critique=None,
        critique_revisions=0,
        director_backend="local-omni",
        sub_engine="libass",
        grill_report=None,
    )
    stat_pack = write_client_delivery_pack(
        stat_res,
        source_mp4=mp4,
        clip_in_ms=0,
        clip_out_ms=3000,
        cover_extractor=_fake_cover,
        loudness_lufs=-14.0,
        true_peak_dbtp=-1.5,
    )
    assert stat_pack.social_zip_path is not None
    with zipfile.ZipFile(stat_pack.social_zip_path) as zf:
        stat_post = zf.read("post.txt").decode("utf-8")
    assert "• 10 سەعات — کاتی بیرکردنەوە" in stat_post
