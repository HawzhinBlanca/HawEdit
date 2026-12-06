"""D-418 craft & reliability regression tests: flash-cut rescue, B-roll alignment,
Sorani first-render orthography, and peak-banner/gaze Smart Cover selection."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from hawedit.assembly import AssemblySpan
from hawedit.caption_polish import repair_kurdish_asr_orthography
from hawedit.cover import CoverCandidate
from hawedit.render import BRollItem, build_broll_overlay_clause
from hawedit.sentences import Sentence
from hawedit.transcripts import Word
from hawedit.v8.compiler import (
    _align_broll_windows_to_cuts,
    _detect_in_span_splice_flashes_ms,
)
from hawedit.v8.delivery_pack import extract_v8_cover_png


def test_d418_detect_in_span_flash_catches_studio_cut_near_uncropped_jump_splice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cosmos cand-01 regression: studio cut 280 ms before a jump-cut splice must freeze even when
    the splice itself fell below threshold on the uncropped 16:9 proxy."""
    proxy = tmp_path / "proxy.mp4"
    proxy.write_bytes(b"fake-proxy-bytes-12345678")
    spans = (
        AssemblySpan(
            span_index=0,
            source_in_ms=10_000,
            source_out_ms=15_000,
            duration_ms=5_000,
            sentences=(Sentence(words=(Word("سڵاو", 10_000, 15_000, 0.99),), complete=True),),
            role="body",
        ),  # splice at 5000 ms
        AssemblySpan(
            span_index=1,
            source_in_ms=22_000,
            source_out_ms=26_000,
            duration_ms=4_000,
            sentences=(Sentence(words=(Word("جیهان", 22_000, 26_000, 0.99),), complete=True),),
            role="body",
        ),
    )
    # Only the studio cut at 4720 ms (280 ms before the 5000 ms splice) crosses proxy MAD;
    # 5000 ms is absent from proxy_cuts_ms (same-camera jump cut visible only after 9:16 crop).
    monkeypatch.setattr(
        "hawedit.v8.compiler._scan_gray_mad_cuts_ms",
        lambda *_a, **_kw: (4_720,),
    )
    monkeypatch.setattr("hawedit.v8.compiler._resolve_ffmpeg", lambda _f: Path("ffmpeg"))

    out = _detect_in_span_splice_flashes_ms(proxy, spans, fps=25.0)
    assert out[0].video_tail_freeze_ms == 280
    assert out[1].video_head_freeze_ms == 0


def test_d418_align_broll_windows_snaps_to_cuts_with_hard_cut_edges(tmp_path: Path) -> None:
    """Cosmos cand-02 regression: B-roll ending 80 ms after a cut snaps onto the exact cut with
    hard_cut_out=True so fade-out never straddles the cut and triggers a double-cut flash."""
    img = tmp_path / "lab.jpg"
    img.write_bytes(b"\xff\xd8\xff\xd9")

    item = BRollItem(path=img, start_ms=34_000, duration_ms=4_000, position="fullscreen")
    # Visual/split-screen cut sits at 37_920 ms (80 ms before raw B-roll end 38_000 ms).
    aligned = _align_broll_windows_to_cuts(
        (item,), visual_cuts_ms=(10_000, 37_920, 42_320), duration_ms=52_000
    )
    assert len(aligned) == 1
    assert aligned[0].start_ms == 34_000
    assert aligned[0].start_ms + aligned[0].duration_ms == 37_920
    assert aligned[0].hard_cut_in is False
    assert aligned[0].hard_cut_out is True

    clause, _ = build_broll_overlay_clause(1, aligned[0], 0, "[v_base]", fps=25.0)
    assert "fade=t=in:" in clause
    assert "fade=t=out:" not in clause
    assert "between(t,34.000,37.919)" in clause

    # Trailing-window guard: B-roll extending into final 850 ms is clamped cleanly.
    tail_item = BRollItem(path=img, start_ms=49_000, duration_ms=2_800, position="fullscreen")
    clamped = _align_broll_windows_to_cuts((tail_item,), visual_cuts_ms=(), duration_ms=52_000)
    assert len(clamped) == 1
    assert clamped[0].start_ms + clamped[0].duration_ms == 51_150


def test_d418_sorani_first_render_orthography_and_double_vowel_collapse() -> None:
    """D-418: Fixes observed 4K ZarPodcast Sorani slips 1:1 without mutating valid stems."""
    tokens = (
        "لیمیت",
        "دەکە",
        "بچوکەوە",
        "مادە",
        "بەنێێ",
        "داواکاریەک",
        "پەیوەندیەکانیان",
        "دەرەوەکانە",
        "لیمیتیانە",
        "بچووک",
        "کۆمپیوتەرەکەی",
    )
    sent = Sentence(
        words=tuple(
            Word(w=t, start_ms=i * 300, end_ms=i * 300 + 250, conf=0.95)
            for i, t in enumerate(tokens)
        ),
        complete=True,
    )
    repaired, count = repair_kurdish_asr_orthography((sent,))
    got = tuple(w.w for w in repaired[0].words)
    assert got == (
        "لیمیت",
        "دەکا",
        "بچووکەوە",
        "ماددە",
        "بەنێ",
        "داواکارییەک",
        "پەیوەندییەکانیان",
        "دەرەوەکاندا",
        "لیمیتانە",
        "بچووک",
        "کۆمپیوتەرەکەی",
    )
    assert count == 8


def test_d418_smart_cover_prefers_peak_hook_banner_window_with_wide_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """extract_v8_cover_png(at_seconds=None) prefers [350, 1850] ms when an open-eye face exists,
    and widens to [200, 3500] ms when the peak window has no open-eye face."""
    mp4 = tmp_path / "clip.v8.mp4"
    mp4.write_bytes(b"mp4-placeholder")
    calls: list[tuple[int, int]] = []
    seeks: list[str] = []

    def _fake_probe(_p: Path, _ff: Path) -> int:
        return 10_000

    def _fake_run(cmd: list[str], **_kw: Any) -> Any:
        ss_idx = cmd.index("-ss")
        seeks.append(cmd[ss_idx + 1])
        Path(cmd[-1]).write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16)

        class _CP:
            returncode = 0
            stderr = b""

        return _CP()

    monkeypatch.setattr("hawedit.v8.delivery_pack.probe_duration_ms", _fake_probe)
    monkeypatch.setattr("hawedit.v8.delivery_pack.find_ffmpeg", lambda: Path("ffmpeg"))
    monkeypatch.setattr("hawedit.v8.delivery_pack.subprocess.run", _fake_run)

    # Case 1: Peak window [350, 1850] finds open-eye face -> uses it without wide fallback.
    def _peak_ok(_p: Path, *, in_ms: int, out_ms: int, **_kw: Any) -> tuple[CoverCandidate, ...]:
        calls.append((in_ms, out_ms))
        return (
            CoverCandidate(
                time_ms=1_100, face_share=0.28, sharpness=140.0, eyes_count=2, score=130.0
            ),
        )

    monkeypatch.setattr("hawedit.cover.sample_cover_candidates", _peak_ok)
    extract_v8_cover_png(mp4, tmp_path / "cov1.png", at_seconds=None)
    assert calls == [(350, 1_850)]
    assert seeks[-1] == "1.100"

    # Case 2: Peak window has eyes_count=0 (mid-blink) -> widens to [200, 3500] and picks open eyes.
    calls.clear()

    def _peak_blink(_p: Path, *, in_ms: int, out_ms: int, **_kw: Any) -> tuple[CoverCandidate, ...]:
        calls.append((in_ms, out_ms))
        if out_ms <= 1_850:
            return (
                CoverCandidate(
                    time_ms=800, face_share=0.25, sharpness=90.0, eyes_count=0, score=10.0
                ),
            )
        return (
            CoverCandidate(
                time_ms=2_400, face_share=0.28, sharpness=150.0, eyes_count=2, score=140.0
            ),
        )

    monkeypatch.setattr("hawedit.cover.sample_cover_candidates", _peak_blink)
    extract_v8_cover_png(mp4, tmp_path / "cov2.png", at_seconds=None)
    assert calls == [(350, 1_850), (200, 3_500)]
    assert seeks[-1] == "2.400"


def test_hyperframes_hook_banner_never_collides_with_captions_on_late_split() -> None:
    """D-418: Non-split hook banner stays above captions even when split starts at 1.8s."""
    from hawedit.v8.hyperframes_subs import _build_overlay_payload
    from hawedit.v8.styles import get_client_style_preset
    from hawedit.v8.tiktok_subs import ViralCaptionChunk, ViralCaptionWord

    chunks = (
        ViralCaptionChunk(
            words=(
                ViralCaptionWord(
                    index=0, text="بۆچی", start_ms=40, end_ms=320, is_power_word=False
                ),
                ViralCaptionWord(
                    index=1, text="1969", start_ms=540, end_ms=1640, is_power_word=True
                ),
            ),
            start_ms=40,
            end_ms=1640,
        ),
    )
    payload = _build_overlay_payload(
        chunks,
        duration_ms=10_000,
        hook_title_ckb="بۆچی پەنجا ساڵە نەچووینەتەوە سەر مانگ؟",
        visual_interrupts=(),
        style=get_client_style_preset("executive_cyan"),
        speaker_bio=None,
        end_card=None,
        fps=25.0,
        width=1080,
        height=1920,
        y_center_px=1380,
        hook_y_top_px=1310.0,
        split_screen_windows_ms=((1_800, 3_800),),
        face_boxes_ms=((0, 1_800, 190, 840),),
        protected_boxes_ms=(),
        cold_open_end_ms=None,
        platform_profile="shorts",
    )
    hook = payload["hook"]
    assert hook is not None
    # Face chin at 840 -> chest placement >= 882; 2-line banner bottom (y+188) < caption top (~1218)
    assert hook["y_top_px"] >= 840 + 42
    assert hook["y_top_px"] + 188 <= 1218


def test_client_review_html_uses_smart_cover_label_and_overflow_safe_grid(tmp_path: Path) -> None:
    """D-419: client-review.html labels covers 'Smart Cover' and uses minmax(0, ...) grid tracks."""
    from hawedit.v8.delivery_pack import ClientDeliveryPack, write_client_review_html

    mp4 = tmp_path / "clip-01.v8.mp4"
    mp4.write_bytes(b"mp4")
    cov = tmp_path / "clip-01.v8.cover.png"
    cov.write_bytes(b"\x89PNG\r\n\x1a\n")
    srt = tmp_path / "clip-01.v8.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nسڵاو\n", encoding="utf-8")
    edl = tmp_path / "clip-01.v8.edl"
    edl.write_text("TITLE: clip-01\n", encoding="utf-8")
    otio = tmp_path / "clip-01.v8.otio"
    otio.write_text("{}\n", encoding="utf-8")
    dir_p = tmp_path / "clip-01.director.json"
    dir_p.write_text("{}\n", encoding="utf-8")
    zip_p = tmp_path / "clip-01.v8.social.zip"
    zip_p.write_bytes(b"PK")
    pack = ClientDeliveryPack(
        clip_id="clip-01",
        mp4_path=mp4,
        srt_path=srt,
        edl_path=edl,
        otio_path=otio,
        cover_png_path=cov,
        director_json_path=dir_p,
        grill_json_path=None,
        social_zip_path=zip_p,
        hook_title_ckb="سڵاو کوردستان",
        duration_ms=32_000,
        grill_passed=True,
        grill_summary="OK",
        double_cuts_count=0,
        long_silences_count=0,
        loudness_lufs=-14.0,
        true_peak_dbtp=-1.5,
        face_share=0.95,
    )
    out_html = tmp_path / "client-review.html"
    write_client_review_html([pack], out_html, episode_title="Test")
    html_text = out_html.read_text(encoding="utf-8")
    assert "Smart Cover" in html_text
    assert "Cover @ 0.6s" not in html_text
    assert "minmax(0, 1.45fr) minmax(0, 1fr)" in html_text
    assert "minmax(min(100%, 380px), 1fr)" in html_text
