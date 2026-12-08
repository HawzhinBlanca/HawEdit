"""D-417 Milestone 5 tests: AI Style Cloner (.stylepack.zip) & Thematic Series Collections."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import cv2
import numpy as np
import pytest

from hawedit.captions import find_ffmpeg
from hawedit.v8.__main__ import main as v8_main
from hawedit.v8.collections import (
    CollectionError,
    build_thematic_collections,
    stitch_collection_compilation,
)
from hawedit.v8.style_cloner import (
    StyleClonerError,
    clone_style_from_video,
    load_style_pack_zip,
)
from hawedit.v8.styles import (
    ClientStylePreset,
    get_client_style_preset,
    register_custom_style_preset,
    wcag_contrast_ratio,
)


def _make_synthetic_colored_video(dst: Path, *, bgr_lower: tuple[int, int, int]) -> Path:
    fourcc: int = cv2.VideoWriter_fourcc(*"mp4v")  # type: ignore[attr-defined]
    writer = cv2.VideoWriter(str(dst), fourcc, 10.0, (270, 480))
    assert writer.isOpened()
    for i in range(15):
        frame = np.full((480, 270, 3), (22, 20, 18), dtype=np.uint8)
        # Bright saturated caption highlight band in lower-third (y 62..80%)
        cv2.rectangle(frame, (30, 300), (240, 370), bgr_lower, -1)
        # Secondary contrasting hook band in upper region (y 10..22%)
        cv2.rectangle(frame, (40, 50 + (i % 3) * 4), (230, 100), (60, 230, 120), -1)
        writer.write(frame)
    writer.release()
    return dst


def test_style_cloner_roundtrip_wcag_and_zip_slip_guard(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Style Cloner extracts palette, enforces WCAG >= 4.5:1, writes zip+preview, and reloads."""
    ref_mp4 = _make_synthetic_colored_video(
        tmp_path / "ref_short.mp4",
        bgr_lower=(0, 215, 255),  # vivid gold in BGR
    )
    pack_zip = tmp_path / "client_gold.stylepack.zip"
    rc = v8_main(["clone-style", str(ref_mp4), "--name", "Client Gold", "--out", str(pack_zip)])
    assert rc == 0
    out_doc = json.loads(capsys.readouterr().out)
    assert out_doc["name"] == "client_gold"
    assert out_doc["active_contrast_ratio"] >= 4.5
    assert pack_zip.is_file()
    assert pack_zip.with_suffix(".preview.png").is_file()

    loaded = load_style_pack_zip(pack_zip)
    assert isinstance(loaded, ClientStylePreset)
    assert loaded.name == "client_gold"
    assert wcag_contrast_ratio(loaded.active_text_hex, loaded.active_pill_hex) >= 4.5
    assert ClientStylePreset.from_dict(loaded.to_full_dict()) == loaded

    from hawedit.v8.styles import _CUSTOM_STYLE_PRESETS

    register_custom_style_preset(loaded)
    try:
        assert get_client_style_preset("client_gold") == loaded
    finally:
        _CUSTOM_STYLE_PRESETS.pop(loaded.name, None)

    # Direct API fail-stop on zip-slip path traversal archive.
    evil_zip = tmp_path / "evil.stylepack.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../escape.txt", "nope")
        zf.writestr("preset.json", "{}")
    with pytest.raises(StyleClonerError, match="unsafe member path"):
        load_style_pack_zip(evil_zip)

    with pytest.raises(StyleClonerError):
        clone_style_from_video(tmp_path / "missing.mp4", name="bad", out_zip=tmp_path / "b.zip")

    # Tampered style pack with unreadable WCAG contrast (< 4.5:1) fails closed on load.
    low_contrast = loaded.to_full_dict()
    low_contrast["active_pill_hex"] = "#101010"
    low_contrast["active_text_hex"] = "#181818"
    bad_contrast_zip = tmp_path / "low_contrast.stylepack.zip"
    with zipfile.ZipFile(bad_contrast_zip, "w") as zf:
        zf.writestr("preset.json", json.dumps(low_contrast))
    with pytest.raises(StyleClonerError, match="WCAG"):
        load_style_pack_zip(bad_contrast_zip)


def _seed_cluster_clip(
    root: Path, clip_id: str, hook: str, words: list[str], *, dur_ms: int = 35_000
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{clip_id}.v8.mp4").write_bytes(b"mp4-" + clip_id.encode("utf-8"))
    (root / f"{clip_id}.director.json").write_text(
        json.dumps({"clip_id": clip_id, "hook_title_ckb": hook}, ensure_ascii=False),
        encoding="utf-8",
    )
    (root / f"{clip_id}.words.json").write_text(
        json.dumps(
            {
                "clip_id": clip_id,
                "duration_ms": dur_ms,
                "words": [
                    {"w": w, "start_ms": i * 300, "end_ms": i * 300 + 250, "conf": 0.99}
                    for i, w in enumerate(words)
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_thematic_collections_clustering_sorani_series_and_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Collections builder groups related Kurdish clips into numbered Sorani multi-part series."""
    ep1 = tmp_path / "ep1"
    ep2 = tmp_path / "ep2"
    _seed_cluster_clip(
        ep1,
        "ai-clip-1",
        "ژیریی دەستکرد چۆن کۆمپیوتەر دەگۆڕێت؟",
        ["ژیریی", "دەستکرد", "کۆمپیوتەر", "مۆدێلەکان", "داهاتوو", "ئەلگۆریتم"],
    )
    _seed_cluster_clip(
        ep2,
        "ai-clip-2",
        "مۆدێلەکانی ژیریی دەستکرد لە داهاتوودا",
        ["ژیریی", "دەستکرد", "مۆدێلەکان", "کۆمپیوتەر", "داهاتوو", "بازاڕ"],
    )
    _seed_cluster_clip(
        ep1,
        "cooking-solo",
        "نهێنی خواردنی کوردەواری و کەباب",
        ["خواردن", "کەباب", "چێشتخانە", "تامی", "برنج", "گۆشت"],
    )

    _seed_cluster_clip(
        ep1 / "quarantine",
        "failed-ai-clip",
        "ژیریی دەستکرد چۆن کۆمپیوتەر دەگۆڕێت؟",
        ["ژیریی", "دەستکرد", "کۆمپیوتەر", "مۆدێلەکان"],
    )
    _seed_cluster_clip(
        ep1 / ".scratch",
        "hidden-ai-clip",
        "ژیریی دەستکرد چۆن کۆمپیوتەر دەگۆڕێت؟",
        ["ژیریی", "دەستکرد", "کۆمپیوتەر", "مۆدێلەکان"],
    )

    out_json = tmp_path / "nested" / "series" / "collections.json"
    rc = v8_main(["collections", str(ep1), str(ep2), "--out", str(out_json)])
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert out_json.is_file()
    assert doc["total_clips"] == 3
    assert doc["collection_count"] == 1
    assert doc["standalone_clip_ids"] == ["cooking-solo"]

    series = doc["collections"][0]
    assert [p["clip_id"] for p in series["parts"]] == ["ai-clip-1", "ai-clip-2"]
    assert [p["series_label_ckb"] for p in series["parts"]] == ["بەشی ١/٢", "بەشی ٢/٢"]
    assert series["total_duration_ms"] == 70_000
    assert any("#" in h for h in series["hashtags"])

    # Stitch fails cleanly when ffmpeg reports error, cannot run, or < 2 clips.
    manifest = build_thematic_collections([ep1, ep2])
    assert len(manifest.collections) == 1
    with pytest.raises(CollectionError):
        stitch_collection_compilation(
            manifest.collections[0],
            tmp_path / "out_bad.mp4",
            ffmpeg=find_ffmpeg() or Path("ffmpeg"),
        )
    with pytest.raises(CollectionError):
        stitch_collection_compilation(
            manifest.collections[0],
            tmp_path / "out_missing_bin.mp4",
            ffmpeg=Path("/nonexistent-hawedit-ffmpeg-binary"),
        )
    for bad_sim in (-0.1, 1.5, float("nan"), True):
        with pytest.raises(CollectionError, match="similarity_threshold"):
            build_thematic_collections([ep1, ep2], similarity_threshold=bad_sim)
