"""Retractions keep history but leave the prompt; Jev only proposes; Hermes is
read-only; recall over the daily logs is ranked and safe against FTS syntax."""
from __future__ import annotations

import ast
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from actions import memory_tool
from core import proposals
from memory import ledger, reference

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def no_jev(monkeypatch):
    monkeypatch.setattr(memory_tool, "_triage_with_jev", lambda k, v: None)


# -- ledger.retract ---------------------------------------------------------

def test_retract_hides_target_and_itself_from_the_prompt():
    keep = ledger.append("fact", "home_city: Koper", "manage_memory call", key="home_city")
    gone = ledger.append("fact", "terminal: Velocity", "manage_memory call", key="terminal")
    rid = ledger.retract(gone, "void entry", "manage_memory call")

    block = ledger.prompt_block(6000)
    assert f"#{keep}]" in block
    assert "Velocity" not in block and "void entry" not in block
    active = {r["id"]: r["kind"] for r in ledger.active()}
    assert active.get(rid) == "retract" and gone not in active


def test_ledger_is_still_append_only():
    mid = ledger.append("fact", "a: b", "manage_memory call")
    ledger.retract(mid, "wrong", "manage_memory call")
    conn = sqlite3.connect(ledger.DB_PATH)
    for sql in ("UPDATE ledger SET text='x'", "DELETE FROM ledger"):
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute(sql)
    conn.close()


def test_retract_missing_or_already_superseded_raises():
    with pytest.raises(ledger.LedgerError):
        ledger.retract(999, "nope", "manage_memory call")
    old = ledger.append("fact", "terminal: foot", "manage_memory call", key="terminal")
    ledger.append("fact", "terminal: Ghostty", "manage_memory call", key="terminal")
    with pytest.raises(ledger.LedgerError):
        ledger.retract(old, "again", "manage_memory call")


def test_retract_needs_reason_and_source():
    mid = ledger.append("fact", "a: b", "manage_memory call")
    with pytest.raises(ledger.LedgerError):
        ledger.retract(mid, "  ", "manage_memory call")


# -- manage_memory ----------------------------------------------------------

def test_forget_through_the_tool():
    out = memory_tool.manage_memory({"action": "remember", "category": "preferences",
                                     "key": "bikes", "value": "dislikes bicycles"})
    mid = int(re.search(r"#(\d+)", out).group(1))
    assert memory_tool.manage_memory({"action": "forget", "replaces": mid}) == f"Forgot memory #{mid}."
    assert "bicycles" not in ledger.prompt_block(6000)
    recalled = memory_tool.manage_memory({"action": "recall", "query": "forgotten"})
    assert f"[Retracted #{mid}]" in recalled
    assert "forget" in memory_tool.TOOL["parameters"]["properties"]["action"]["enum"]


def test_forget_without_id_saves_nothing():
    assert "#id" in memory_tool.manage_memory({"action": "forget"})
    assert ledger.active() == []


@pytest.mark.parametrize("category,kind", [
    ("preferences", "preference"), ("identity", "fact"), ("projects", "fact"),
    ("relationships", "fact"), ("wishes", "preference"), ("notes", "note"),
])
def test_category_maps_to_one_kind(category, kind):
    memory_tool.manage_memory({"action": "remember", "category": category, "key": "k", "value": category})
    assert ledger.active()[-1]["kind"] == kind


def test_remember_leaves_hermes_untouched(tmp_path, monkeypatch):
    hermes = tmp_path / "hermes"
    hermes.mkdir()
    (hermes / "MEMORY.md").write_text("original\n")
    monkeypatch.setattr(reference, "resolve_hermes_memory_dirs", lambda: [hermes])
    memory_tool.manage_memory({"action": "remember", "key": "coffee", "value": "black"})
    assert (hermes / "MEMORY.md").read_text() == "original\n"


# -- Jev triage only proposes ----------------------------------------------

def _fake_typesafe(kind: str, salience: float, noul: float):
    answers = {
        "is_durable": SimpleNamespace(noul=noul),
        "kind": SimpleNamespace(choice=kind),
        "salience": SimpleNamespace(score=salience, confidence=0.9),
    }

    class Client:
        made: list[dict] = []

        def __init__(self, **kw):
            Client.made.append(kw)

        def system_one(self, **_kw):
            return SimpleNamespace(answers=answers)

    q = lambda **kw: kw  # noqa: E731
    return SimpleNamespace(TypeSafeClient=Client, Noul=q, Choice=q, Score=q)


def test_jev_triage_proposes_and_never_writes_the_ledger(tmp_path, monkeypatch):
    import kurek_daemon as daemon
    import memory.config_manager as cm

    monkeypatch.setitem(sys.modules, "typesafe_sdk", _fake_typesafe("fact", 2.0, 0.9))
    monkeypatch.setenv("TYPESAFE_API_KEY", "test")
    monkeypatch.setattr(cm, "load_api_keys", lambda *a, **k: None)
    props = tmp_path / "proposals.md"
    monkeypatch.setattr(proposals, "PROPOSALS_PATH", props)

    engine = object.__new__(daemon.KurekEngine)
    engine._consolidate_with_jev("I always use Ghostty as my terminal.")
    assert ledger.active() == []
    assert "Ghostty" in props.read_text()


_LEDGER_WRITERS = {"append", "retract"}


def _dotted(node: ast.AST) -> str:
    """'a.b.c' for a Name/Attribute chain, '' for anything else."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join([node.id, *reversed(parts)]) if isinstance(node, ast.Name) else ""


def _ledger_write_sites(source: str) -> list[str]:
    """Every way the source can call memory.ledger.append/retract, whatever the import alias."""
    tree = ast.parse(source)
    names: set[str] = set()   # dotted names that refer to the ledger module
    sites: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for a in node.names:
                if mod == "memory" and a.name == "ledger":
                    names.add(a.asname or "ledger")
                elif mod == "memory.ledger" and (a.name in _LEDGER_WRITERS or a.name == "*"):
                    sites.append(f"line {node.lineno}: from memory.ledger import {a.name}")
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.name == "memory.ledger":
                    names.add(a.asname or "memory.ledger")
        elif isinstance(node, ast.Constant) and node.value == "memory.ledger":
            sites.append(f"line {node.lineno}: dynamic import of memory.ledger")
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in _LEDGER_WRITERS and _dotted(node.value) in names:
            sites.append(f"line {node.lineno}: {_dotted(node.value)}.{node.attr}")
    return sites


def test_daemon_never_writes_the_ledger():
    assert _ledger_write_sites((ROOT / "kurek_daemon.py").read_text()) == []


@pytest.mark.parametrize("source", [
    "from memory import ledger\nledger.append('fact', 'x', 's')\n",
    "from memory import ledger as L\nL.append('fact', 'x', 's')\n",
    "import memory.ledger as led\nled.retract(1, 'r', 's')\n",
    "import memory.ledger\nmemory.ledger.append('fact', 'x', 's')\n",
    "from memory.ledger import append as add\n",
    "import importlib\nimportlib.import_module('memory.ledger')\n",
])
def test_ledger_write_detector_sees_aliased_writers(source):
    assert _ledger_write_sites(source)


def test_ledger_write_detector_ignores_reads_and_list_appends():
    assert _ledger_write_sites("from memory import ledger\nledger.active()\nxs = []\nxs.append(1)\n") == []


# -- recall over the daily logs --------------------------------------------

@pytest.fixture
def logs(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "memory").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    log = home / "memory" / "2026-10-01.md"
    log.write_text(
        "\n### [10:00:00] turn\n**User:** the app crashed on rotate\n**Kurek:** noted\n"
        "\n### [11:00:00] turn\n**User:** start the timer\n**Kurek:** started\n"
    )
    return log


def _daily_hits(query: str) -> list[str]:
    return memory_tool._search_daily_logs(memory_tool._keywords(query))


def test_recall_matches_word_forms(logs):
    hits = _daily_hits("crash")
    assert hits and "crashed on rotate" in hits[0] and "[Said on 2026-10-01]" in hits[0]


def test_recall_does_not_match_inside_words(logs):
    assert not any("timer" in h for h in _daily_hits("art"))
    assert memory_tool._score("start the timer", {"art"}) == 0
    assert memory_tool._score("it crashed", {"crash"}) == 1


def test_recall_reindexes_changed_and_deleted_logs(logs):
    assert _daily_hits("crash")
    with logs.open("a") as f:
        f.write("\n### [12:00:00] turn\n**User:** the gradle build broke\n**Kurek:** ok\n")
    os.utime(logs, (time.time() + 5, time.time() + 5))
    assert any("gradle" in h for h in _daily_hits("gradle"))
    logs.unlink()
    assert _daily_hits("crash") == []


def test_recall_query_cannot_inject_fts_syntax(logs):
    for nasty in ['" OR * NEAR(', 'crash"', "NOT AND", "col:crash", "^crash*"]:
        memory_tool._search_daily_logs(memory_tool._keywords(nasty) | {nasty})


def test_prompt_shows_where_each_memory_came_from():
    ledger.append("fact", "terminal: Ghostty", "Alan's correction via Claude Code 2026-10-30", key="terminal")
    ledger.append("preference", "coffee: black", "manage_memory call 2026-10-31", key="coffee")
    ledger.append("fact", "city: Koper", "daily/2026-10-01.md (jev:2.0)", key="city")
    block = ledger.prompt_block(6000)
    assert "set by the user) terminal: Ghostty" in block
    assert "said in chat) coffee: black" in block
    assert "inferred from chat) city: Koper" in block
    assert "'set by the user' were confirmed by the user outside the chat" in block



def test_jev_client_uses_the_liquid_key_and_model_on_the_liquid_server(monkeypatch):
    import memory.config_manager as cm

    fake = _fake_typesafe("fact", 2.0, 0.9)
    monkeypatch.setitem(sys.modules, "typesafe_sdk", fake)
    monkeypatch.setattr(cm, "load_api_keys", lambda *a, **k: None)

    assert cm.typesafe_client() is None  # no key at all: Jev triage stays off

    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-key")
    monkeypatch.setenv("LIQUID_API_KEY", "liquid-key")
    cm.typesafe_client()
    assert fake.TypeSafeClient.made[-1] == {"api_key": "ts-key"}  # default server: the TypeSafe key

    monkeypatch.setenv("TYPESAFE_BASE_URL", "https://api.liquid.ai")
    monkeypatch.setenv("TYPESAFE_MODEL", "d1.2-ultra")
    cm.typesafe_client()
    assert fake.TypeSafeClient.made[-1] == {"api_key": "liquid-key", "model": "d1.2-ultra"}

    monkeypatch.setenv("TYPESAFE_DEFAULT_MODEL", "d1")
    monkeypatch.delenv("LIQUID_API_KEY")
    cm.typesafe_client()
    assert fake.TypeSafeClient.made[-1] == {"api_key": "ts-key", "model": "d1"}  # no Liquid key: fall back
