"""V21 10/10 Mastery tests (D-400): live HTTP OmniASR, confidence hygiene, Sorani polish, VMAF."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

import hawedit.v8.compiler as compiler_mod
import hawedit.v8.episode as episode_mod
import hawedit.v8.omni_http_asr as http_asr_mod
from hawedit.caption_polish import repair_kurdish_asr_orthography
from hawedit.ingest import SpeechSegment
from hawedit.sentences import Sentence
from hawedit.transcripts import Word
from hawedit.v8.__main__ import build_episode_parser, build_parser
from hawedit.v8.compiler import (
    LockedCropWindow,
    ReelQualityError,
    SubtitleArtifact,
    V8CompileConfig,
    VideoGrillReport,
    compile_v8_clip,
    load_transcript_words,
)
from hawedit.v8.editorial_polish import _is_safe_single_word_repair, polish_clip_editorial_ckb
from hawedit.v8.episode import V8EpisodeConfig, compile_v8_episode
from hawedit.v8.omni_http_asr import (
    OmniHttpAsrError,
    group_vad_regions_for_asr,
    transcribe_episode_via_omni_http,
)
from hawedit.v8.schema import DirectorScript
from hawedit.v8.story_editor import plan_local_block_multicut_stories
from hawedit.v8.tiktok_subs import chunk_viral_kurdish_words, pace_viral_captions


def test_v21_group_vad_regions_preserves_pauses_and_caps_segments(tmp_path: Path) -> None:
    """VAD packer preserves pauses > 120 ms, drops blips, and splits long turns at RMS troughs."""
    import struct
    import wave

    regions = (
        SpeechSegment(start_ms=100, end_ms=200),  # < 250 ms blip -> dropped
        SpeechSegment(start_ms=500, end_ms=4_000),
        SpeechSegment(start_ms=4_080, end_ms=8_000),  # 80 ms gap -> merged
        SpeechSegment(start_ms=8_600, end_ms=12_000),  # 600 ms pause -> distinct window
        SpeechSegment(start_ms=13_000, end_ms=33_000),  # 20 s -> split at 16 s ceiling without WAV
    )
    windows = group_vad_regions_for_asr(regions)
    assert windows == (
        (500, 8_000),
        (8_600, 12_000),
        (13_000, 29_000),
        (29_000, 33_000),
    )

    # With a real 16 kHz PCM WAV containing a quiet breath trough at 12.0s inside a 20s segment,
    # the splitter MUST choose the quiet trough (~12.0s) instead of chopping blindly at 16.0s.
    wav_path = tmp_path / "breath.wav"
    sr = 16_000
    total_s = 22
    samples = [8_000] * (sr * total_s)
    # Put a 200 ms silent breath trough at 12.0s..12.2s.
    for i in range(int(12.0 * sr), int(12.2 * sr)):
        samples[i] = 0
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))

    trough_wins = group_vad_regions_for_asr(
        (SpeechSegment(start_ms=0, end_ms=20_000),), audio_wav=wav_path
    )
    assert len(trough_wins) == 2
    assert 11_900 <= trough_wins[0][1] <= 12_300
    assert trough_wins[1] == (trough_wins[0][1], 20_000)


def test_v21_transcribe_episode_via_omni_http_load_balances_and_fails_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live HTTP OmniASR distributes segments across endpoints and refuses missing word timings."""
    src = tmp_path / "ep.mp4"
    src.write_bytes(b"mp4")
    wav = tmp_path / "stage0" / "audio.wav"
    wav.parent.mkdir(parents=True)
    wav.write_bytes(b"RIFF0000WAVE")
    fake_ffmpeg = tmp_path / "ffmpeg.exe"
    fake_ffmpeg.write_bytes(b"exe")

    monkeypatch.setattr(
        http_asr_mod,
        "extract_audio",
        lambda _src, _dest, ffmpeg=None: wav,
    )
    monkeypatch.setattr(
        http_asr_mod,
        "detect_speech",
        lambda _wav, max_speech_duration_s=16.0: (
            SpeechSegment(start_ms=1_000, end_ms=5_000),
            SpeechSegment(start_ms=6_000, end_ms=10_000),
        ),
    )
    monkeypatch.setattr(http_asr_mod, "_cut_wav_slice", lambda *_args, **_kw: b"WAVDATA")

    seen_urls: list[str] = []

    def _ok_transport(url: str, body: bytes, headers: Mapping[str, str]) -> tuple[int, bytes]:
        seen_urls.append(url)
        assert b"kurdish-omniasr-7b" in body
        assert "multipart/form-data" in headers["Content-Type"]
        if url.startswith("http://127.0.0.1:8000"):
            resp = {
                "text": "بە زمانی ئاسایی",
                "words": [
                    {"word": "بە", "start": 0.0, "end": 0.3},
                    {"word": "زمانی", "start": 0.3, "end": 0.8},
                    {"word": "ئاسایی", "start": 0.8, "end": 1.4},
                ],
            }
        else:
            resp = {
                "text": "کیلۆیەک تەماتە",
                "words": [
                    {"word": "کیلۆیەک", "start": 0.1, "end": 0.7},
                    {"word": "تەماتە", "start": 0.7, "end": 1.3},
                ],
            }
        return 200, json.dumps(resp, ensure_ascii=False).encode("utf-8")

    words, tx_path, out_wav = transcribe_episode_via_omni_http(
        src,
        tmp_path / "work",
        endpoints=("http://127.0.0.1:8000", "http://127.0.0.1:8001"),
        ffmpeg=fake_ffmpeg,
        transport=_ok_transport,
    )
    assert out_wav == wav
    assert [w.w for w in words] == ["بە", "زمانی", "ئاسایی", "کیلۆیەک", "تەماتە"]
    assert words[0].start_ms == 1_000 and words[3].start_ms == 6_100
    assert len(seen_urls) == 2
    assert set(seen_urls) == {
        "http://127.0.0.1:8000/v1/audio/transcriptions",
        "http://127.0.0.1:8001/v1/audio/transcriptions",
    }
    assert [w.w for w in load_transcript_words(tx_path)] == [w.w for w in words]

    # Strict fail-stop: non-empty text WITHOUT word timestamps MUST raise (zero uniform fallback).
    def _no_words_transport(
        _url: str, _body: bytes, _headers: Mapping[str, str]
    ) -> tuple[int, bytes]:
        return 200, json.dumps({"text": "بە زمانی ئاسایی"}).encode("utf-8")

    with pytest.raises(OmniHttpAsrError, match="without word timestamps"):
        transcribe_episode_via_omni_http(
            src,
            tmp_path / "work2",
            endpoints=("http://127.0.0.1:8000",),
            ffmpeg=fake_ffmpeg,
            transport=_no_words_transport,
        )

    # Strict fail-stop: HTTP 500 across all endpoints MUST raise.
    with pytest.raises(OmniHttpAsrError, match="HTTP 500"):
        transcribe_episode_via_omni_http(
            src,
            tmp_path / "work3",
            endpoints=("http://127.0.0.1:8000",),
            ffmpeg=fake_ffmpeg,
            transport=lambda _u, _b, _h: (500, b"boom"),
        )


def test_v21_sorani_copy_editor_morphology_and_hook_guards() -> None:
    """Sorani fixes apply cleanly; LLM morphology drops and clipped hooks are rejected."""
    sample = (
        Word("بە", 0, 200, 0.95),
        Word("زمانی", 200, 500, 0.95),
        Word("یاسای", 500, 900, 0.95),
        Word("داخەڵکردن", 900, 1_400, 0.95),
        Word("پەیڕۆ", 1_400, 1_800, 0.95),
        Word("ئێنەیت", 1_800, 2_200, 0.95),
        Word("داتەکانت", 2_200, 2_700, 0.95),
        Word("کۆمەڵایەتەکان", 2_700, 3_300, 0.95),
        Word("ڕەزیلیە", 3_300, 3_800, 0.95),
        Word("کیلۆک", 3_800, 4_100, 0.95),
        Word("1", 4_100, 4_300, 0.95),
        Word("شت", 4_300, 4_600, 0.95),
        Word("ئارتمیز", 4_600, 5_000, 0.95),
    )
    repaired_sents, repaired_count = repair_kurdish_asr_orthography(
        (Sentence(words=sample, complete=True),)
    )
    assert repaired_count == 10
    assert [w.w for w in repaired_sents[0].words] == [
        "بە",
        "زمانی",
        "ئاسایی",
        "داخڵکردن",
        "پەیڕەو",
        "ئەهێنیت",
        "داتاکانت",
        "کۆمەڵایەتییەکان",
        "ڕەزیلییە",
        "کیلۆیەک",
        "یەک",
        "شت",
        "ئارتمیس",
    ]

    # Cold-open conjunction guard rejects 'و'/'وە'; dangling tail set trims 'ئەوەش'.
    from hawedit.v8.story_editor import (
        _DANGLING_ENDING_TAILS,
        _is_cold_open_weak_start,
    )

    co_sample = (Word("و", 0, 200, 0.95), Word("حەزێکی", 200, 600, 0.95))
    assert _is_cold_open_weak_start(co_sample, 0, 1)
    assert "ئەوەش" in _DANGLING_ENDING_TAILS

    # Morphology preservation guard rejects stripping Sorani endings.
    assert not _is_safe_single_word_repair("ئاساییە", "ئاسایی")
    assert not _is_safe_single_word_repair("حەددێکی", "حەددەکەی")
    assert not _is_safe_single_word_repair("پێویستەکا", "پێویستەکەی")
    assert _is_safe_single_word_repair("مۆدەڵە", "مۆدێلە")

    # Clipped 'ئایەکە' hook start and garbled 'مۆدەڵە' hook are rejected in favor of clean draft.
    words = tuple(
        Word(tok, i * 300, (i + 1) * 300, 0.95)
        for i, tok in enumerate(
            ("ئەی", "ئای", "بە", "زمانی", "ئاسایی", "هەموو", "کارەکان", "ڕێک", "دەخات")
        )
    )
    clean_draft = "ئەی ئای کارەکان ڕێک دەخات"
    for bad_hook in ("ئایەکە کارەکان ڕێک دەخات", "مۆدەڵە کارەکان ڕێک دەخات"):
        hook_reply = json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"hook_title_ckb": bad_hook, "word_repairs": []},
                                ensure_ascii=False,
                            )
                        }
                    }
                ]
            },
            ensure_ascii=False,
        ).encode()

        def _hook_tx(
            _u: str, _b: bytes | None, _h: Mapping[str, str], reply: bytes = hook_reply
        ) -> tuple[int, bytes]:
            return 200, reply

        res = polish_clip_editorial_ckb(
            words,
            duration_ms=4_000,
            current_hook_ckb=clean_draft,
            backend="local-omni",
            model_id="qwen-test",
            include_cards=False,
            include_visual_cues=False,
            transport=_hook_tx,
        )
        assert res.hook_title_ckb == clean_draft
        assert not res.hook_synthesized


def test_v21_tiktok_archive_fusion_and_pre_speech_lead_in_cps_smoothing() -> None:
    """Display fusion joins 'ئارکای بی'->'ئارکایڤی' and <=80ms lead-in smooths CPS."""
    words = (
        Word("هەموو", 1_000, 1_300, 0.95),
        Word("ئارکای", 1_300, 1_550, 0.95),
        Word("بی", 1_550, 1_750, 0.95),
        # Fast 22-char 2-word chunk over 500 ms (44 CPS) -> triggers <=80 ms lead-in.
        Word("کۆمەڵایەتییەکان", 2_500, 2_760, 0.95),
        Word("بەدڵنیایی", 2_770, 3_000, 0.95),
        Word("بەردەوام", 3_010, 3_500, 0.95),
    )
    chunks = chunk_viral_kurdish_words(words)
    all_toks = [w.text for c in chunks for w in c.words]
    assert "ئارکایڤی" in all_toks
    assert "ئارکای" not in all_toks

    paced = pace_viral_captions(words, duration_ms=4_000)
    target_idx = next(
        i for i, c in enumerate(paced) if any(w.text == "کۆمەڵایەتییەکان" for w in c.words)
    )
    # Pre-speech lead-in (-80 ms) + open-silence CPS relief (-140 ms) shifts start 2500 -> 2280 ms
    # without overlapping the prior chunk (dropping 55.6 CPS -> 30.6 CPS cleanly).
    assert paced[target_idx].start_ms == 2_280
    assert paced[target_idx - 1].end_ms <= paced[target_idx].start_ms


def test_v21_story_editor_confidence_hygiene_prefers_clear_speech() -> None:
    """Calibrated transcripts penalize low-confidence garbled candidates in favor of clear ones."""
    from hawedit.v8.story_editor import format_episode_transcript_dom

    words: list[Word] = []
    t_ms = 0
    for half in (0, 1):
        for _s_idx in range(12):
            for w_idx in range(8):
                conf = (0.15 if w_idx % 2 == 0 else 0.90) if half == 0 else 0.94
                tok = "چیرۆکەکە" if w_idx == 0 else ("تەواوە." if w_idx == 7 else "هۆکارەکەی")
                words.append(Word(tok, t_ms, t_ms + 360, conf))
                t_ms += 400
            t_ms += 900

    _, blocks = format_episode_transcript_dom(tuple(words))
    mid = len(blocks) // 2
    first_ids = list(range(0, mid))
    second_ids = list(range(mid, len(blocks)))

    def _tied_llm(_u: str, _body: bytes | None, _h: Mapping[str, str]) -> tuple[int, str]:
        payload: dict[str, Any] = {
            "stories": [
                {
                    "keep_block_ids": first_ids,
                    "hook_title_ckb": "چیرۆکی یەکەم زۆر گرنگە",
                    "viral_score": 0.90,
                    "editorial_rationale": "first",
                },
                {
                    "keep_block_ids": second_ids,
                    "hook_title_ckb": "چیرۆکی دووەم زۆر گرنگە",
                    "viral_score": 0.90,
                    "editorial_rationale": "second",
                },
            ]
        }
        return 200, json.dumps(
            {"choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}]},
            ensure_ascii=False,
        )

    recipes = plan_local_block_multicut_stories(
        tuple(words),
        max_stories=2,
        min_duration_ms=25_000,
        max_duration_ms=55_000,
        model_id="qwen-test",
        transport=_tied_llm,
    )
    assert len(recipes) >= 2
    # Clear second-half story MUST outrank low-confidence garbled first-half story!
    assert recipes[0].keep_spans[0].start_word_idx >= blocks[mid].start_word_idx


@dataclass
class _StubDirector:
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
        visual_context: str | None = None,
    ) -> DirectorScript:
        return DirectorScript(
            clip_id=clip_id,
            hook_title_ckb="ئەمە هۆکارەکەیە",
            word_repairs=(),
            cuts=(),
            camera_moves=(),
            caption_beats=(),
            visual_interrupts=(),
        )

    def critique_clip(
        self,
        *,
        rendered_mp4: Path,
        script: DirectorScript,
        words: Sequence[Word],
    ) -> Any:
        raise AssertionError("critique disabled")


class _StubSubRenderer:
    def render_subtitles(
        self,
        *,
        words: Sequence[Word],
        script: DirectorScript,
        clip_duration_ms: int,
        out_dir: Path,
        engine: str,
    ) -> SubtitleArtifact:
        ass = out_dir / f"{script.clip_id}.ass"
        ass.write_text("[Script Info]\n", encoding="utf-8")
        return SubtitleArtifact(engine="libass", ass_path=ass, chunk_count=1)


class _StubTracker:
    def plan_locked_crops(
        self,
        *,
        source_mp4: Path,
        clip_in_ms: int,
        clip_out_ms: int,
        shot_cuts_ms: Sequence[int] = (),
    ) -> tuple[LockedCropWindow, ...]:
        return (
            LockedCropWindow(
                start_ms=0,
                end_ms=clip_out_ms - clip_in_ms,
                focus_x_px=960,
                face_center_y_px=380,
                face_height_px=240,
                active_track_id=1,
            ),
        )


class _StubClipRenderer:
    def __init__(self) -> None:
        self.configs: list[V8CompileConfig] = []

    def render_clip_media(
        self,
        *,
        source_mp4: Path,
        clip_in_ms: int,
        clip_out_ms: int,
        script: DirectorScript,
        words: Sequence[Word],
        camera_filter: str,
        camera_jump_cuts_ms: Sequence[int],
        subtitles: SubtitleArtifact,
        locked_crops: Sequence[LockedCropWindow],
        output_mp4: Path,
        config: V8CompileConfig,
    ) -> Path:
        self.configs.append(config)
        output_mp4.write_bytes(b"FAKE-MP4")
        return output_mp4


def test_v21_per_clip_measure_vmaf_passes_and_fails_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """measure_vmaf=True renders a CRF-4 x264 reference, writes vmaf_score, and fails stop < 90."""
    src = tmp_path / "src.mp4"
    src.write_bytes(b"mp4")
    words = (
        Word("سڵاو", 0, 1_000, 0.95),
        Word("هاوڕێیان", 1_000, 2_000, 0.95),
        Word("تەواو", 2_000, 3_000, 0.95),
    )

    def _fake_grill(mp4: Path) -> VideoGrillReport:
        return VideoGrillReport(
            mp4_path=mp4,
            duration_ms=3_000,
            fps=25.0,
            frame_count=75,
            cut_times_s=(),
            double_cuts=(),
            trailing_cuts=(),
            long_silences=(),
            audio_flat_factor=0.0,
            passed=True,
            defects=(),
        )

    rnd = _StubClipRenderer()
    monkeypatch.setattr(compiler_mod, "measure_clip_vmaf", lambda *_a, **_kw: 96.42)
    res = compile_v8_clip(
        source_mp4=src,
        clip_id="vmaf-pass",
        clip_in_ms=0,
        clip_out_ms=3_000,
        words=words,
        out_dir=tmp_path / "pass",
        config=V8CompileConfig(
            sub_engine="libass",
            enable_critique=False,
            measure_vmaf=True,
        ),
        director=_StubDirector(),
        subtitle_renderer=_StubSubRenderer(),
        speaker_tracker=_StubTracker(),
        clip_renderer=rnd,
        video_griller=_fake_grill,
    )
    assert res.grill_report is not None
    assert res.grill_report.vmaf_score == pytest.approx(96.42)
    assert res.grill_report.passed is True
    assert len(rnd.configs) == 2
    assert rnd.configs[1].encoder == "libx264"
    assert rnd.configs[1].crf_override == 4
    saved = json.loads((tmp_path / "pass" / "vmaf-pass.grill.json").read_text(encoding="utf-8"))
    assert saved["vmaf_score"] == pytest.approx(96.42)

    # Strict fail-stop when VMAF < 90.0.
    monkeypatch.setattr(compiler_mod, "measure_clip_vmaf", lambda *_a, **_kw: 84.50)
    with pytest.raises(ReelQualityError, match="84.50 < 90.0"):
        compile_v8_clip(
            source_mp4=src,
            clip_id="vmaf-low",
            clip_in_ms=0,
            clip_out_ms=3_000,
            words=words,
            out_dir=tmp_path / "low",
            config=V8CompileConfig(sub_engine="libass", enable_critique=False, measure_vmaf=True),
            director=_StubDirector(),
            subtitle_renderer=_StubSubRenderer(),
            speaker_tracker=_StubTracker(),
            clip_renderer=_StubClipRenderer(),
            video_griller=_fake_grill,
        )
    low_saved = json.loads((tmp_path / "low" / "vmaf-low.grill.json").read_text(encoding="utf-8"))
    assert low_saved["passed"] is False
    assert any("vmaf_below_floor" in d for d in low_saved["defects"])

    # Strict fail-stop when VMAF probe returns None.
    monkeypatch.setattr(compiler_mod, "measure_clip_vmaf", lambda *_a, **_kw: None)
    with pytest.raises(ReelQualityError, match="Per-clip VMAF probe failed"):
        compile_v8_clip(
            source_mp4=src,
            clip_id="vmaf-none",
            clip_in_ms=0,
            clip_out_ms=3_000,
            words=words,
            out_dir=tmp_path / "none",
            config=V8CompileConfig(sub_engine="libass", enable_critique=False, measure_vmaf=True),
            director=_StubDirector(),
            subtitle_renderer=_StubSubRenderer(),
            speaker_tracker=_StubTracker(),
            clip_renderer=_StubClipRenderer(),
            video_griller=_fake_grill,
        )


def test_v21_episode_asr_urls_wiring_and_cli_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI parses --asr-url and --measure-vmaf; compile_v8_episode routes asr_urls cleanly."""
    ep_args = build_episode_parser().parse_args(
        [
            "ep.mp4",
            "--out-dir",
            "out",
            "--asr-url",
            "http://127.0.0.1:8000",
            "--asr-url",
            "http://127.0.0.1:8001",
            "--measure-vmaf",
        ]
    )
    assert ep_args.asr_url == ["http://127.0.0.1:8000", "http://127.0.0.1:8001"]
    assert ep_args.measure_vmaf is True

    clip_args = build_parser().parse_args(
        [
            "ep.mp4",
            "--transcript",
            "t.json",
            "--sentences",
            "0-1",
            "--out-dir",
            "out",
            "--measure-vmaf",
        ]
    )
    assert clip_args.measure_vmaf is True

    # Confirm compile_v8_episode accepts asr_urls without transcript_path or use_omni_asr.
    src = tmp_path / "ep.mp4"
    src.write_bytes(b"mp4")
    called_eps: list[tuple[str, ...]] = []

    def _fake_http_asr(
        _source: Path,
        _work_dir: Path,
        *,
        endpoints: Sequence[str] = (),
        align_endpoints: Sequence[str] = (),
        ffmpeg: Path | None = None,
        language: str | None = None,
    ) -> tuple[tuple[Word, ...], Path, Path]:
        _ = (align_endpoints, ffmpeg, language)
        called_eps.append(tuple(endpoints))
        raise OmniHttpAsrError("sentinel-stop")

    monkeypatch.setattr(episode_mod, "transcribe_episode_via_omni_http", _fake_http_asr)
    with pytest.raises(episode_mod.V8EpisodeError, match="sentinel-stop"):
        compile_v8_episode(
            src,
            tmp_path / "out",
            config=V8EpisodeConfig(
                asr_urls=("http://127.0.0.1:8000", "http://127.0.0.1:8001"),
                measure_vmaf=True,
                enable_local_vlm=False,
            ),
        )
    assert called_eps == [("http://127.0.0.1:8000", "http://127.0.0.1:8001")]
