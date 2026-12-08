#!/usr/bin/env python3
"""Ratchet for ruff rules the tree does not satisfy yet (blind excepts and friends).

    python scripts/ruff_ratchet.py                 # whole tree: fail if any (rule, file) count went UP
    python scripts/ruff_ratchet.py FILE [FILE...]  # only these files (editor hook)
    python scripts/ruff_ratchet.py --strict        # CI: also fail when the baseline is stale-high
    python scripts/ruff_ratchet.py --update-baseline
    python scripts/ruff_ratchet.py --list          # print every current finding

The rules in RATCHET_RULES are NOT in pyproject.toml's `select`, so plain `ruff check .` stays green.
Here they are counted per (rule, file) and compared with scripts/ruff_baseline.json: a file may never
have more findings than its baseline. A deliberate new one needs an inline `# noqa: BLE001  <reason>`,
which ruff honours, so it shows up in review. Tests are not checked.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE_REL = "scripts/ruff_baseline.json"
RATCHET_RULES = "BLE001,S110,S112,PLW0603"


def run_ruff(root: Path, files: list[str] | None) -> list[dict]:
    cmd = [sys.executable, "-m", "ruff", "check", "--no-cache", "--force-exclude", "--exit-zero",
           "--select", RATCHET_RULES, "--extend-exclude", "tests",
           "--output-format", "json", *(files if files is not None else ["."])]
    r = subprocess.run(cmd, cwd=root, capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        raise SystemExit(f"ruff failed ({r.returncode}):\n{r.stdout}{r.stderr}")
    out = []
    for d in json.loads(r.stdout or "[]"):
        rel = Path(d["filename"]).resolve().relative_to(root).as_posix()
        out.append({"code": d["code"], "file": rel, "line": d["location"]["row"], "message": d["message"]})
    return out


def counts(findings: list[dict]) -> dict[str, dict[str, int]]:
    c: dict[str, Counter] = {}
    for f in findings:
        c.setdefault(f["code"], Counter())[f["file"]] += 1
    return {code: dict(sorted(per.items())) for code, per in sorted(c.items())}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="*")
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--update-baseline", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--root", default=str(ROOT))
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()
    baseline_path = root / BASELINE_REL
    files = None
    if a.files:
        files = []
        for f in a.files:
            try:
                files.append(Path(f).resolve().relative_to(root).as_posix())
            except ValueError:
                pass
        if not files:
            return 0

    findings = run_ruff(root, files)
    if a.list:
        for f in findings:
            print(f"{f['file']}:{f['line']}: {f['code']} {f['message']}")
        return 0
    if a.update_baseline:
        if files is not None:
            print("--update-baseline works on the whole tree only", file=sys.stderr)
            return 2
        baseline_path.write_text(json.dumps(counts(findings), indent=1) + "\n", encoding="utf-8")
        print(f"baseline written: {len(findings)} findings in {BASELINE_REL}")
        return 0

    base = json.loads(baseline_path.read_text(encoding="utf-8")) if baseline_path.exists() else {}
    now = counts(findings)
    bad = False
    for code, per_file in now.items():
        for path, n in per_file.items():
            allowed = base.get(code, {}).get(path, 0)
            if n > allowed:
                bad = True
                print(f"NEW {code}: {path} has {n}, baseline allows {allowed}", file=sys.stderr)
                for f in findings:
                    if f["code"] == code and f["file"] == path:
                        print(f"  {path}:{f['line']}: {code} {f['message']}", file=sys.stderr)
    if a.strict and files is None:
        for code, per_file in base.items():
            for path, allowed in per_file.items():
                n = now.get(code, {}).get(path, 0)
                if n < allowed:
                    bad = True
                    print(f"STALE {code}: {path} has {n}, baseline says {allowed}; "
                          f"run: python scripts/ruff_ratchet.py --update-baseline", file=sys.stderr)
    if not bad:
        print(f"ruff_ratchet OK ({len(findings)} baselined findings)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
