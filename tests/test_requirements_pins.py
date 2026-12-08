"""requirements.lock covers requirements.txt, and CI's dev tools are pinned exactly."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;#]+)")


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _lines(path: Path) -> list[str]:
    return [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")]


def _lock_pins() -> dict[str, str]:
    pins = {}
    for ln in _lines(ROOT / "requirements.lock"):
        m = PIN.match(ln)
        assert m, f"requirements.lock: not an exact pin: {ln!r}"
        pins[_norm(m.group(1))] = m.group(2)
    return pins


def test_lock_covers_every_runtime_requirement():
    pins = _lock_pins()
    for ln in _lines(ROOT / "requirements.txt"):
        name = _norm(re.split(r"[<>=!~\[; ]", ln, maxsplit=1)[0])
        assert name in pins, f"{name} is in requirements.txt but not pinned in requirements.lock"


def test_lock_carries_no_machine_paths():
    text = (ROOT / "requirements.lock").read_text(encoding="utf-8")
    assert "/tmp/" not in text and "/home/" not in text


def test_dev_tools_are_pinned_exactly():
    # CI installs requirements.lock plus this file; an unpinned tool would float with PyPI again.
    for ln in _lines(ROOT / "requirements-dev.txt"):
        if ln.startswith("-r "):
            continue
        assert PIN.match(ln), f"requirements-dev.txt: pin it with ==: {ln!r}"
