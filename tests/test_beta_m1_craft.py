"""D-417 M1 tests: smart cover, portrait guard, LLM param cache, remux hook, live doctor."""

from __future__ import annotations

import json
import urllib.error
from collections.abc import Sequence
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from hawedit.cover import CoverCandidate, sample_cover_candidates
from hawedit.render import crop_filter
from hawedit.transcripts import Word
from hawedit.v8._llm_http import (
    MODEL_PARAM_CACHE,
    ModelParamCapabilityCache,
    is_unsupported_param_response,
)
from hawedit.v8.compiler import SubtitleArtifact, V8CompileError, remux_v8_clip_subtitles
from hawedit.v8.delivery_pack import DeliveryPackError, extract_v8_cover_png
from hawedit.v8.director import LocalOmniDirector
from hawedit.v8.doctor import _check_gemini_director
from hawedit.v8.schema import CaptionBeat, DirectorScript
from hawedit.v8.story_editor import _call_structured_llm


def test_sample_cover_candidates_and_smart_extract_v8_cover_png(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-417: extract_v8_cover_png(at_seconds=None) picks best hook frame via cover.py."""
    fixture = Path("tests/fixtures/kurdish-speech-3cuts.mp4")
    if fixture.is_file():
        cands = sample_cover_candidates(fixture, in_ms=0, out_ms=2_500, max_candidates=3)
        assert len(cands) >= 1
        for a, b in pairwise(cands):
            assert abs(a.time_ms - b.time_ms) >= 500 or a.score == 0.0

    with pytest.raises(FileNotFoundError):
        sample_cover_candidates(tmp_path / "missing.mp4")

    fake_mp4 = tmp_path / "clip.v8.mp4"
    fake_mp4.write_bytes(b"0" * 64)
    out_png = tmp_path / "cover.png"
    seen_ss: list[str] = []

    monkeypatch.setattr("hawedit.v8.delivery_pack.probe_duration_ms", lambda _p, _f: 12_000)
    monkeypatch.setattr(
        "hawedit.cover.sample_cover_candidates",
        lambda *_a, **_kw: (CoverCandidate(1_400, 0.24, 210.0, 2, 195.0),),
    )

    def _fake_run(cmd: list[str], **_kw: Any) -> Any:
        ss_idx = cmd.index("-ss")
        seen_ss.append(cmd[ss_idx + 1])
        Path(cmd[-1]).write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 24)
        return type("_P", (), {"returncode": 0, "stderr": ""})()

    monkeypatch.setattr("hawedit.v8.delivery_pack.subprocess.run", _fake_run)
    result = extract_v8_cover_png(fake_mp4, out_png, at_seconds=None, ffmpeg=Path("ffmpeg"))
    assert result == out_png
    assert seen_ss == ["1.400"]

    # Explicit at_seconds bypasses smart cover sampling.
    extract_v8_cover_png(fake_mp4, out_png, at_seconds=2.25, ffmpeg=Path("ffmpeg"))
    assert seen_ss == ["1.400", "2.250"]

    with pytest.raises(DeliveryPackError):
        extract_v8_cover_png(fake_mp4, out_png, at_seconds=-1.0, ffmpeg=Path("ffmpeg"))


def test_portrait_9_16_crop_filter_passes_full_frame_without_zoom() -> None:
    """D-417: Already-vertical 1080x1920 sources pass full frame even with small detected face."""
    flt_portrait = crop_filter(
        1080,
        1920,
        focus_x=540,
        face_center_y=600,
        face_height=180,
        max_vertical_zoom=1.35,
    )
    assert flt_portrait.startswith("crop=1080:1920:0:0,")

    # Landscape 1920x1080 with small face still tightens normally.
    flt_landscape = crop_filter(
        1920,
        1080,
        focus_x=960,
        face_center_y=360,
        face_height=140,
        max_vertical_zoom=1.35,
    )
    assert not flt_landscape.startswith("crop=608:1080:")


def test_model_param_capability_cache_avoids_repeat_400_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D-417: Rejected reasoning_effort is retried once and cached for subsequent requests."""
    cache = ModelParamCapabilityCache()
    assert not cache.is_unsupported("http://127.0.0.1:11434/v1", "qwen3:8b", "reasoning_effort")
    cache.mark_unsupported("http://127.0.0.1:11434/v1/", "QWEN3:8B", "reasoning_effort")
    assert cache.is_unsupported("http://127.0.0.1:11434/v1", "qwen3:8b", "reasoning_effort")
    assert is_unsupported_param_response(
        400, "Unknown parameter: reasoning_effort", "reasoning_effort"
    )
    assert not is_unsupported_param_response(
        500, "Unknown parameter: reasoning_effort", "reasoning_effort"
    )

    MODEL_PARAM_CACHE.clear()
    seen_payloads: list[dict[str, Any]] = []

    def _fake_tx(url: str, body: bytes | None, _hdrs: Any) -> tuple[int, str]:
        if url.endswith("/models"):
            return 200, json.dumps({"data": [{"id": "ollama-qwen"}]})
        assert body is not None
        req = json.loads(body.decode("utf-8"))
        seen_payloads.append(req)
        if "reasoning_effort" in req:
            return 400, '{"error":"unknown field reasoning_effort"}'
        return 200, json.dumps({"choices": [{"message": {"content": '{"ok": true}'}}]})

    res1, _ = _call_structured_llm(
        backend="local-omni",
        system_prompt="sys",
        user_prompt="usr",
        schema={"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]},
        schema_name="t",
        default_gemini_model="gemini-4-carbon",
        model_id="ollama-qwen",
        api_key=None,
        base_url="http://127.0.0.1:11434/v1",
        transport=_fake_tx,
    )
    assert res1 == {"ok": True}
    assert len(seen_payloads) == 2
    assert "reasoning_effort" in seen_payloads[0]
    assert "reasoning_effort" not in seen_payloads[1]

    # Second call skips reasoning_effort on try #1 (only 1 HTTP request!).
    res2, _ = _call_structured_llm(
        backend="local-omni",
        system_prompt="sys",
        user_prompt="usr",
        schema={"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]},
        schema_name="t",
        default_gemini_model="gemini-4-carbon",
        model_id="ollama-qwen",
        api_key=None,
        base_url="http://127.0.0.1:11434/v1",
        transport=_fake_tx,
    )
    assert res2 == {"ok": True}
    assert len(seen_payloads) == 3
    assert "reasoning_effort" not in seen_payloads[2]

    # LocalOmniDirector shares the same cache and skips reasoning_effort immediately too.
    dir_seen: list[dict[str, Any]] = []

    def _dir_tx(url: str, body: bytes | None, _hdrs: Any) -> tuple[int, str]:
        if url.endswith("/models"):
            return 200, json.dumps({"data": [{"id": "ollama-qwen"}]})
        assert body is not None
        req = json.loads(body.decode("utf-8"))
        dir_seen.append(req)
        return 200, json.dumps({"choices": [{"message": {"content": '{"ok": true}'}}]})

    director = LocalOmniDirector(
        base_url="http://127.0.0.1:11434/v1",
        model_id="ollama-qwen",
        modality="text",
        transport=_dir_tx,
    )
    out_txt = director._call_chat_completion(
        system_prompt="s",
        user_prompt="u",
        frames=(),
        audio_bytes=None,
        schema_name="s",
        schema={"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]},
    )
    assert json.loads(out_txt) == {"ok": True}
    assert len(dir_seen) == 1
    assert "reasoning_effort" not in dir_seen[0]
    MODEL_PARAM_CACHE.clear()


def test_remux_subs_supports_hook_title_only_and_explicit_cover_timestamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-417: remux_v8_clip_subtitles accepts hook_title_ckb without word repairs + cover_at."""
    mp4 = tmp_path / "c1.v8.mp4"
    clean = tmp_path / "c1.v8.clean.mp4"
    mp4.write_bytes(b"orig-mp4")
    clean.write_bytes(b"clean-base")
    script = DirectorScript(
        clip_id="c1",
        hook_title_ckb="ناونیشانی کۆن",
        caption_beats=(CaptionBeat(word_indices=(0, 1)),),
    )
    (tmp_path / "c1.director.json").write_text(script.to_json(indent=2), encoding="utf-8")
    (tmp_path / "c1.words.json").write_text(
        json.dumps(
            {
                "clip_id": "c1",
                "duration_ms": 2_000,
                "fps": 25.0,
                "width": 1080,
                "height": 1920,
                "sub_engine": "skia",
                "words": [
                    {"w": "ئەمە", "start_ms": 0, "end_ms": 500, "conf": 0.99},
                    {"w": "باشە", "start_ms": 550, "end_ms": 1_200, "conf": 0.99},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    class _FakeSub:
        def render_subtitles(
            self,
            *,
            words: Sequence[Word],
            script: DirectorScript,
            clip_duration_ms: int,
            out_dir: Path,
            engine: Any,
        ) -> SubtitleArtifact:
            assert script.hook_title_ckb == "ناونیشانی نوێی بێتا"
            ass = out_dir / f"{script.clip_id}.v8.ass"
            ov = out_dir / f"{script.clip_id}.v8.overlay.mov"
            ass.write_text("[Script Info]\n", encoding="utf-8")
            ov.write_bytes(b"ov")
            return SubtitleArtifact(engine=engine, ass_path=ass, overlay_path=ov, chunk_count=1)

    seen_cover_at: list[float | None] = []
    monkeypatch.setattr(
        "hawedit.v8.compiler.composite_subtitle_overlay_onto_clean_base",
        lambda _c, _ov, out, **_kw: (out.write_bytes(b"new-mp4"), out)[1],
    )

    def _fake_cover(
        _m: Path, out_png: Path, *, at_seconds: float | None = None, **_kw: Any
    ) -> Path:
        seen_cover_at.append(at_seconds)
        out_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16)
        return out_png

    monkeypatch.setattr("hawedit.v8.delivery_pack.extract_v8_cover_png", _fake_cover)

    res = remux_v8_clip_subtitles(
        mp4,
        (),
        hook_title_ckb="ناونیشانی نوێی بێتا",
        cover_at_seconds=1.25,
        enable_grill=False,
        subtitle_renderer=_FakeSub(),
    )
    assert res.repairs_applied == ()
    assert seen_cover_at == [1.25]
    reloaded = DirectorScript.from_json((tmp_path / "c1.director.json").read_text(encoding="utf-8"))
    assert reloaded.hook_title_ckb == "ناونیشانی نوێی بێتا"

    with pytest.raises(V8CompileError):
        remux_v8_clip_subtitles(mp4, ())


def test_doctor_gemini_live_check_statuses(monkeypatch: pytest.MonkeyPatch) -> None:
    """D-417: _check_gemini_director(live_check=True) classifies 200/401/429 without secret leak."""
    secret_val = "AIzaSySUPERSECRETKEY12345"
    monkeypatch.setattr("hawedit.v8.doctor.read_credential", lambda _k: secret_val)

    class _OkResp:
        status = 200

        def __enter__(self) -> _OkResp:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def read(self, _n: int = -1) -> bytes:
            return b'{"name":"models/gemini-4-carbon"}'

    monkeypatch.setattr("hawedit.v8.doctor.open_without_redirects", lambda req, **_kw: _OkResp())
    chk_ok = _check_gemini_director(live_check=True)
    assert chk_ok.status == "ok"
    assert secret_val not in chk_ok.summary
    assert secret_val not in json.dumps(chk_ok.details)

    def _raise_401(req: Any, **_kw: Any) -> Any:
        assert secret_val not in req.full_url
        assert req.get_header("X-goog-api-key") == secret_val
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr("hawedit.v8.doctor.open_without_redirects", _raise_401)
    chk_401 = _check_gemini_director(live_check=True)
    assert chk_401.status == "fail"
    assert secret_val not in chk_401.summary

    def _raise_429(req: Any, **_kw: Any) -> Any:
        raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr("hawedit.v8.doctor.open_without_redirects", _raise_429)
    chk_429 = _check_gemini_director(live_check=True)
    assert chk_429.status == "warn"
