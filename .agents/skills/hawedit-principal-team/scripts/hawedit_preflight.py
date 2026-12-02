#!/usr/bin/env python3
"""Deterministic read-only health snapshot for HawEdit engineering sessions.

Checks checkout identity, cleanliness, WSL-ASR VEX digest parity + expiry,
test-count and coverage floors (plus dirty overlap with TARGET_COVERAGE_MODULES),
static-gate binaries, and live GPU VRAM headroom in one fast command.
"""

from __future__ import annotations

import argparse
import ast
import datetime as dt
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


def _run(cmd: list[str], cwd: Path, timeout: float = 15.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout.rstrip("\r\n"), proc.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return -1, "", str(exc)


def _find_repo_root(start: Path) -> Path:
    cur = start.resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / "src" / "hawedit").is_dir() and (candidate / "AGENTS.md").is_file():
            return candidate
    raise SystemExit(f"Not inside a HawEdit checkout (checked upward from {start})")


def _venv_bin(root: Path, name: str) -> Path | None:
    for rel in (Path(".venv/Scripts") / f"{name}.exe", Path(".venv/bin") / name):
        p = root / rel
        if p.is_file():
            return p
    found = shutil.which(name)
    return Path(found) if found else None


def _parse_target_coverage_modules(gate_source: str) -> list[str]:
    tree = ast.parse(gate_source)
    for node in tree.body:
        target_name: str | None = None
        value: ast.expr | None = None
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target_name = node.target.id
            value = node.value
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
            t = node.targets[0]
            if isinstance(t, ast.Name):
                target_name = t.id
                value = node.value
        if target_name == "TARGET_COVERAGE_MODULES" and isinstance(value, ast.Tuple | ast.List):
            return [
                elt.value
                for elt in value.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            ]
    return []


def _parse_vex_expiry(expires: str, today: dt.date | None = None) -> int | None:
    if not expires:
        return None
    try:
        exp_date = dt.date.fromisoformat(expires)
    except ValueError:
        return None
    ref = today or dt.datetime.now(dt.UTC).date()
    return (exp_date - ref).days


def _check_vex(root: Path, py: Path | None) -> dict[str, Any]:
    vex_path = root / "security" / "wsl-asr-vex.json"
    test_vex_path = root / "tests" / "test_vex.py"
    info: dict[str, Any] = {"present": vex_path.is_file() and test_vex_path.is_file()}
    if not info["present"]:
        return info

    vex_doc = json.loads(vex_path.read_text(encoding="utf-8"))
    policy_sha = str(vex_doc.get("applicability", {}).get("source_sha256", ""))
    reviewed = str(vex_doc.get("reviewed", ""))
    expires = str(vex_doc.get("expires", ""))
    test_text = test_vex_path.read_text(encoding="utf-8")
    m = re.search(r"REVIEWED_VEX_SOURCE.*?\"([0-9a-f]{64})\"", test_text, re.DOTALL)
    test_sha = m.group(1) if m else ""

    live_sha = ""
    if py is not None:
        rc, out, err = _run(
            [
                str(py),
                "-c",
                "from pathlib import Path; from hawedit.wsl_setup import package_digest; "
                "print(package_digest(Path('src/hawedit')))",
            ],
            cwd=root,
            timeout=30.0,
        )
        if rc == 0:
            live_sha = out.splitlines()[-1].strip()
        else:
            info["digest_error"] = err

    info.update(
        {
            "live_sha256": live_sha,
            "policy_sha256": policy_sha,
            "test_vex_sha256": test_sha,
            "in_sync": bool(live_sha) and live_sha == policy_sha == test_sha,
            "reviewed": reviewed,
            "expires": expires,
            "days_until_expiry": _parse_vex_expiry(expires),
        }
    )
    return info


def _check_gpu_vram(root: Path) -> dict[str, Any]:
    smi = shutil.which("nvidia-smi")
    if not smi:
        return {"available": False, "gpus": {}}
    rc, out, err = _run(
        [smi, "--query-gpu=index,memory.free,memory.total", "--format=csv,noheader,nounits"],
        cwd=root,
        timeout=10.0,
    )
    if rc != 0:
        return {"available": False, "error": err, "gpus": {}}
    free_map: dict[int, dict[str, int]] = {}
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) == 3 and all(p.isdecimal() for p in parts):
            free_map[int(parts[0])] = {"free_mib": int(parts[1]), "total_mib": int(parts[2])}
    max_free = max((v["free_mib"] for v in free_map.values()), default=0)
    return {
        "available": bool(free_map),
        "gpus": free_map,
        "local_vlm_headroom_ok_9000mib": max_free >= 9000,
    }


def _check_tests(root: Path, pytest_bin: Path | None, collect: bool) -> dict[str, Any]:
    floor_path = root / "scripts" / "test-count.floor"
    cov_floor_path = root / "scripts" / "coverage.floor"
    gate_path = root / "src" / "hawedit" / "gate.py"
    floor = int(floor_path.read_text(encoding="utf-8").strip()) if floor_path.is_file() else None
    cov_floor = (
        int(cov_floor_path.read_text(encoding="utf-8").strip())
        if cov_floor_path.is_file()
        else None
    )
    cov_modules = (
        _parse_target_coverage_modules(gate_path.read_text(encoding="utf-8"))
        if gate_path.is_file()
        else []
    )
    result: dict[str, Any] = {
        "floor": floor,
        "coverage_floor": cov_floor,
        "target_coverage_modules": cov_modules,
        "collected": None,
        "above_floor": None,
    }
    if collect and pytest_bin is not None:
        rc, out, _err = _run([str(pytest_bin), "--collect-only"], cwd=root, timeout=60.0)
        m = re.search(r"(\d+)\s+tests?\s+collected", out)
        if rc == 0 and m:
            collected = int(m.group(1))
            result["collected"] = collected
            result["above_floor"] = (collected >= floor) if floor is not None else True
    return result


def _extract_touched_coverage_modules(dirty_files: list[str], cov_modules: list[str]) -> list[str]:
    cov_set = set(cov_modules)
    return sorted(
        {
            Path(line[3:].strip().split(" -> ")[-1]).name
            for line in dirty_files
            if len(line) > 3
            and line[3:].strip().replace("\\", "/").startswith("src/hawedit/")
            and Path(line[3:].strip().split(" -> ")[-1]).name in cov_set
        }
    )


def build_report(root: Path, *, check_tests: bool) -> dict[str, Any]:
    _, branch_raw, _ = _run(["git", "branch", "--show-current"], cwd=root)
    _, head_raw, _ = _run(["git", "log", "-1", "--oneline"], cwd=root)
    branch = branch_raw.strip()
    head = head_raw.strip()
    _, status_raw, _ = _run(["git", "status", "--short"], cwd=root)
    dirty_files = [line for line in status_raw.splitlines() if line.strip()]

    py = _venv_bin(root, "python")
    ruff = _venv_bin(root, "ruff")
    mypy = _venv_bin(root, "mypy")
    pytest_bin = _venv_bin(root, "pytest")
    tests_info = _check_tests(root, pytest_bin, check_tests)
    touched_cov = _extract_touched_coverage_modules(
        dirty_files, tests_info["target_coverage_modules"]
    )

    return {
        "repo_root": str(root),
        "branch": branch,
        "head": head,
        "clean_working_tree": len(dirty_files) == 0,
        "dirty_count": len(dirty_files),
        "touched_coverage_modules": touched_cov,
        "tools": {
            "python": str(py) if py else None,
            "ruff": str(ruff) if ruff else None,
            "mypy": str(mypy) if mypy else None,
            "pytest": str(pytest_bin) if pytest_bin else None,
        },
        "vex": _check_vex(root, py),
        "tests": tests_info,
        "gpu": _check_gpu_vram(root),
    }


def _self_test() -> int:
    mods = _parse_target_coverage_modules(
        'TARGET_COVERAGE_MODULES: Final[tuple[str, ...]] = ("captions.py", "reframe.py")\n'
    )
    assert mods == ["captions.py", "reframe.py"], mods
    assert _parse_vex_expiry("2026-12-25", today=dt.date(2026, 12, 3)) == 22
    assert _parse_vex_expiry("not-a-date") is None
    assert _extract_touched_coverage_modules(
        [" M src/hawedit/captions.py", "?? src/hawedit/other.py"], ["captions.py", "reframe.py"]
    ) == ["captions.py"]
    print("hawedit_preflight self-test OK")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="HawEdit read-only engineering preflight snapshot")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="Path inside HawEdit repo")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    parser.add_argument(
        "--check-tests", action="store_true", help="Run pytest --collect-only vs test-count.floor"
    )
    parser.add_argument("--self-test", action="store_true", help="Run internal smoke assertions")
    args = parser.parse_args(argv)

    if args.self_test:
        return _self_test()

    root = _find_repo_root(args.repo)
    report = build_report(root, check_tests=args.check_tests)

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        vex = report["vex"]
        gpu = report["gpu"]
        tests = report["tests"]
        print(f"Repo:   {report['repo_root']}")
        print(f"Branch: {report['branch']} | HEAD: {report['head']}")
        tree_state = (
            "CLEAN" if report["clean_working_tree"] else f"DIRTY ({report['dirty_count']} entries)"
        )
        print(f"Tree:   {tree_state}")
        exp_str = (
            f" expires={vex.get('expires')} ({vex.get('days_until_expiry')}d)"
            if vex.get("expires")
            else ""
        )
        print(
            f"VEX:    {'IN SYNC' if vex.get('in_sync') else 'OUT OF SYNC'} "
            f"(live={vex.get('live_sha256', '')[:12]} policy={vex.get('policy_sha256', '')[:12]} "
            f"test={vex.get('test_vex_sha256', '')[:12]}{exp_str})"
        )
        print(
            f"Tests:  floor={tests['floor']}, coverage_floor={tests['coverage_floor']}"
            + (f", collected={tests['collected']}" if tests["collected"] is not None else "")
        )
        if report["touched_coverage_modules"]:
            print(f"CovHit: {', '.join(report['touched_coverage_modules'])}")
        if gpu.get("available"):
            gpu_summary = ", ".join(
                f"GPU{idx}:{d['free_mib']}/{d['total_mib']}MiB"
                for idx, d in sorted(gpu["gpus"].items())
            )
            vlm_ok = "OK" if gpu["local_vlm_headroom_ok_9000mib"] else "LOW"
            print(f"GPUs:   {gpu_summary} (local 4B VLM >=9000MiB: {vlm_ok})")
        else:
            print("GPUs:   nvidia-smi unavailable")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
