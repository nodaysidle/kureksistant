"""scripts/mypy_ratchet.py: only NEW mypy errors fail; the strict zone is never baselined."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("mypy_ratchet", ROOT / "scripts" / "mypy_ratchet.py")
mr = importlib.util.module_from_spec(_spec)
sys.modules["mypy_ratchet"] = mr
_spec.loader.exec_module(mr)


def err(file, line, code="assignment", msg="Incompatible types in assignment"):
    return {"file": file, "line": line, "code": code, "message": msg, "severity": "error"}


def run(monkeypatch, tmp_path, errors, *args):
    """Run main() against canned mypy output; mypy itself is never started."""
    monkeypatch.setattr(mr, "run_mypy", lambda root, extra: errors)
    return mr.main(["--root", str(tmp_path), *args])


def baseline(tmp_path):
    return json.loads((tmp_path / "scripts" / "mypy_baseline.json").read_text())


def test_is_strict_zone():
    assert mr.is_strict("memory/ledger.py")
    assert mr.is_strict("core/claim_gate.py")
    assert not mr.is_strict("core/timing.py")
    assert not mr.is_strict("actions/run.py")


def test_baseline_cycle(monkeypatch, tmp_path):
    (tmp_path / "scripts").mkdir()
    old = [err("actions/a.py", 10), err("actions/a.py", 20)]
    assert run(monkeypatch, tmp_path, old) == 1                    # no baseline yet: all NEW
    assert run(monkeypatch, tmp_path, old, "--update-baseline") == 0
    assert sum(baseline(tmp_path).values()) == 2
    assert run(monkeypatch, tmp_path, old, "--strict") == 0         # today's errors pass
    shifted = [err("actions/a.py", 15), err("actions/a.py", 99)]   # unrelated edits moved the lines
    assert run(monkeypatch, tmp_path, shifted, "--strict") == 0
    assert run(monkeypatch, tmp_path, old + [err("actions/a.py", 30)]) == 1   # a third identical error is NEW
    assert run(monkeypatch, tmp_path, old + [err("actions/b.py", 1)]) == 1    # a new file is NEW
    assert run(monkeypatch, tmp_path, old + [err("actions/a.py", 1, "arg-type", "other")]) == 1
    assert run(monkeypatch, tmp_path, old[:1]) == 0                 # fixing one is fine...
    assert run(monkeypatch, tmp_path, old[:1], "--strict") == 1     # ...but --strict wants the baseline lowered


def test_strict_zone_errors_always_fail_and_are_never_baselined(monkeypatch, tmp_path):
    (tmp_path / "scripts").mkdir()
    zone = [err("memory/ledger.py", 5, "return-value", "bad")]
    assert run(monkeypatch, tmp_path, zone, "--update-baseline") == 1
    assert not (tmp_path / "scripts" / "mypy_baseline.json").exists()
    (tmp_path / "scripts" / "mypy_baseline.json").write_text(json.dumps({"memory/ledger.py::return-value::bad": 1}))
    assert run(monkeypatch, tmp_path, zone) == 1                    # a hand-edited baseline cannot hide it
