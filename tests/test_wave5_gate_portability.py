"""Wave 5 (D-402): CoverageTracer isolation, tracer portability, and CI workflow contracts."""

from __future__ import annotations

import cProfile
import re
import sys
import tomllib
from pathlib import Path
from types import FrameType
from typing import Any

import pytest

from hawedit.gate import CoverageTracer

ROOT = Path(__file__).resolve().parents[1]


def _write_and_exec_fixture(tmp_path: Path, *, trigger_target_branch: bool = False) -> Path:
    src_dir = tmp_path / "src" / "hawedit"
    nested_dir = src_dir / "v8"
    tests_dir = tmp_path / "tests"
    src_dir.mkdir(parents=True, exist_ok=True)
    nested_dir.mkdir(parents=True, exist_ok=True)
    tests_dir.mkdir(parents=True, exist_ok=True)

    target = src_dir / "render.py"
    target.write_text(
        "def compute(flag: bool) -> int:\n"
        "    total = 1\n"
        "    if flag:\n"
        "        total += 10\n"
        "        total += 20\n"
        "        total += 30\n"
        "    return total\n",
        encoding="utf-8",
    )

    impostor_test = tests_dir / "test_render.py"
    impostor_test.write_text(
        "a = 1\nb = 2\nc = 3\nd = 4\ne = 5\nf = 6\ng = 7\nh = 8\n",
        encoding="utf-8",
    )

    impostor_same_name = tests_dir / "render.py"
    impostor_same_name.write_text(
        "a = 1\nb = 2\nc = 3\nd = 4\ne = 5\nf = 6\ng = 7\nh = 8\n",
        encoding="utf-8",
    )

    impostor_nested = nested_dir / "render.py"
    impostor_nested.write_text(
        "a = 1\nb = 2\nc = 3\nd = 4\ne = 5\nf = 6\ng = 7\nh = 8\n",
        encoding="utf-8",
    )

    for impostor in (impostor_test, impostor_same_name, impostor_nested):
        ns: dict[str, Any] = {}
        exec(compile(impostor.read_text(encoding="utf-8"), str(impostor), "exec"), ns)

    target_ns: dict[str, Any] = {}
    exec(compile(target.read_text(encoding="utf-8"), str(target), "exec"), target_ns)
    result = target_ns["compute"](trigger_target_branch)
    assert result == (61 if trigger_target_branch else 1)
    return src_dir


def test_coverage_tracer_ignores_test_files_and_same_basename_elsewhere(tmp_path: Path) -> None:
    """`tests/test_render.py`, `tests/render.py`, and `src/hawedit/v8/render.py` must never
    credit executable lines toward `src/hawedit/render.py`."""
    src_dir = tmp_path / "src" / "hawedit"
    src_dir.mkdir(parents=True)
    tracer = CoverageTracer(("render.py",), src_dir=src_dir)
    tracer.start()
    try:
        _write_and_exec_fixture(tmp_path, trigger_target_branch=False)
    finally:
        tracer.stop()

    covered = tracer.covered_lines["render.py"]
    assert covered == {1, 2, 3, 7}, (
        f"unexpected covered lines (impostor contamination?): {sorted(covered)}"
    )
    evidence = tracer.compute_evidence(tmp_path)
    # CPython 3.11/3.12 co_lines() includes synthetic line 0 (RESUME) plus lines 1..7.
    assert evidence.by_module["render.py"] == (4, 8)


def test_coverage_tracer_settrace_fallback_isolates_and_restores_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Python 3.11 fallback (`sys.settrace`) must also isolate exact target paths and restore
    any previously active trace function on `stop()`."""
    monkeypatch.delattr(sys, "monitoring", raising=False)
    src_dir = tmp_path / "src" / "hawedit"
    src_dir.mkdir(parents=True)

    def sentinel(frame: FrameType, event: str, arg: Any) -> Any:
        return None

    original_trace = sys.gettrace()
    sys.settrace(sentinel)
    try:
        tracer = CoverageTracer(("render.py",), src_dir=src_dir)
        tracer.start()
        try:
            _write_and_exec_fixture(tmp_path, trigger_target_branch=False)
        finally:
            tracer.stop()
        assert sys.gettrace() is sentinel
    finally:
        sys.settrace(original_trace)

    covered = tracer.covered_lines["render.py"]
    assert covered == {1, 2, 3, 7}
    assert tracer.compute_evidence(tmp_path).by_module["render.py"] == (4, 8)


def test_coverage_tracer_monitoring_survives_sys_settrace_clear(tmp_path: Path) -> None:
    """On Python 3.12+, PEP 669 `sys.monitoring` uses its own tool ID and is unaffected when
    code under test calls `sys.settrace(None)`."""
    src_dir = tmp_path / "src" / "hawedit"
    src_dir.mkdir(parents=True)
    original_trace = sys.gettrace()
    tracer = CoverageTracer(("render.py",), src_dir=src_dir)
    tracer.start()
    try:
        if getattr(sys, "monitoring", None) is not None:
            sys.settrace(None)
        _write_and_exec_fixture(tmp_path, trigger_target_branch=True)
    finally:
        tracer.stop()
        sys.settrace(original_trace)

    assert tracer.covered_lines["render.py"] == {1, 2, 3, 4, 5, 6, 7}
    evidence = tracer.compute_evidence(tmp_path)
    assert evidence.by_module["render.py"] == (7, 8)


def test_coverage_tracer_stop_restarts_monitoring_events_for_subsequent_profiler(
    tmp_path: Path,
) -> None:
    """`CoverageTracer.stop()` must call `sys.monitoring.restart_events()` after freeing its
    tool ID so later PEP 669 consumers (e.g. `cProfile` reusing `PROFILER_ID`) are not blinded
    by stale `DISABLE` bits."""
    mon: Any = getattr(sys, "monitoring", None)
    if mon is None:
        return

    src_dir = tmp_path / "src" / "hawedit"
    src_dir.mkdir(parents=True)

    def probe_fn(x: int) -> int:
        return x * 2 + 1

    claimed_by_test: list[int] = []
    try:
        # Occupy COVERAGE_ID, 3, and 4 so CoverageTracer claims PROFILER_ID.
        for candidate in (mon.COVERAGE_ID, 3, 4):
            if mon.get_tool(candidate) is None:
                mon.use_tool_id(candidate, f"test-occupy-{candidate}")
                claimed_by_test.append(candidate)

        tracer = CoverageTracer(("render.py",), src_dir=src_dir)
        tracer.start()
        try:
            assert tracer._monitoring_tool_id == mon.PROFILER_ID
            assert probe_fn(20) == 41
        finally:
            tracer.stop()

        profiler = cProfile.Profile()
        profiler.enable()
        try:
            assert probe_fn(21) == 43
        finally:
            profiler.disable()

        seen_codes = {entry.code for entry in profiler.getstats()}
        assert probe_fn.__code__ in seen_codes, (
            "cProfile recorded 0 calls for probe_fn after CoverageTracer.stop() — "
            "stale PEP 669 DISABLE state leaked past free_tool_id()"
        )
    finally:
        for tid in claimed_by_test:
            mon.free_tool_id(tid)


def test_coverage_tracer_supports_explicit_src_dir_and_subpackage_target_names(
    tmp_path: Path,
) -> None:
    """Explicit `src_dir` outside `project_root/src/hawedit` and subpackage `target_names`
    (e.g. `v8/render.py`) must both trace and compute evidence accurately."""
    custom_src = tmp_path / "custom_pkg"
    subpkg = custom_src / "v8"
    other_dir = tmp_path / "tests"
    subpkg.mkdir(parents=True)
    other_dir.mkdir(parents=True)

    target = subpkg / "render.py"
    target.write_text(
        "def compute(flag: bool) -> int:\n"
        "    total = 1\n"
        "    if flag:\n"
        "        total += 10\n"
        "        total += 20\n"
        "        total += 30\n"
        "    return total\n",
        encoding="utf-8",
    )
    impostor = other_dir / "render.py"
    impostor.write_text("a = 1\nb = 2\nc = 3\nd = 4\ne = 5\nf = 6\n", encoding="utf-8")

    tracer = CoverageTracer(("v8/render.py",), src_dir=custom_src)
    tracer.start()
    try:
        exec(compile(impostor.read_text(encoding="utf-8"), str(impostor), "exec"), {})
        ns: dict[str, Any] = {}
        exec(compile(target.read_text(encoding="utf-8"), str(target), "exec"), ns)
        assert ns["compute"](False) == 1
    finally:
        tracer.stop()

    assert tracer.covered_lines["v8/render.py"] == {1, 2, 3, 7}
    # `tmp_path / "src" / "hawedit"` intentionally does not exist;
    # compute_evidence must honor explicit src_dir.
    evidence = tracer.compute_evidence(tmp_path)
    assert evidence.by_module["v8/render.py"] == (4, 8)


def test_coverage_tracer_does_not_cache_relative_filename_across_chdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Relative `co_filename` strings must not be cached across working-directory changes."""
    src_dir = tmp_path / "src" / "hawedit"
    other_dir = tmp_path / "other"
    src_dir.mkdir(parents=True)
    other_dir.mkdir(parents=True)

    (other_dir / "render.py").write_text("x = 1\n", encoding="utf-8")
    (src_dir / "render.py").write_text("x = 1\ny = 2\n", encoding="utf-8")

    tracer = CoverageTracer(("render.py",), src_dir=src_dir)
    monkeypatch.chdir(other_dir)
    assert tracer._resolve_filename("render.py") is None
    monkeypatch.chdir(src_dir)
    assert tracer._resolve_filename("render.py") == "render.py"


def test_gate_workflow_linux_ci_portability() -> None:
    """Linux CI jobs must enforce least-privilege permissions, full git history (`fetch-depth: 0`),
    `persist-credentials: false`, sufficient timeout (>= 45m), and guarded unprivileged userns
    enablement before `scripts/verify.sh` (D-402)."""
    workflow = (ROOT / ".github" / "workflows" / "gate.yml").read_text(encoding="utf-8")
    header = workflow.split("jobs:\n", 1)[0]
    assert "permissions:\n  contents: read" in header, (
        "gate.yml must declare top-level least-privilege permissions"
    )

    py312_job = workflow.split("  python-312-compat:\n", 1)[1].split("\n  wsl-asr-security:\n", 1)[
        0
    ]
    gate_job = workflow.split("\n  gate:\n", 1)[1]

    for job_name, body in (("python-312-compat", py312_job), ("gate", gate_job)):
        timeout_match = re.search(r"timeout-minutes:\s*(\d+)", body)
        assert timeout_match is not None, f"{job_name} missing timeout-minutes"
        assert int(timeout_match.group(1)) >= 45, (
            f"{job_name} timeout-minutes={timeout_match.group(1)} is below 45"
        )
        assert "fetch-depth: 0" in body, f"{job_name} checkout must set fetch-depth: 0"
        assert "persist-credentials: false" in body, (
            f"{job_name} checkout must set persist-credentials: false"
        )
        guard_check = "[ -e /proc/sys/kernel/apparmor_restrict_unprivileged_userns ]"
        sysctl_cmd = "sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0"
        assert guard_check in body, f"{job_name} missing AppArmor sysctl existence guard"
        assert sysctl_cmd in body, f"{job_name} missing AppArmor userns sysctl"
        assert body.index(sysctl_cmd) < body.index("bash scripts/verify.sh"), (
            f"{job_name} must enable unprivileged userns before running scripts/verify.sh"
        )


def test_release_workflow_smoke_checks_all_pyproject_scripts_and_vazirmatn() -> None:
    """`release.yml`'s `smoke-release` job must smoke-test the exact set of console scripts
    declared in `pyproject.toml` and verify bundled `Vazirmatn.ttf` (D-402)."""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    declared_scripts = set(pyproject["project"]["scripts"].keys())
    assert len(declared_scripts) >= 16

    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    smoke = workflow.split("\n  smoke-release:\n", 1)[1].split("\n  attest-release:\n", 1)[0]
    assert 'FONTS_DIR / "Vazirmatn.ttf"' in smoke

    loop_match = re.search(r"for command in \\\n(.*?)\n\s+do\b", smoke, re.DOTALL)
    assert loop_match is not None, "could not find smoke command loop in release.yml"
    smoked_scripts = {
        token.rstrip("\\").strip()
        for token in loop_match.group(1).split()
        if token.rstrip("\\").strip()
    }
    assert smoked_scripts == declared_scripts, (
        f"release.yml smoke-release scripts differ from pyproject.toml: "
        f"missing={sorted(declared_scripts - smoked_scripts)}, "
        f"extra={sorted(smoked_scripts - declared_scripts)}"
    )
