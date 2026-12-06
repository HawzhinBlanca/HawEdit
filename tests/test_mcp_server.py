"""D-417 Milestone 4 tests: zero-dependency stdlib HawEdit MCP server (JSON-RPC 2.0 stdio)."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from hawedit.mcp_server import (
    MCP_PROTOCOL_VERSION,
    TOOL_DEFINITIONS,
    dispatch_mcp_message,
    serve_stdio,
)


def _seed_mcp_clip(root: Path, clip_id: str = "mcp-clip-01") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    mp4 = root / f"{clip_id}.v8.mp4"
    clean = root / f"{clip_id}.v8.clean.mp4"
    mp4.write_bytes(b"mp4-bytes-123456")
    clean.write_bytes(b"clean-bytes-123456")
    (root / f"{clip_id}.director.json").write_text(
        json.dumps({"clip_id": clip_id, "hook_title_ckb": "مۆدێلی کوردی"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (root / f"{clip_id}.words.json").write_text(
        json.dumps(
            {
                "clip_id": clip_id,
                "duration_ms": 3_200,
                "fps": 25.0,
                "width": 1080,
                "height": 1920,
                "words": [
                    {"w": "مۆدێلی", "start_ms": 100, "end_ms": 600, "conf": 0.99},
                    {"w": "کوردی", "start_ms": 650, "end_ms": 1_200, "conf": 0.99},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (root / f"{clip_id}.grill.json").write_text(
        json.dumps({"passed": True, "defects": [], "loudness_lufs": -14.2}),
        encoding="utf-8",
    )
    (root / f"{clip_id}.camera_plan.json").write_text(
        json.dumps({"shots": [{"start_ms": 0, "end_ms": 3_200}]}),
        encoding="utf-8",
    )
    return mp4


def test_mcp_stdio_loop_handshake_tools_inspect_and_nle_export(tmp_path: Path) -> None:
    """In-memory stdio loop executes initialize, tools/list, inspect_clip, export_nle, errors."""
    mp4 = _seed_mcp_clip(tmp_path)
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "hawedit_inspect_clip", "arguments": {"clip_target": str(mp4)}},
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "hawedit_export_nle",
                "arguments": {"clip_target": str(mp4), "format": "premiere"},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "hawedit_inspect_clip",
                "arguments": {"clip_target": str(tmp_path / "missing.v8.mp4")},
            },
        },
        {"jsonrpc": "2.0", "id": 7, "method": "nonexistent/method"},
    ]
    raw_in = "\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n{bad json\n"
    buf_out = io.StringIO()
    assert serve_stdio(io.StringIO(raw_in), buf_out) == 0

    responses = [json.loads(ln) for ln in buf_out.getvalue().splitlines() if ln.strip()]
    # Notification emits no response; 7 request IDs + 1 parse error = 8 responses.
    assert len(responses) == 8
    assert responses[0]["result"]["protocolVersion"] == MCP_PROTOCOL_VERSION
    assert responses[1]["result"] == {}
    assert len(responses[2]["result"]["tools"]) == len(TOOL_DEFINITIONS) == 7

    insp = responses[3]["result"]
    assert insp["isError"] is False
    assert insp["structuredContent"]["grill_passed"] is True
    assert insp["structuredContent"]["can_remux_subs"] is True
    assert insp["structuredContent"]["word_count"] == 2

    nle = responses[4]["result"]
    assert nle["isError"] is False
    assert Path(nle["structuredContent"]["output_path"]).is_file()

    # Missing file returns isError=True cleanly without crashing server loop.
    err_res = responses[5]["result"]
    assert err_res["isError"] is True
    assert "error" in err_res["structuredContent"]

    assert responses[6]["error"]["code"] == -32601
    assert responses[7]["error"]["code"] == -32700


def test_mcp_subprocess_live_stdio_handshake() -> None:
    """Real subprocess `python -m hawedit.mcp_server` completes MCP initialize + tools/list."""
    payload = (
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        + "\n"
    )
    proc = subprocess.run(
        [sys.executable, "-m", "hawedit.mcp_server"],
        input=payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
    assert len(lines) == 2
    assert lines[0]["result"]["serverInfo"]["name"] == "hawedit-mcp"
    tool_names = {t["name"] for t in lines[1]["result"]["tools"]}
    assert "hawedit_doctor" in tool_names
    assert "hawedit_remux_subs" in tool_names
    assert "hawedit_export_nle" in tool_names

    # Verify --help exits 0 cleanly without blocking on stdin.
    help_proc = subprocess.run(
        [sys.executable, "-m", "hawedit.mcp_server", "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=15,
    )
    assert help_proc.returncode == 0
    assert "MCP" in help_proc.stdout

    # Unknown tool returns JSON-RPC -32602.
    bad: dict[str, Any] | None = dispatch_mcp_message(
        {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "no_such_tool"}}
    )
    assert bad is not None and bad["error"]["code"] == -32602

    # Bool / non-mapping repair arguments fail closed with isError=True.
    bad_rep = dispatch_mcp_message(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "hawedit_remux_subs",
                "arguments": {
                    "clip_target": "x.v8.mp4",
                    "repairs": [{"word_index": True, "repaired": "وشە"}],
                },
            },
        }
    )
    assert bad_rep is not None and bad_rep["result"]["isError"] is True

    # Tool stdout prints are redirected to stderr so JSON-RPC stdout framing never corrupts.
    import hawedit.mcp_server as mcp_mod

    def _noisy_doctor(_args: Mapping[str, Any]) -> dict[str, Any]:
        print("NOISY_STDOUT_DEBUG_LINE")
        return {"ok": True}

    orig_handler = mcp_mod._TOOL_HANDLERS["hawedit_doctor"]
    mcp_mod._TOOL_HANDLERS["hawedit_doctor"] = _noisy_doctor
    try:
        out_buf = io.StringIO()
        in_buf = io.StringIO(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {"name": "hawedit_doctor", "arguments": {}},
                }
            )
            + "\n"
        )
        assert serve_stdio(in_stream=in_buf, out_stream=out_buf) == 0
        parsed = json.loads(out_buf.getvalue().strip())
        assert parsed["result"]["structuredContent"] == {"ok": True}
    finally:
        mcp_mod._TOOL_HANDLERS["hawedit_doctor"] = orig_handler
    assert pytest is not None
