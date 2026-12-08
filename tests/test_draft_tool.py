"""draft_to_clipboard pins the draft in Kurek's clipboard history."""
from __future__ import annotations

import os

import actions.clipboard_tool as ct
import actions.draft_tool as dt


def test_draft_is_pinned_in_clipboard_history(monkeypatch):
    monkeypatch.setattr(dt, "_copy_to_system_clipboard", lambda _text: True)
    monkeypatch.setattr(dt.subprocess, "run", lambda *a, **k: None)  # no notify-send
    # Safety: the history file must live under the temp XDG_DATA_HOME, never the owner's real one.
    assert str(ct.ClipboardStore().filepath).startswith(os.environ["XDG_DATA_HOME"])
    dt.draft_to_clipboard({"text": "fix the login bug", "kind": "commit"})
    items = ct.ClipboardStore().items
    assert items, "draft did not reach clipboard history"
    assert items[0]["pinned"] is True
    assert items[0]["title"] == "Draft: commit"
    assert "fix the login bug" in items[0]["text"]


def test_draft_history_failure_is_logged_not_hidden(monkeypatch, capsys):
    monkeypatch.setattr(dt, "_copy_to_system_clipboard", lambda _text: True)
    monkeypatch.setattr(dt.subprocess, "run", lambda *a, **k: None)

    def boom(self, *a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(ct.ClipboardStore, "add_clip", boom)
    result = dt.draft_to_clipboard({"text": "x", "kind": "commit"})
    assert "disk full" in capsys.readouterr().out
    assert result  # the tool still returns its normal reply
