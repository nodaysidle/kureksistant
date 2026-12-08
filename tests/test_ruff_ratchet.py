"""scripts/ruff_ratchet.py: a (rule, file) count may never go up; ruff itself is never started."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ruff_ratchet", ROOT / "scripts" / "ruff_ratchet.py")
rr = importlib.util.module_from_spec(_spec)
sys.modules["ruff_ratchet"] = rr
_spec.loader.exec_module(rr)


def hit(code, file, line=1):
    return {"code": code, "file": file, "line": line, "message": "m"}


def run(monkeypatch, tmp_path, findings, *args):
    """Run main() against canned ruff output."""
    monkeypatch.setattr(rr, "run_ruff", lambda root, files: findings)
    return rr.main(["--root", str(tmp_path), *args])


def baseline(tmp_path):
    return json.loads((tmp_path / "scripts" / "ruff_baseline.json").read_text())


def test_baseline_cycle(monkeypatch, tmp_path, capsys):
    (tmp_path / "scripts").mkdir()
    old = [hit("BLE001", "actions/a.py", 3), hit("BLE001", "actions/a.py", 9), hit("S110", "core/b.py")]
    assert run(monkeypatch, tmp_path, old) == 1                     # no baseline yet: all NEW
    assert run(monkeypatch, tmp_path, old, "--update-baseline") == 0
    assert baseline(tmp_path) == {"BLE001": {"actions/a.py": 2}, "S110": {"core/b.py": 1}}
    assert run(monkeypatch, tmp_path, old, "--strict") == 0
    moved = [hit("BLE001", "actions/a.py", 40), hit("BLE001", "actions/a.py", 90), hit("S110", "core/b.py", 7)]
    assert run(monkeypatch, tmp_path, moved, "--strict") == 0       # line numbers do not matter
    capsys.readouterr()
    assert run(monkeypatch, tmp_path, old + [hit("BLE001", "actions/a.py", 50)]) == 1
    assert "NEW BLE001: actions/a.py has 3, baseline allows 2" in capsys.readouterr().err
    assert run(monkeypatch, tmp_path, old + [hit("S112", "core/b.py")]) == 1      # new rule in a known file
    assert run(monkeypatch, tmp_path, old + [hit("BLE001", "core/new.py")]) == 1   # new file
    assert run(monkeypatch, tmp_path, old[:2]) == 0                 # fixing one is fine...
    assert run(monkeypatch, tmp_path, old[:2], "--strict") == 1     # ...but --strict wants the baseline lowered


def test_file_arguments_check_only_those_files(monkeypatch, tmp_path):
    (tmp_path / "scripts").mkdir()
    assert run(monkeypatch, tmp_path, [hit("BLE001", "a.py")], "--update-baseline") == 0
    worse = [hit("BLE001", "a.py"), hit("BLE001", "a.py", 2)]
    assert run(monkeypatch, tmp_path, worse, str(tmp_path / "a.py")) == 1
    assert run(monkeypatch, tmp_path, worse, str(tmp_path / "a.py"), "--update-baseline") == 2
    assert run(monkeypatch, tmp_path, worse, "/somewhere/else.py") == 0            # outside the repo: ignored
