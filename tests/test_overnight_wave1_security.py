"""Regression tests for Overnight Wave 1: P0 security, governance, URL, and clip_id hardening."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from hawedit.caption_polish import LocalLlmJsonClient
from hawedit.gemini import GeminiUnavailable
from hawedit.http_transport import (
    is_loopback_host,
    validate_local_endpoint_url,
    validate_model_id,
)
from hawedit.pipeline import run_pipeline
from hawedit.transcripts import Word
from hawedit.v8.broll import BRollError, verify_broll_relevance_local
from hawedit.v8.compiler import V8CompileConfig, V8CompileError, compile_v8_clip
from hawedit.v8.director import GeminiVideoDirector, LocalOmniDirector
from hawedit.v8.editorial_polish import EditorialPolishError, _call_polish_llm
from hawedit.v8.omni_http_asr import AsrEndpointPair, OmniHttpAsrError, parse_asr_endpoint_spec


def test_validate_local_endpoint_url_enforces_https_and_loopback() -> None:
    assert validate_local_endpoint_url("http://127.0.0.1:1234/v1/") == "http://127.0.0.1:1234/v1"
    assert validate_local_endpoint_url("http://localhost:8000/") == "http://localhost:8000"
    assert validate_local_endpoint_url("http://[::1]:8000/v1/") == "http://[::1]:8000/v1"
    assert (
        validate_local_endpoint_url("https://llm.example.com/v1/") == "https://llm.example.com/v1"
    )
    assert is_loopback_host("127.0.0.1") is True
    assert is_loopback_host("10.0.0.5") is False

    for bad in (
        "http://10.0.0.5:1234/v1",
        "http://llm.example.com/v1",
        "file:///etc/passwd",
        "https://user:pass@llm.example.com/v1",
        "https://llm.example.com/v1#frag",
        "http://127.0.0.1:1234/v1\nX-Injected: 1",
    ):
        with pytest.raises(ValueError):
            validate_local_endpoint_url(bad, label="test")

    with pytest.raises(ValueError, match="loopback"):
        validate_local_endpoint_url(
            "https://llm.example.com/v1", label="test", require_loopback=True
        )


def test_validate_model_id_blocks_path_and_query_injection() -> None:
    assert validate_model_id("gemini-2.5-pro") == "gemini-2.5-pro"
    assert validate_model_id("gemini-4-carbon") == "gemini-4-carbon"
    for bad in ("", "   ", "../models/other", "gemini?key=leak", "gemini/foo", "gemini#frag"):
        with pytest.raises(ValueError):
            validate_model_id(bad)


def test_all_local_clients_reject_cleartext_non_loopback_even_without_api_key(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="https://"):
        LocalOmniDirector(base_url="http://10.0.0.5:1234/v1", api_key=None)
    with pytest.raises(ValueError, match="https://"):
        LocalLlmJsonClient(base_url="http://10.0.0.5:1234/v1", api_key=None)
    with pytest.raises(EditorialPolishError, match="https://"):
        _call_polish_llm(
            "hello",
            backend="local-omni",
            model_id="qwen",
            base_url="http://10.0.0.5:1234/v1",
            transport=lambda *_a: (200, b"{}"),
        )
    dummy_img = tmp_path / "broll.jpg"
    dummy_img.write_bytes(b"\xff\xd8\xff\xe0jpg")
    with pytest.raises(BRollError, match="https://"):
        verify_broll_relevance_local(
            dummy_img,
            "studio microphone",
            base_url="http://10.0.0.5:1234/v1",
            transport=lambda *_a: (200, b"{}"),
        )
    with pytest.raises(OmniHttpAsrError, match="https://"):
        AsrEndpointPair(asr_url="http://10.0.0.5:8000")
    with pytest.raises(OmniHttpAsrError, match="https://"):
        parse_asr_endpoint_spec("http://127.0.0.1:8000|http://10.0.0.5:8003")


def test_v8_gemini_model_id_injection_refused() -> None:
    with pytest.raises(ValueError):
        GeminiVideoDirector(model_id="../evil", api_key="k")
    with pytest.raises(EditorialPolishError):
        _call_polish_llm(
            "hello",
            backend="gemini",
            model_id="../evil?x=1",
            base_url=None,
            transport=lambda *_a: (200, b"{}"),
        )


def test_v8_confidential_mode_blocks_non_zdr_egress_and_clip_id_traversal(
    tmp_path: Path,
) -> None:
    with pytest.raises(V8CompileError, match="confidential"):
        V8CompileConfig(director_backend="gemini", confidential=True)
    with pytest.raises(V8CompileError, match="confidential"):
        V8CompileConfig(allow_web_stock=True, confidential=True)
    with pytest.raises(V8CompileError, match="loopback"):
        V8CompileConfig(
            director_backend="local-omni",
            omni_url="https://remote.example.com/v1",
            confidential=True,
        )
    # Loopback local-omni + offline are permitted under confidential=True
    assert V8CompileConfig(director_backend="offline", confidential=True).confidential is True
    assert (
        V8CompileConfig(
            director_backend="local-omni",
            omni_url="http://127.0.0.1:1234/v1",
            confidential=True,
        ).confidential
        is True
    )

    dummy_mp4 = tmp_path / "src.mp4"
    dummy_mp4.write_bytes(b"mp4")
    words = (Word(w="سڵاو", start_ms=0, end_ms=500, conf=0.95),)

    # Injected GeminiVideoDirector must also be refused when confidential=True
    with pytest.raises(V8CompileError, match="confidential"):
        compile_v8_clip(
            source_mp4=dummy_mp4,
            clip_id="safe_clip_01",
            clip_in_ms=0,
            clip_out_ms=1000,
            words=words,
            out_dir=tmp_path / "out",
            config=V8CompileConfig(confidential=True, enable_local_vlm=False, enable_asd=False),
            director=GeminiVideoDirector(api_key="test-key"),
        )

    # Path traversal clip_id values must be refused before creating files
    for bad_id in ("../escape", "sub/clip", "..\\escape", "CON", ".hidden", "clip:1"):
        with pytest.raises(V8CompileError, match="Invalid clip_id"):
            compile_v8_clip(
                source_mp4=dummy_mp4,
                clip_id=bad_id,
                clip_in_ms=0,
                clip_out_ms=1000,
                words=words,
                out_dir=tmp_path / "out",
                config=V8CompileConfig(enable_local_vlm=False, enable_asd=False),
            )


def test_pipeline_pre_stage0_refuses_screener_when_pairwise_comparator_is_confidential(
    tmp_path: Path,
) -> None:
    dummy_video = tmp_path / "dummy.mp4"
    dummy_video.write_bytes(b"not-a-real-mp4")
    conf_comparator = SimpleNamespace(_governance=SimpleNamespace(confidential=True))
    with pytest.raises(GeminiUnavailable, match="confidential"):
        run_pipeline(
            dummy_video,
            work_dir=tmp_path / "work",
            screener="gemini-flash",
            pairwise_comparator=conf_comparator,
        )
