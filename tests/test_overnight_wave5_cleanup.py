"""Regression tests for Overnight Wave 5: read-only-safe rmtree consolidation."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from hawedit.atomic_fs import rmtree_readonly_safe


def test_rmtree_readonly_safe_cleans_0o444_staged_files_and_dirs(tmp_path: Path) -> None:
    staged = tmp_path / "staged"
    nested = staged / "sub"
    nested.mkdir(parents=True)
    ro_file = nested / "artifact.json"
    ro_file.write_text('{"ok": true}\n', encoding="utf-8")
    os.chmod(ro_file, stat.S_IREAD)
    os.chmod(nested, stat.S_IREAD)

    rmtree_readonly_safe(staged)
    assert not staged.exists()

    # Idempotent on already-absent path
    rmtree_readonly_safe(staged)
