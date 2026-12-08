#!/usr/bin/env python3
"""Claude Code PostToolUse hook: check the one .py file an agent just edited.

Exit 0 = fine (or not a Python file in this repo). Exit 2 = stderr goes back to the agent.
Runs ruff, a compile check and, when present, scripts/lint_rules.py. Target: well under 2 s.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


def _project() -> Path:
    return Path(os.environ.get("CLAUDE_PROJECT_DIR") or Path(__file__).resolve().parents[2]).resolve()


def _ruff(project: Path) -> str | None:
    override = os.environ.get("KUREK_HOOK_RUFF")
    if override:
        return override
    venv = project / ".venv" / "bin" / "ruff"
    return str(venv) if venv.exists() else shutil.which("ruff")


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        return 0
    raw = (data.get("tool_input") or {}).get("file_path") or ""
    if not raw.endswith(".py"):
        return 0
    project = _project()
    path = Path(raw).resolve()
    if not path.is_file() or not path.is_relative_to(project):
        return 0

    problems: list[str] = []
    try:
        compile(path.read_bytes(), str(path), "exec")
    except SyntaxError as e:
        problems.append(f"syntax error: {e}")

    ruff = _ruff(project)
    if ruff and not problems:
        r = subprocess.run([ruff, "check", "--quiet", "--no-cache", str(path)], cwd=project,
                           capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            problems.append((r.stdout + r.stderr).strip())

    linter = project / "scripts" / "lint_rules.py"
    if linter.exists() and not problems:
        r = subprocess.run([sys.executable, str(linter), str(path)], cwd=project,
                           capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            problems.append((r.stdout + r.stderr).strip())

    if problems:
        rel = path.relative_to(project)
        print(f"[post-edit] {rel} has problems; fix them before going on:\n" + "\n".join(problems),
              file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
