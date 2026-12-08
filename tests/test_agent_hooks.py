"""The agent PostToolUse hook: silent on clean files, exit 2 with the error on bad ones."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / ".claude" / "hooks" / "post_edit.py"
RUFF = str(ROOT / ".venv" / "bin" / "ruff") if (ROOT / ".venv" / "bin" / "ruff").exists() else shutil.which("ruff")


def _run(project: Path, file_path: str) -> subprocess.CompletedProcess:
    env = {"PATH": "/usr/bin:/bin", "CLAUDE_PROJECT_DIR": str(project), "KUREK_HOOK_RUFF": RUFF or ""}
    return subprocess.run([sys.executable, "-I", str(HOOK)], input=json.dumps({"tool_input": {"file_path": file_path}}),
                          capture_output=True, text=True, env=env, timeout=30)


@pytest.mark.skipif(not RUFF, reason="ruff not installed")
def test_unused_import_is_reported_to_the_agent(tmp_path: Path) -> None:
    f = tmp_path / "mod.py"
    f.write_text("import os\n", encoding="utf-8")
    r = _run(tmp_path, str(f))
    assert r.returncode == 2
    assert "F401" in r.stderr and "mod.py" in r.stderr


def test_syntax_error_is_reported(tmp_path: Path) -> None:
    f = tmp_path / "bad.py"
    f.write_text("def (:\n", encoding="utf-8")
    r = _run(tmp_path, str(f))
    assert r.returncode == 2 and "syntax error" in r.stderr


@pytest.mark.skipif(not RUFF, reason="ruff not installed")
def test_clean_file_is_silent(tmp_path: Path) -> None:
    f = tmp_path / "ok.py"
    f.write_text("X = 1\n", encoding="utf-8")
    r = _run(tmp_path, str(f))
    assert (r.returncode, r.stderr) == (0, "")


def test_ignores_non_python_and_outside_files(tmp_path: Path) -> None:
    (tmp_path / "notes.md").write_text("import os\n", encoding="utf-8")
    assert _run(tmp_path, str(tmp_path / "notes.md")).returncode == 0
    outside = tmp_path.parent / f"{tmp_path.name}-outside.py"
    outside.write_text("def (:\n", encoding="utf-8")
    try:
        assert _run(tmp_path, str(outside)).returncode == 0
    finally:
        outside.unlink()


def test_garbage_stdin_never_blocks(tmp_path: Path) -> None:
    r = subprocess.run([sys.executable, "-I", str(HOOK)], input="not json", capture_output=True, text=True,
                       env={"PATH": "/usr/bin:/bin", "CLAUDE_PROJECT_DIR": str(tmp_path)}, timeout=30)
    assert r.returncode == 0
