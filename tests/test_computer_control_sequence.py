"""Tests for DeskDive-inspired step reduction in computer_control and _hypr."""
from __future__ import annotations

import json
import subprocess

from actions import _hypr, computer_control as cc


def test_active_window_info_parses_hyprctl_and_handles_empty(monkeypatch):
    payload = json.dumps({
        "address": "0x1234",
        "class": "firefox",
        "initialClass": "firefox",
        "title": "Docs - Firefox",
        "initialTitle": "Mozilla Firefox",
        "workspace": {"id": 2, "name": "2"},
    })
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, stdout=payload, stderr=""),
    )
    info = _hypr.active_window_info()
    assert info is not None
    assert info["address"] == "0x1234"
    assert info["workspace_id"] == 2
    assert _hypr.window_matches(info, "firefox") is True
    assert _hypr.window_matches(info, "Docs") is True
    assert _hypr.window_matches(info, "ghostty") is False

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, stdout="{}", stderr=""),
    )
    assert _hypr.active_window_info() is None


def test_window_state_and_verify_os(monkeypatch):
    active = {
        "address": "0xaaa",
        "class": "com.mitchellh.ghostty",
        "title": "fish",
        "workspace": 1,
    }
    clients = [
        {"class": "com.mitchellh.ghostty", "title": "fish", "workspace": {"id": 1}},
        {"class": "firefox", "title": "GitHub", "workspace": {"id": 2}},
    ]
    monkeypatch.setattr(cc, "active_window_info", lambda: active)
    monkeypatch.setattr(cc, "list_clients", lambda: clients)

    state = cc.computer_control({"action": "window_state"})
    assert "com.mitchellh.ghostty" in state
    assert "GitHub" in state

    monkeypatch.setattr(cc, "_press", lambda k: f"Pressed: {k}")
    ok_out = cc.computer_control({"action": "press", "key": "enter", "verify_os": True})
    assert "Pressed: enter" in ok_out and "[verify_os: active=com.mitchellh.ghostty" in ok_out

    mismatch_out = cc.computer_control({
        "action": "press",
        "key": "enter",
        "expected_window": "firefox",
    })
    assert "[verify_mismatch: expected='firefox'" in mismatch_out


def test_sequence_batches_steps_and_aborts_on_focus_shift(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(cc, "_click", lambda x, y, b="left", c=1: calls.append(f"click:{x},{y}") or "clicked")
    monkeypatch.setattr(cc, "_type", lambda text: calls.append(f"type:{text}") or "typed")
    monkeypatch.setattr(cc, "_press", lambda key: calls.append(f"press:{key}") or "pressed")

    win_a = {"address": "0x1", "class": "firefox", "title": "Form", "workspace": 1}
    monkeypatch.setattr(cc, "active_window_info", lambda: win_a)

    out = cc.computer_control({
        "action": "sequence",
        "expected_window": "firefox",
        "steps": [
            {"action": "click", "x": 100, "y": 200},
            {"action": "type", "text": "hello"},
            {"action": "press", "key": "enter"},
        ],
    })
    assert calls == ["click:100,200", "type:hello", "press:enter"]
    assert "[verify_os: active=firefox" in out

    # Now simulate focus shifting away before step 2
    calls.clear()
    win_b = {"address": "0x2", "class": "discord", "title": "Chat", "workspace": 3}
    states = iter([win_a, win_a, win_b])
    monkeypatch.setattr(cc, "active_window_info", lambda: next(states, win_b))

    aborted = cc.computer_control({
        "action": "sequence",
        "steps": [
            {"action": "click", "x": 10, "y": 20},
            {"action": "type", "text": "secret"},
        ],
    })
    assert calls == ["click:10,20"]
    assert "Sequence aborted at step 2 (type)" in aborted


def test_sequence_rejects_empty_and_nested():
    assert "non-empty" in cc.computer_control({"action": "sequence", "steps": []})
    assert "nested" in cc.computer_control({
        "action": "sequence",
        "steps": [{"action": "sequence", "steps": []}],
    })
