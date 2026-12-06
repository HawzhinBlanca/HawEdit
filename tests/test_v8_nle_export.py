"""D-417 Milestone 2 tests: native CapCut, Premiere FCP7 XML, and Final Cut FCPXML 1.10 exports."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

from hawedit.v8.__main__ import main as v8_main
from hawedit.v8.nle_export import (
    NLEExportError,
    export_all_nle_projects,
    export_nle_project,
)


def _seed_v8_clip(tmp_path: Path, clip_id: str = "zar-nle-01", *, fps: float = 25.0) -> Path:
    mp4 = tmp_path / f"{clip_id}.v8.mp4"
    clean = tmp_path / f"{clip_id}.v8.clean.mp4"
    mp4.write_bytes(b"burned-mp4")
    clean.write_bytes(b"clean-mp4")
    (tmp_path / f"{clip_id}.director.json").write_text(
        json.dumps({"clip_id": clip_id, "hook_title_ckb": "ژیریی دەستکرد چۆن کاردەکات؟"}),
        encoding="utf-8",
    )
    (tmp_path / f"{clip_id}.words.json").write_text(
        json.dumps(
            {
                "clip_id": clip_id,
                "duration_ms": 6_000,
                "fps": fps,
                "width": 1080,
                "height": 1920,
                "seam_cuts_ms": [2_400, 4_200],
                "words": [
                    {"w": "ژیریی", "start_ms": 100, "end_ms": 600, "conf": 0.99},
                    {"w": "دەستکرد", "start_ms": 650, "end_ms": 1_300, "conf": 0.99},
                    {"w": "شتێکی", "start_ms": 2_500, "end_ms": 3_100, "conf": 0.98},
                    {"w": "گەورەیە.", "start_ms": 4_300, "end_ms": 5_600, "conf": 0.98},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (tmp_path / f"{clip_id}.v8.srt").write_text(
        "1\n00:00:00,100 --> 00:00:01,300\nژیریی دەستکرد\n\n"
        "2\n00:00:02,500 --> 00:00:05,600\nشتێکی گەورەیە.\n",
        encoding="utf-8",
    )
    return mp4


def test_export_capcut_zip_and_local_draft_installation(tmp_path: Path) -> None:
    """CapCut exporter builds valid microsecond draft_content.json with RTL Kurdish captions."""
    mp4 = _seed_v8_clip(tmp_path)
    drafts_root = tmp_path / "capcut_drafts"
    drafts_root.mkdir()

    res = export_nle_project(
        mp4,
        fmt="capcut",
        write_capcut_draft=True,
        capcut_drafts_root=drafts_root,
    )
    assert res.fmt == "capcut"
    assert res.segment_count == 3  # [0..2400], [2400..4200], [4200..6000]
    assert res.subtitle_cue_count == 2
    assert res.output_path.is_file()
    assert res.capcut_draft_dir is not None and res.capcut_draft_dir.is_dir()
    assert res.capcut_draft_dir.is_relative_to(drafts_root.resolve())

    with zipfile.ZipFile(res.output_path, "r") as zf:
        assert set(zf.namelist()) == {"draft_content.json", "draft_meta_info.json"}
        content = json.loads(zf.read("draft_content.json").decode("utf-8"))
        meta = json.loads(zf.read("draft_meta_info.json").decode("utf-8"))

    assert content["canvas_config"] == {"width": 1080, "height": 1920, "ratio": "1080:1920"}
    assert content["duration"] == 6_000_000
    assert content["materials"]["videos"][0]["material_name"].endswith(".v8.clean.mp4")
    assert len(content["tracks"]) == 2
    assert len(content["tracks"][0]["segments"]) == 3
    assert len(content["tracks"][1]["segments"]) == 2
    assert content["materials"]["texts"][0]["is_rtl"] is True
    assert content["materials"]["texts"][0]["font_title"] == "Vazirmatn"
    assert "ژیریی دەستکرد" in content["materials"]["texts"][0]["content"]
    assert "ژیریی دەستکرد" in meta["draft_name"]
    assert (res.capcut_draft_dir / "draft_content.json").is_file()
    assert (res.capcut_draft_dir / "draft_meta_info.json").is_file()


def test_export_premiere_fcp7_xml_and_fcpxml_1_10(tmp_path: Path) -> None:
    """Premiere FCP7 XML and Final Cut FCPXML 1.10 parse cleanly with exact segments & markers."""
    mp4 = _seed_v8_clip(tmp_path, "zar-nle-ntsc", fps=29.97)
    all_res = export_all_nle_projects(mp4)
    assert [r.fmt for r in all_res] == ["capcut", "premiere", "fcpxml"]

    prem_xml = all_res[1].output_path.read_text(encoding="utf-8")
    root_p = ET.fromstring(prem_xml)
    assert root_p.tag == "xmeml" and root_p.attrib["version"] == "5"
    seq_p = root_p.find("sequence")
    assert seq_p is not None
    assert seq_p.findtext("rate/timebase") == "30"
    assert seq_p.findtext("rate/ntsc") == "TRUE"
    v_clips = seq_p.findall("media/video/track/clipitem")
    a_clips = seq_p.findall("media/audio/track/clipitem")
    markers = seq_p.findall("marker")
    assert len(v_clips) == 3 and len(a_clips) == 3
    assert len(markers) == 2
    assert markers[0].findtext("name") == "ژیریی دەستکرد"

    fcpxml_txt = all_res[2].output_path.read_text(encoding="utf-8")
    root_f = ET.fromstring(fcpxml_txt)
    assert root_f.tag == "fcpxml" and root_f.attrib["version"] == "1.10"
    spine_clips = root_f.findall(".//spine/asset-clip")
    assert len(spine_clips) == 3
    assert spine_clips[0].attrib["duration"] == "72/30s"
    fcp_markers = root_f.findall(".//spine/asset-clip/marker")
    assert len(fcp_markers) == 2
    assert fcp_markers[0].attrib["value"] == "ژیریی دەستکرد"


def test_nle_export_cli_and_fail_stop_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI nle-export emits machine JSON and fails closed on missing files or missing draft root."""
    mp4 = _seed_v8_clip(tmp_path, "zar-cli-01")
    rc = v8_main(["nle-export", str(mp4), "--format", "all"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert len(out["exports"]) == 3

    # Missing CapCut drafts root fails closed.
    with pytest.raises(NLEExportError):
        export_nle_project(
            mp4,
            fmt="capcut",
            write_capcut_draft=True,
            capcut_drafts_root=tmp_path / "does-not-exist",
        )

    # Missing words.json fails closed.
    rc_bad = v8_main(["nle-export", str(tmp_path / "nonexistent.v8.mp4"), "--format", "premiere"])
    assert rc_bad == 2
