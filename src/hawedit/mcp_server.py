"""Zero-dependency Model Context Protocol (MCP) server for HawEdit (D-417).

Implements newline-delimited JSON-RPC 2.0 over stdio (MCP ``2024-11-05``) using pure Python
stdlib so AI agents (Claude Code, Antigravity, Cursor, automation workers) can inspect preflight
health, inspect clip scorecards, run ``< 3 s`` subtitle/hook remuxes, export native CapCut /
Premiere / Final Cut NLE projects, clone reference styles, cluster thematic series, and compile
V8/V13 episodes with strict fail-stop semantics.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import IO, Any, Final

from hawedit.cli import use_utf8_streams

__all__ = [
    "MCP_PROTOCOL_VERSION",
    "TOOL_DEFINITIONS",
    "dispatch_mcp_message",
    "main",
    "serve_stdio",
]

MCP_PROTOCOL_VERSION: Final[str] = "2024-11-05"
SERVER_NAME: Final[str] = "hawedit-mcp"
SERVER_VERSION: Final[str] = "0.1.0-beta"

TOOL_DEFINITIONS: Final[tuple[dict[str, Any], ...]] = (
    {
        "name": "hawedit_doctor",
        "description": (
            "Run HawEdit V8/V9 preflight diagnostics (GPU/NVENC, FFmpeg RTL, Skia/HarfBuzz, "
            "HyperFrames, WSL ASR, Gemini/Local Omni readiness, disk space)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "work_dir": {"type": "string", "description": "Optional directory for disk check."},
                "omni_url": {
                    "type": "string",
                    "description": "Optional local OpenAI-compatible URL.",
                },
                "live_check": {
                    "type": "boolean",
                    "description": "Perform zero-token live cloud auth/quota metadata check.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "hawedit_inspect_clip",
        "description": (
            "Inspect a compiled V8 clip's grill verdict, word count, duration, hook title, "
            "camera shots, and remux-subs clean-base readiness."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "clip_target": {
                    "type": "string",
                    "description": "Path to <clip_id>.v8.mp4 or <clip_id>.words.json.",
                },
            },
            "required": ["clip_target"],
            "additionalProperties": False,
        },
    },
    {
        "name": "hawedit_remux_subs",
        "description": (
            "Apply 1:1 Sorani Kurdish word fixes and/or hook title override onto .v8.clean.mp4 "
            "and re-verify with forensic grill in seconds."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "clip_target": {"type": "string"},
                "repairs": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "word_index": {"type": "integer", "minimum": 0},
                            "original": {"type": "string"},
                            "repaired": {"type": "string"},
                        },
                        "required": ["word_index", "repaired"],
                    },
                },
                "hook_title_ckb": {"type": "string"},
                "cover_at_seconds": {"type": "number", "minimum": 0},
                "enable_grill": {"type": "boolean"},
            },
            "required": ["clip_target"],
            "additionalProperties": False,
        },
    },
    {
        "name": "hawedit_export_nle",
        "description": (
            "Export a finished V8 clip to native CapCut (.capcut.zip + optional local draft), "
            "Premiere/DaVinci FCP7 XML (.premiere.xml), or Final Cut Pro FCPXML 1.10 (.fcpxml)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "clip_target": {"type": "string"},
                "format": {"type": "string", "enum": ["capcut", "premiere", "fcpxml", "all"]},
                "out_dir": {"type": "string"},
                "write_capcut_draft": {"type": "boolean"},
            },
            "required": ["clip_target", "format"],
            "additionalProperties": False,
        },
    },
    {
        "name": "hawedit_clone_style",
        "description": (
            "Clone visual highlight/accent palette and motion restraint from a reference Short "
            "into a WCAG-validated portable .stylepack.zip."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "reference_mp4": {"type": "string"},
                "name": {"type": "string"},
                "out_zip": {"type": "string"},
                "backend": {"type": "string", "enum": ["offline-cv", "gemini", "local-omni"]},
            },
            "required": ["reference_mp4", "name", "out_zip"],
            "additionalProperties": False,
        },
    },
    {
        "name": "hawedit_build_collections",
        "description": (
            "Cluster compiled Kurdish reels across one or more episode directories into numbered "
            "multi-part Sorani thematic series (collections.json)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "clip_dirs": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "out_path": {"type": "string"},
                "min_cluster_size": {"type": "integer", "minimum": 2},
                "similarity_threshold": {"type": "number", "minimum": 0, "maximum": 1},
            },
            "required": ["clip_dirs"],
            "additionalProperties": False,
        },
    },
    {
        "name": "hawedit_compile_episode",
        "description": (
            "Run the full V8/V13 Kurdish episode pipeline on a local MP4/MKV (with optional "
            "pre-computed transcript JSON) and emit forensic-verified reels + client packs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_mp4": {"type": "string"},
                "out_dir": {"type": "string"},
                "transcript_path": {"type": "string"},
                "max_clips": {"type": "integer", "minimum": 1, "maximum": 10},
                "director": {"type": "string", "enum": ["offline", "gemini", "local-omni"]},
                "platform_profile": {
                    "type": "string",
                    "enum": ["reels", "tiktok", "shorts", "generic"],
                },
                "pro": {"type": "boolean"},
            },
            "required": ["source_mp4", "out_dir"],
            "additionalProperties": False,
        },
    },
)


def _req_str(args: Mapping[str, Any], key: str) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"Tool argument {key!r} must be a non-empty string")
    return val.strip()


def _tool_doctor(args: Mapping[str, Any]) -> dict[str, Any]:
    from hawedit.v8.doctor import run_v8_doctor

    wd = Path(args["work_dir"]) if isinstance(args.get("work_dir"), str) else None
    omni = str(args["omni_url"]) if isinstance(args.get("omni_url"), str) else None
    live = bool(args.get("live_check", False))
    return run_v8_doctor(work_dir=wd, omni_url=omni, live_check=live).to_dict()


def _tool_inspect_clip(args: Mapping[str, Any]) -> dict[str, Any]:
    from hawedit.v8.nle_export import _resolve_clip_id_and_dir

    target = Path(_req_str(args, "clip_target"))
    clip_id, base_dir = _resolve_clip_id_and_dir(target)
    mp4 = base_dir / f"{clip_id}.v8.mp4"
    clean = base_dir / f"{clip_id}.v8.clean.mp4"
    words_p = base_dir / f"{clip_id}.words.json"
    dir_p = base_dir / f"{clip_id}.director.json"
    grill_p = base_dir / f"{clip_id}.grill.json"
    cam_p = base_dir / f"{clip_id}.camera_plan.json"
    if not mp4.is_file() and not words_p.is_file():
        raise FileNotFoundError(f"No compiled V8 artifacts found for {clip_id} in {base_dir}")

    words_doc = json.loads(words_p.read_text(encoding="utf-8")) if words_p.is_file() else {}
    dir_doc = json.loads(dir_p.read_text(encoding="utf-8")) if dir_p.is_file() else {}
    grill_doc = json.loads(grill_p.read_text(encoding="utf-8")) if grill_p.is_file() else {}
    cam_doc = json.loads(cam_p.read_text(encoding="utf-8")) if cam_p.is_file() else {}
    raw_words = words_doc.get("words") if isinstance(words_doc, dict) else []
    raw_shots = cam_doc.get("shots") if isinstance(cam_doc, dict) else []
    return {
        "clip_id": clip_id,
        "mp4_exists": mp4.is_file() and mp4.stat().st_size > 0,
        "mp4_bytes": mp4.stat().st_size if mp4.is_file() else 0,
        "can_remux_subs": clean.is_file() and clean.stat().st_size > 0,
        "hook_title_ckb": dir_doc.get("hook_title_ckb") if isinstance(dir_doc, dict) else None,
        "word_count": len(raw_words) if isinstance(raw_words, list) else 0,
        "duration_ms": words_doc.get("duration_ms") if isinstance(words_doc, dict) else None,
        "camera_shot_count": len(raw_shots) if isinstance(raw_shots, list) else 0,
        "grill_passed": grill_doc.get("passed") if isinstance(grill_doc, dict) else None,
        "grill_defects": grill_doc.get("defects", []) if isinstance(grill_doc, dict) else [],
        "loudness_lufs": grill_doc.get("loudness_lufs") if isinstance(grill_doc, dict) else None,
    }


def _tool_remux_subs(args: Mapping[str, Any]) -> dict[str, Any]:
    from hawedit.v8.compiler import remux_v8_clip_subtitles
    from hawedit.v8.schema import WordRepair

    target = Path(_req_str(args, "clip_target"))
    raw_repairs = args.get("repairs") or []
    if not isinstance(raw_repairs, list):
        raise ValueError("repairs must be a list")
    repairs = [
        WordRepair(
            word_index=int(r["word_index"]),
            original=str(r.get("original", "")),
            repaired=str(r["repaired"]),
            reason="mcp_fix",
        )
        for r in raw_repairs
        if isinstance(r, Mapping)
    ]
    hook_raw = args.get("hook_title_ckb")
    hook_override = str(hook_raw) if isinstance(hook_raw, str) else None
    cov_raw = args.get("cover_at_seconds")
    cov_at = (
        float(cov_raw)
        if isinstance(cov_raw, int | float) and not isinstance(cov_raw, bool)
        else None
    )
    enable_grill = bool(args.get("enable_grill", True))
    res = remux_v8_clip_subtitles(
        target,
        repairs,
        hook_title_ckb=hook_override,
        cover_at_seconds=cov_at,
        enable_grill=enable_grill,
    )
    return res.to_dict()


def _tool_export_nle(args: Mapping[str, Any]) -> dict[str, Any]:
    from hawedit.v8.nle_export import export_all_nle_projects, export_nle_project

    target = Path(_req_str(args, "clip_target"))
    fmt = _req_str(args, "format")
    out_dir = Path(args["out_dir"]) if isinstance(args.get("out_dir"), str) else None
    write_draft = bool(args.get("write_capcut_draft", False))
    if fmt == "all":
        res_all = export_all_nle_projects(target, out_dir=out_dir, write_capcut_draft=write_draft)
        return {"exports": [r.to_dict() for r in res_all]}
    if fmt not in ("capcut", "premiere", "fcpxml"):
        raise ValueError(f"Unsupported NLE format: {fmt!r}")
    return export_nle_project(
        target,
        fmt=fmt,  # type: ignore[arg-type]
        out_dir=out_dir,
        write_capcut_draft=write_draft,
    ).to_dict()


def _tool_clone_style(args: Mapping[str, Any]) -> dict[str, Any]:
    from hawedit.v8.style_cloner import clone_style_from_video

    ref = Path(_req_str(args, "reference_mp4"))
    name = _req_str(args, "name")
    out_zip = Path(_req_str(args, "out_zip"))
    backend_raw = str(args.get("backend", "offline-cv"))
    if backend_raw not in ("offline-cv", "gemini", "local-omni"):
        raise ValueError(f"Unsupported backend: {backend_raw!r}")
    return clone_style_from_video(
        ref,
        name=name,
        out_zip=out_zip,
        backend=backend_raw,  # type: ignore[arg-type]
    ).to_dict()


def _tool_build_collections(args: Mapping[str, Any]) -> dict[str, Any]:
    from hawedit.v8.collections import build_thematic_collections

    raw_dirs = args.get("clip_dirs")
    if (
        not isinstance(raw_dirs, list)
        or not raw_dirs
        or not all(isinstance(d, str) for d in raw_dirs)
    ):
        raise ValueError("clip_dirs must be a non-empty list of directory paths")
    out_path = Path(args["out_path"]) if isinstance(args.get("out_path"), str) else None
    min_sz = int(args.get("min_cluster_size", 2))
    sim = float(args.get("similarity_threshold", 0.16))
    return build_thematic_collections(
        [Path(d) for d in raw_dirs],
        out_path=out_path,
        min_cluster_size=min_sz,
        similarity_threshold=sim,
    ).to_dict()


def _tool_compile_episode(args: Mapping[str, Any]) -> dict[str, Any]:
    from hawedit.v8.episode import V8EpisodeConfig, compile_v8_episode

    src = Path(_req_str(args, "source_mp4"))
    out_dir = Path(_req_str(args, "out_dir"))
    tr = Path(args["transcript_path"]) if isinstance(args.get("transcript_path"), str) else None
    pro = bool(args.get("pro", False))
    director_val = str(args.get("director", "offline"))
    if director_val not in ("offline", "gemini", "local-omni"):
        raise ValueError(f"Unsupported director: {director_val!r}")
    platform_val = str(args.get("platform_profile", "reels"))
    if platform_val not in ("reels", "tiktok", "shorts", "generic"):
        raise ValueError(f"Unsupported platform_profile: {platform_val!r}")
    max_clips = int(args.get("max_clips", 3))
    cfg = V8EpisodeConfig(
        max_clips=max_clips,
        director=director_val,  # type: ignore[arg-type]
        sub_engine="hyperframes" if pro else "skia",
        condense=True,
        cold_open=True,
        music_mood="curious" if pro else "none",
        keep_clean_base=True,
        platform_profile=platform_val,  # type: ignore[arg-type]
    )
    res = compile_v8_episode(src, out_dir=out_dir, transcript_path=tr, config=cfg)
    return res.to_dict()


_TOOL_HANDLERS: Final[dict[str, Callable[[Mapping[str, Any]], dict[str, Any]]]] = {
    "hawedit_doctor": _tool_doctor,
    "hawedit_inspect_clip": _tool_inspect_clip,
    "hawedit_remux_subs": _tool_remux_subs,
    "hawedit_export_nle": _tool_export_nle,
    "hawedit_clone_style": _tool_clone_style,
    "hawedit_build_collections": _tool_build_collections,
    "hawedit_compile_episode": _tool_compile_episode,
}


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def dispatch_mcp_message(msg: Mapping[str, Any]) -> dict[str, Any] | None:
    """Handle one parsed JSON-RPC 2.0 MCP message; returns ``None`` for notifications."""
    req_id = msg.get("id")
    method = msg.get("method")
    if not isinstance(method, str):
        return _jsonrpc_error(req_id, -32600, "Invalid Request: missing string method")

    if method == "notifications/initialized":
        return None
    if method == "ping":
        return _jsonrpc_result(req_id, {})
    if method == "initialize":
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        )
    if method == "tools/list":
        return _jsonrpc_result(req_id, {"tools": list(TOOL_DEFINITIONS)})
    if method == "tools/call":
        params = msg.get("params")
        if not isinstance(params, Mapping):
            return _jsonrpc_error(req_id, -32602, "Invalid params: expected object")
        tool_name = params.get("name")
        raw_args = params.get("arguments", {})
        if not isinstance(tool_name, str) or tool_name not in _TOOL_HANDLERS:
            return _jsonrpc_error(req_id, -32602, f"Unknown MCP tool: {tool_name!r}")
        if not isinstance(raw_args, Mapping):
            return _jsonrpc_error(req_id, -32602, "Tool arguments must be an object")
        try:
            payload = _TOOL_HANDLERS[tool_name](raw_args)
            return _jsonrpc_result(
                req_id,
                {
                    "content": [
                        {"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}
                    ],
                    "structuredContent": payload,
                    "isError": False,
                },
            )
        except Exception as exc:
            err_payload = {"error": str(exc), "tool": tool_name}
            return _jsonrpc_result(
                req_id,
                {
                    "content": [
                        {"type": "text", "text": json.dumps(err_payload, ensure_ascii=False)}
                    ],
                    "structuredContent": err_payload,
                    "isError": True,
                },
            )

    if req_id is None:
        return None
    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


def serve_stdio(in_stream: IO[str] | None = None, out_stream: IO[str] | None = None) -> int:
    """Run the newline-delimited JSON-RPC 2.0 MCP loop until EOF."""
    reader = in_stream if in_stream is not None else sys.stdin
    writer = out_stream if out_stream is not None else sys.stdout
    for raw_line in reader:
        line = raw_line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except ValueError as exc:
            resp: dict[str, Any] | None = _jsonrpc_error(None, -32700, f"Parse error: {exc}")
        else:
            if not isinstance(parsed, Mapping):
                resp = _jsonrpc_error(None, -32600, "Invalid Request: expected JSON object")
            else:
                resp = dispatch_mcp_message(parsed)
        if resp is not None:
            writer.write(json.dumps(resp, ensure_ascii=False) + "\n")
            writer.flush()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    use_utf8_streams()
    parser = argparse.ArgumentParser(
        prog="python -m hawedit.mcp_server",
        description="HawEdit Beta 1.0 zero-dependency Model Context Protocol (MCP) stdio server.",
    )
    parser.parse_args(list(argv) if argv is not None else None)
    return serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
