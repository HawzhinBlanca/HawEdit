from pathlib import Path

import pytest

from hawedit.v8.localization import assemble_translation, read_phrases, translate_sidecar


def test_translated_phrases_keep_speech_clock(tmp_path: Path) -> None:
    path = tmp_path / "clip.srt"
    path.write_bytes(
        (
            "1\r\n00:00:00,100 --> 00:00:00,500\r\nسڵاو\r\n\r\n"
            "2\r\n00:00:00,550 --> 00:00:01,100\r\nهاوڕێ\r\n\r\n"
            "3\r\n00:00:02,900 --> 00:00:03,900\r\nباشی؟\r\n"
        ).encode()
    )
    phrases = read_phrases(path)
    assert len(phrases) == 2
    result = assemble_translation(
        phrases, [{"id": 1, "text": "Hello, friend."}, {"id": 2, "text": "How are you?"}]
    )
    assert "00:00:00,100 --> 00:00:01,100" in result and "How are you?" in result
    with pytest.raises(ValueError, match="cue"):
        assemble_translation(phrases, [{"id": 2, "text": "missing"}])


def test_translate_sidecar_requires_loopback_omni_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "clip.srt"
    path.write_text("1\n00:00:00,100 --> 00:00:01,000\nسڵاو\n", encoding="utf-8")
    monkeypatch.setenv("HAWEDIT_OMNI_URL", "https://remote.invalid/v1")
    with pytest.raises(ValueError, match="loopback"):
        translate_sidecar(path, "en", "local-model")


def test_translate_sidecar_passes_full_passage_and_ordered_cues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    path = tmp_path / "clip.srt"
    path.write_text(
        "1\n00:00:00,100 --> 00:00:01,000\nسڵاو هاوڕێ\n\n2\n00:00:03,000 --> 00:00:04,000\nچۆنی؟\n",
        encoding="utf-8",
    )
    captured_calls: list[dict[str, object]] = []

    def fake_llm(**kwargs: object) -> tuple[dict[str, object], object]:
        payload = json.loads(str(kwargs["user_prompt"]))
        captured_calls.append(
            {
                "payload": payload,
                "max_tokens": kwargs.get("local_max_tokens"),
                "effort": kwargs.get("local_reasoning_effort"),
            }
        )
        return (
            {"cues": [{"id": 1, "text": "Hello friend"}, {"id": 2, "text": "How are you?"}]},
            {},
        )

    monkeypatch.setenv("HAWEDIT_OMNI_URL", "http://127.0.0.1:1234/v1")
    monkeypatch.setattr("hawedit.v8.localization._call_structured_llm", fake_llm)
    out = translate_sidecar(path, "en", "local-model")
    assert out.is_file()
    assert captured_calls[0]["max_tokens"] == 1600
    assert captured_calls[0]["effort"] is None
    assert captured_calls[0]["payload"] == {
        "cues": [{"id": 1, "source": "سڵاو هاوڕێ"}, {"id": 2, "source": "چۆنی؟"}]
    }
    assert "Hello friend" in out.read_text(encoding="utf-8")


def test_translate_sidecar_retries_and_rejects_sorani_leakage_in_arabic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "clip.srt"
    path.write_text(
        "1\n00:00:00,100 --> 00:00:01,500\nئێستا کە ئەم نموونەیە دەهێنمەوە\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HAWEDIT_OMNI_URL", "http://127.0.0.1:1234/v1")

    # First attempt leaks Sorani Kurdish, retry succeeds in Arabic.
    calls = 0

    def recover_on_retry(**_kwargs: object) -> tuple[dict[str, object], object]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return ({"cues": [{"id": 1, "text": "ئێستا کە ئەم نموونەیە دەهێنمەوە"}]}, {})
        return ({"cues": [{"id": 1, "text": "الآن عندما أذكر هذا المثال"}]}, {})

    monkeypatch.setattr("hawedit.v8.localization._call_structured_llm", recover_on_retry)
    out = translate_sidecar(path, "ar", "local-model")
    assert calls == 2
    assert "الآن عندما أذكر هذا المثال" in out.read_text(encoding="utf-8")

    # Persistent Sorani leakage must fail closed rather than shipping Kurdish as Arabic.
    monkeypatch.setattr(
        "hawedit.v8.localization._call_structured_llm",
        lambda **_kw: ({"cues": [{"id": 1, "text": "ئێستا کە ئەم نموونەیە دەهێنمەوە"}]}, {}),
    )
    with pytest.raises(ValueError, match="untranslated Sorani"):
        translate_sidecar(path, "ar", "local-model")


def test_translate_sidecar_splits_batches_on_local_context_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from hawedit.v8.story_editor import _ContextLimit

    path = tmp_path / "clip.srt"
    path.write_text(
        "1\n00:00:00,100 --> 00:00:01,000\nسڵاو\n\n2\n00:00:03,000 --> 00:00:04,000\nچۆنی\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HAWEDIT_OMNI_URL", "http://127.0.0.1:1234/v1")

    def split_on_pair(**kwargs: object) -> tuple[dict[str, object], object]:
        cues = json.loads(str(kwargs["user_prompt"]))["cues"]
        if len(cues) > 1:
            raise _ContextLimit("Context size has been exceeded.")
        src = cues[0]["source"]
        return ({"cues": [{"id": 1, "text": "Hi" if src == "سڵاو" else "How are you"}]}, {})

    monkeypatch.setattr("hawedit.v8.localization._call_structured_llm", split_on_pair)
    out = translate_sidecar(path, "en", "local-model")
    text = out.read_text(encoding="utf-8")
    assert "1\n00:00:00,100 --> 00:00:01,000\nHi" in text
    assert "2\n00:00:03,000 --> 00:00:04,000\nHow are you" in text


def test_translate_sidecar_retries_and_splits_on_dropped_cue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    path = tmp_path / "clip.srt"
    path.write_text(
        "\n\n".join(
            f"{i}\n00:00:{i * 3:02d},000 --> 00:00:{i * 3 + 1:02d},000\nڕستەی {i}"
            for i in range(1, 5)
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HAWEDIT_OMNI_URL", "http://127.0.0.1:1234/v1")

    def drop_on_large_chunk(**kwargs: object) -> tuple[dict[str, object], object]:
        cues = json.loads(str(kwargs["user_prompt"]))["cues"]
        if len(cues) > 2:
            return ({"cues": [{"id": 1, "text": "Only one"}]}, {})
        return (
            {"cues": [{"id": c["id"], "text": f"Sentence {c['source']}"} for c in cues]},
            {},
        )

    monkeypatch.setattr("hawedit.v8.localization._call_structured_llm", drop_on_large_chunk)
    out = translate_sidecar(path, "en", "local-model")
    text = out.read_text(encoding="utf-8")
    assert text.count("-->") == 4
    assert "Sentence ڕستەی 4" in text


def test_translate_sidecar_enforces_whole_clip_arabic_leak_cap_after_chunk_split(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from hawedit.v8.story_editor import _ContextLimit

    path = tmp_path / "clip.srt"
    path.write_text(
        "\n\n".join(
            f"{i}\n00:00:{i * 3:02d},000 --> 00:00:{i * 3 + 1:02d},000\nڕستەی {i}"
            for i in range(1, 5)
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HAWEDIT_OMNI_URL", "http://127.0.0.1:1234/v1")

    def leak_one_char_per_leaf(**kwargs: object) -> tuple[dict[str, object], object]:
        cues = json.loads(str(kwargs["user_prompt"]))["cues"]
        if len(cues) > 1:
            raise _ContextLimit("Context size has been exceeded.")
        # Each single-cue leaf leaks 1 Sorani-only char (4 total >= 3 across the whole clip).
        return ({"cues": [{"id": 1, "text": "ڤيديو"}]}, {})

    monkeypatch.setattr("hawedit.v8.localization._call_structured_llm", leak_one_char_per_leaf)
    with pytest.raises(ValueError, match="untranslated Sorani"):
        translate_sidecar(path, "ar", "local-model")
