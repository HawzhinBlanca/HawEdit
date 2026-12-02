#!/usr/bin/env python3
"""Deterministic AST + structural invariant scanner for HawEdit.

Catches recurring HawEdit bug classes in <1s without manual line-by-line eyeballing:
- Kurdish RTL caption call sites missing `ffmpeg=` forwarding (`compute_rtl_word_positions`)
- Inline `{\\c...}` overrides in ASS generators (libass #406 RTL word-order reversal)
- Unicode superscript `.isdigit()` numeric-parse hazards (use `.isdecimal()`)
- VEX forbidden substrings (`save_pretrained`, `custom_generate`) in `src/hawedit/`
- Raw `shutil.rmtree()` calls without read-only-safe handlers (Windows 0o444 cleanup trap)
- `pyproject.toml` `[project.scripts]` vs `.github/workflows/release.yml` parity
- Dynamic `evidence/*.md` VRAM measurement extraction (prevents stale VRAM guesses)
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

FORBIDDEN_VEX_TOKENS: tuple[str, ...] = ("save_pretrained", "custom_generate")
_INLINE_COLOR_RE = re.compile(r"\{\\\\?c(?:\{|\&H|[0-9A-Fa-f])")
_VRAM_LINE_RE = re.compile(r"(?:peak|weights resident|OOM|VRAM).{0,60}\b\d+(?:\.\d+)?\s*[GM]iB\b")


def _find_repo_root(start: Path) -> Path:
    cur = start.resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / "src" / "hawedit").is_dir() and (candidate / "AGENTS.md").is_file():
            return candidate
    raise SystemExit(f"Not inside a HawEdit checkout (checked upward from {start})")


def scan_python_source(rel_path: str, source: str) -> dict[str, list[dict[str, Any]]]:
    """Scan one Python module for deterministic AST and textual hazards."""
    findings: dict[str, list[dict[str, Any]]] = {
        "missing_ffmpeg_forwarding": [],
        "inline_ass_color_override": [],
        "isdigit_hazards": [],
        "raw_shutil_rmtree": [],
        "vex_forbidden_tokens": [],
    }
    tree = ast.parse(source, filename=rel_path)

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        attr_name = func.attr if isinstance(func, ast.Attribute) else None
        bare_name = func.id if isinstance(func, ast.Name) else None
        call_name = attr_name or bare_name

        if call_name == "compute_rtl_word_positions":
            kw_names = {kw.arg for kw in node.keywords if kw.arg is not None}
            if "ffmpeg" not in kw_names:
                findings["missing_ffmpeg_forwarding"].append(
                    {"file": rel_path, "line": node.lineno, "call": "compute_rtl_word_positions"}
                )

        if attr_name == "isdigit" and not node.args and not node.keywords:
            findings["isdigit_hazards"].append({"file": rel_path, "line": node.lineno})

        if (
            attr_name == "rmtree"
            and isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "shutil"
        ):
            kw_names = {kw.arg for kw in node.keywords if kw.arg is not None}
            if not (kw_names & {"onerror", "onexc"}):
                findings["raw_shutil_rmtree"].append({"file": rel_path, "line": node.lineno})

    lines = source.splitlines()
    check_ass = rel_path.endswith(("captions.py", "tiktok_subs.py"))
    for idx, line in enumerate(lines, start=1):
        stripped = line.lstrip()
        if check_ass and not stripped.startswith("#") and _INLINE_COLOR_RE.search(line):
            findings["inline_ass_color_override"].append(
                {"file": rel_path, "line": idx, "snippet": stripped[:110]}
            )
        for token in FORBIDDEN_VEX_TOKENS:
            if token in line:
                findings["vex_forbidden_tokens"].append(
                    {"file": rel_path, "line": idx, "token": token}
                )

    return findings


def _check_release_script_parity(root: Path) -> dict[str, Any]:
    pyproject_path = root / "pyproject.toml"
    release_wf_path = root / ".github" / "workflows" / "release.yml"
    if not pyproject_path.is_file():
        return {"checked": False, "scripts": [], "missing_in_release_yml": []}
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    scripts = sorted(data.get("project", {}).get("scripts", {}).keys())
    if not release_wf_path.is_file():
        return {"checked": False, "scripts": scripts, "missing_in_release_yml": scripts}
    wf_text = release_wf_path.read_text(encoding="utf-8")
    missing = [name for name in scripts if name not in wf_text]
    return {
        "checked": True,
        "script_count": len(scripts),
        "missing_in_release_yml": missing,
    }


def _extract_evidence_vram(root: Path) -> list[dict[str, Any]]:
    ev_dir = root / "evidence"
    if not ev_dir.is_dir():
        return []
    records: list[dict[str, Any]] = []
    for md in sorted(ev_dir.glob("*.md")):
        hits: list[dict[str, Any]] = []
        ev_lines = md.read_text(encoding="utf-8", errors="replace").splitlines()
        for idx, line in enumerate(ev_lines, 1):
            if _VRAM_LINE_RE.search(line):
                hits.append({"line": idx, "text": line.strip()[:120]})
        if hits:
            records.append({"file": f"evidence/{md.name}", "entries": hits[:6]})
    return records


def scan_repo(root: Path) -> dict[str, Any]:
    merged: dict[str, list[dict[str, Any]]] = {
        "missing_ffmpeg_forwarding": [],
        "inline_ass_color_override": [],
        "isdigit_hazards": [],
        "raw_shutil_rmtree": [],
        "vex_forbidden_tokens": [],
    }
    pkg_dir = root / "src" / "hawedit"
    py_files = sorted(pkg_dir.rglob("*.py"))
    for path in py_files:
        rel = path.relative_to(root).as_posix()
        src = path.read_text(encoding="utf-8", errors="replace")
        file_hits = scan_python_source(rel, src)
        for key, items in file_hits.items():
            merged[key].extend(items)

    return {
        "repo_root": str(root),
        "scanned_python_files": len(py_files),
        "hazards": merged,
        "release_script_parity": _check_release_script_parity(root),
        "evidence_vram_index": _extract_evidence_vram(root),
    }


def _self_test() -> int:
    bad_src = (
        "import shutil\n"
        "def build():\n"
        "    compute_rtl_word_positions(words, style)\n"
        '    s = "{\\\\c&H00FFFF&}" + word + "{\\\\r}"\n'
        "    n = int(tok) if tok.isdigit() else 0\n"
        "    shutil.rmtree(tmp_dir)\n"
        "    model.save_pretrained(out)\n"
    )
    bad = scan_python_source("src/hawedit/captions.py", bad_src)
    assert len(bad["missing_ffmpeg_forwarding"]) == 1, bad
    assert len(bad["inline_ass_color_override"]) == 1, bad
    assert len(bad["isdigit_hazards"]) == 1, bad
    assert len(bad["raw_shutil_rmtree"]) == 1, bad
    assert len(bad["vex_forbidden_tokens"]) == 1, bad

    good_src = (
        "import shutil\n"
        "def build():\n"
        "    compute_rtl_word_positions(words, style, ffmpeg=ffmpeg)\n"
        "    n = int(tok) if tok.isdecimal() else 0\n"
        "    shutil.rmtree(tmp_dir, onexc=clear_ro)\n"
    )
    good = scan_python_source("src/hawedit/captions.py", good_src)
    assert all(not items for items in good.values()), good
    print("hawedit_audit_scan self-test OK")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="HawEdit deterministic AST invariant scanner")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="Path inside HawEdit repo")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    parser.add_argument(
        "--include-evidence",
        action="store_true",
        help="Print dynamic evidence/*.md VRAM lines in text mode",
    )
    parser.add_argument("--self-test", action="store_true", help="Run internal smoke assertions")
    args = parser.parse_args(argv)

    if args.self_test:
        return _self_test()

    root = _find_repo_root(args.repo)
    report = scan_repo(root)

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0

    print(f"Scanned {report['scanned_python_files']} Python files under src/hawedit/")
    hazards: dict[str, list[dict[str, Any]]] = report["hazards"]
    for label, key in (
        ("Missing ffmpeg= on compute_rtl_word_positions", "missing_ffmpeg_forwarding"),
        ("Inline {\\c...} ASS overrides (libass #406)", "inline_ass_color_override"),
        ("Unicode .isdigit() hazards", "isdigit_hazards"),
        ("Raw shutil.rmtree() without handler", "raw_shutil_rmtree"),
        ("Forbidden VEX tokens", "vex_forbidden_tokens"),
    ):
        items = hazards[key]
        print(f"- {label}: {len(items)}")
        for item in items[:15]:
            loc = f"{item['file']}:{item['line']}"
            extra = item.get("token") or item.get("snippet") or ""
            print(f"    {loc}" + (f"  ({extra})" if extra else ""))

    parity = report["release_script_parity"]
    missing = parity.get("missing_in_release_yml", [])
    print(
        f"- pyproject.toml <-> release.yml scripts ({parity.get('script_count', 0)}): "
        + ("IN SYNC" if not missing else f"MISSING {missing}")
    )

    if args.include_evidence:
        print("- evidence/*.md VRAM index:")
        for rec in report["evidence_vram_index"]:
            print(f"    {rec['file']}:")
            for entry in rec["entries"]:
                print(f"      L{entry['line']}: {entry['text']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
