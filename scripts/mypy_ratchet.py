#!/usr/bin/env python3
"""Run mypy and fail only on errors that are NOT in the committed baseline.

    python scripts/mypy_ratchet.py                  # local: fail on new errors
    python scripts/mypy_ratchet.py --strict         # CI: also fail when the baseline is stale-high
    python scripts/mypy_ratchet.py --update-baseline
    python scripts/mypy_ratchet.py --list           # print every current error
    python scripts/mypy_ratchet.py -- --python-executable PATH   # extra args go to mypy

What is checked, and how strictly, is configured in pyproject.toml [tool.mypy].
This script adds two things mypy cannot do:
  * a baseline (scripts/mypy_baseline.json): errors counted per (file, code, message),
    never per line number, so unrelated edits that shift lines do not break it;
  * a hard zone: errors in STRICT_PATHS fail even if someone put them in the baseline,
    and --update-baseline refuses to record them.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE_REL = "scripts/mypy_baseline.json"
# Keep in step with the strict [[tool.mypy.overrides]] in pyproject.toml.
STRICT_PATHS = ("memory/", "core/rules.py", "core/proposals.py", "core/claim_gate.py")
MYPY_VERSION = "2.4.0"  # keep equal to the mypy pin in requirements-dev.txt


def mypy_command() -> list[str]:
    """mypy from this interpreter if installed (CI), else an isolated `uvx` run (never install into .venv)."""
    if importlib.util.find_spec("mypy") is not None:
        return [sys.executable, "-m", "mypy"]
    if shutil.which("uvx"):
        return ["uvx", f"mypy=={MYPY_VERSION}"]
    raise SystemExit(f"mypy is not installed and uvx is not on PATH; run: uvx mypy=={MYPY_VERSION} --version")


def run_mypy(root: Path, extra: list[str]) -> list[dict]:
    if "--python-executable" not in extra:
        extra = ["--python-executable", sys.executable, *extra]   # resolve imports from the interpreter running this script
    cmd = [*mypy_command(), "--output", "json", "--no-error-summary", *extra]
    r = subprocess.run(cmd, cwd=root, capture_output=True, text=True, timeout=600)
    errors = []
    for line in r.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        d = json.loads(line)
        if d.get("severity") == "error":
            errors.append(d)
    if not errors and r.returncode not in (0, 1):
        # mypy itself failed (bad config, crash): never report that as "no errors"
        raise SystemExit(f"mypy exited {r.returncode}:\n{r.stdout}{r.stderr}")
    return errors


def key(d: dict) -> str:
    return f"{d['file']}::{d.get('code') or 'misc'}::{d['message']}"


def is_strict(path: str) -> bool:
    return path.startswith(STRICT_PATHS)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    extra: list[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, extra = argv[:i], argv[i + 1:]
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--update-baseline", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--root", default=str(ROOT))
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()
    baseline_path = root / BASELINE_REL

    errors = run_mypy(root, extra)
    if a.list:
        for d in errors:
            print(f"{d['file']}:{d['line']}: [{d.get('code')}] {d['message']}")
        print(f"{len(errors)} errors", file=sys.stderr)
        return 0

    hard = [d for d in errors if is_strict(d["file"])]
    soft = [d for d in errors if not is_strict(d["file"])]
    now = Counter(key(d) for d in soft)

    if a.update_baseline:
        if hard:
            for d in hard:
                print(f"{d['file']}:{d['line']}: [{d.get('code')}] {d['message']}", file=sys.stderr)
            print("Refusing to baseline errors in the strict zone; fix them first.", file=sys.stderr)
            return 1
        baseline_path.write_text(json.dumps(dict(sorted(now.items())), indent=1) + "\n", encoding="utf-8")
        print(f"baseline written: {sum(now.values())} errors ({len(now)} distinct) in {BASELINE_REL}")
        return 0

    base = Counter(json.loads(baseline_path.read_text(encoding="utf-8"))) if baseline_path.exists() else Counter()
    bad = False
    for d in hard:
        bad = True
        print(f"STRICT {d['file']}:{d['line']}: [{d.get('code')}] {d['message']}", file=sys.stderr)
    seen: Counter = Counter()
    for d in soft:
        k = key(d)
        seen[k] += 1
        if seen[k] > base.get(k, 0):
            bad = True
            print(f"NEW {d['file']}:{d['line']}: [{d.get('code')}] {d['message']}", file=sys.stderr)
    if a.strict:
        for k, n in base.items():
            if now.get(k, 0) < n:
                bad = True
                print(f"STALE baseline entry ({n} -> {now.get(k, 0)}): {k}\n"
                      f"  run: python scripts/mypy_ratchet.py --update-baseline", file=sys.stderr)
    if not bad:
        print(f"mypy_ratchet OK ({sum(now.values())} baselined errors, 0 in the strict zone)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
