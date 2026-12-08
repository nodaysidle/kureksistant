"""Golden snapshots of everything Kurek sends a model as instructions.

Every prompt builder is run from fixed fixtures (temp HOME, one fixed rules file, one fixed memory,
a frozen clock) and compared with a committed file under tests/golden/. A prompt edit therefore
shows up as a diff in review. To accept an intended change:

    UPDATE_GOLDEN=1 OPENBLAS_NUM_THREADS=1 .venv/bin/python -m pytest -q -p no:cacheprovider tests/test_prompt_golden.py

then read `git diff tests/golden/` before committing. (The variable is not KUREK_-prefixed on
purpose: tests/conftest.py scrubs every KUREK_* name, and scripts/verify.sh runs under `env -i`, so
neither can ever update a golden by accident.)

Builders covered (found with `rg -n "You are Kurek|system_prompt|role.: .system"`):
  1. the text-path persona, kurek_daemon.KurekEngine._handle_text_query_inner (inline literal)
  2. core/context.build_messages (rules, vault anchor, memory, time, history, pinned rules)
  3. core/live_voice.instructions
  4. core/dream_cycle.execute_dream_cycle: the dream prompt and the proposal prompt
  5. core/auto_recall.recall_block: the block attached to a user message that points at the past
  6. the tool declarations the model is sent (always-sent tier, loader, live-voice subset)
"""
from __future__ import annotations

import ast
import hashlib
import importlib
import json
import os
import re
from datetime import date, datetime
from pathlib import Path

import pytest

import core.dream_cycle as dream_cycle
import core.proposals as proposals
import kurek_daemon as daemon
from core import auto_recall, context, live_voice, rules, tool_tiers
from memory import ledger, reference
from tests.test_stream_errors import _make_lite_engine

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = ROOT / "tests" / "golden"
UPDATING = os.environ.get("UPDATE_GOLDEN") == "1"
NOW = datetime(2026, 12, 8, 9, 30, 0)

RULES_TOML = (
    '[[rule]]\nid = "manners"\ntext = "Say hello in a friendly tone."\npin = true\n\n'
    '[[rule]]\nid = "terminal"\ntext = "Open terminals with xdg-terminal-exec."\n'
)
HERMES_USER = "Name: Tester\n§\nLikes tea\n"
CORE_MEMORY = "- editor: helix\n- city: Koper\n"
HISTORY = [
    {"role": "user", "content": "what is the capital of Australia", "ts": "2026-12-08T09:00:00"},
    {"role": "assistant", "content": "Canberra.", "ts": "2026-12-08T09:00:05"},
    {"role": "user", "content": "search it", "ts": "2026-12-08T09:01:00"},
    {"role": "assistant", "content": "Found two results.", "tools": ['web_search({"query": "canberra"})'],
     "ts": "2026-12-08T09:01:05"},
]


class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


def _view(text: str) -> str:
    """One sentence per line, so a diff shows the sentence that changed and not a 5000-character line.
    The footer carries the hash of the exact text, so a whitespace-only change is still caught."""
    body = re.sub(r"(?<=[.:?!]) (?=\S)", "\n", text)
    return f"{body}\n# exact-sha256: {hashlib.sha256(text.encode('utf-8')).hexdigest()}\n"


def _check(name: str, text: str) -> None:
    """Compare `text` with tests/golden/<name>, or rewrite it when UPDATE_GOLDEN=1."""
    assert str(ROOT) not in text and "/tmp/" not in text, "a temp or repo path leaked into the prompt"
    path = GOLDEN / name
    view = text if name.endswith(".json") else _view(text)  # JSON is kept exact and valid
    if UPDATING:
        GOLDEN.mkdir(exist_ok=True)
        path.write_text(view, encoding="utf-8")
        return
    assert path.exists(), f"{path} is missing. Create it with UPDATE_GOLDEN=1 (see this file's docstring)."
    assert view == path.read_text(encoding="utf-8"), (
        f"The prompt changed. If that is intended: UPDATE_GOLDEN=1 ... pytest tests/test_prompt_golden.py, "
        f"then review `git diff tests/golden/{name}`."
    )


@pytest.fixture
def fixed_world(tmp_path: Path, monkeypatch) -> Path:
    """HOME, rules, Hermes, memory, learned memory, projects and the clock, all fixed."""
    home = tmp_path / "home"
    (home / "dev" / "nodaysidle" / "alpha" / ".git").mkdir(parents=True)
    (home / "dev" / "nodaysidle" / "beta" / ".git").mkdir(parents=True)
    hermes = tmp_path / "hermes"
    hermes.mkdir()
    (hermes / "USER.md").write_text(HERMES_USER, encoding="utf-8")
    (home / "MEMORY.md").write_text(CORE_MEMORY, encoding="utf-8")
    rules_file = tmp_path / "rules.toml"
    rules_file.write_text(RULES_TOML, encoding="utf-8")

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(rules, "RULES_PATH", rules_file)
    monkeypatch.setattr(context, "PROJECTS_DIR", home / "dev" / "nodaysidle")
    monkeypatch.setattr(ledger, "DB_PATH", tmp_path / "ledger.db")
    monkeypatch.setattr(ledger, "datetime", _Clock)
    monkeypatch.setattr(daemon, "datetime", _Clock)
    monkeypatch.setattr(reference, "resolve_hermes_memory_dirs", lambda: [hermes])
    monkeypatch.setenv("KUREK_USER_NAME", "Tester")
    ledger.append("fact", "terminal: foot", "manage_memory call", key="terminal")
    ledger.append("preference", "likes dark themes.", "manage_memory call")
    return home


def _declarations() -> list[dict]:
    """Every actions/*.py TOOL as {name, description, parameters}, read from the source text so that
    nothing is imported (no display, no .env, no threads). A TOOL field that is a no-argument call is
    evaluated through the module (today: run.py's description, which depends on the environment)."""
    out = []
    for path in sorted((ROOT / "actions").glob("*.py")):
        if path.name.startswith("_"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        node = next((n.value for n in tree.body if isinstance(n, ast.Assign) and isinstance(n.value, ast.Dict)
                     and any(getattr(t, "id", None) == "TOOL" for t in n.targets)), None)
        if node is None:
            continue
        fields = {}
        for key, value in zip(node.keys, node.values):
            if key.value in ("name", "description", "parameters"):
                try:
                    fields[key.value] = ast.literal_eval(value)
                except ValueError:
                    # Only `tool_description()`-style calls are allowed: they run now, under this test's
                    # fixed environment, not at whatever import time an earlier test happened to have.
                    assert isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and not value.args, (
                        f"{path.name}: TOOL[{key.value!r}] is neither a literal nor a no-argument call")
                    fields[key.value] = getattr(importlib.import_module(f"actions.{path.stem}"), value.func.id)()
        out.append({"name": fields["name"], "description": fields.get("description", ""),
                    "parameters": fields.get("parameters", {})})
    return out


def _openai_tools() -> list[dict]:
    """What KurekEngine.__init__ builds from the registry's declarations (kurek_daemon.py,
    "Build OpenAI tool declarations for DeepSeek"). Keep in step with it."""
    tools = [{"type": "function", "function": {
        "name": d["name"], "description": d["description"],
        "parameters": daemon._normalize_json_schema(d["parameters"])}} for d in _declarations()]
    tools, deferred = tool_tiers.split(tools)
    if deferred:
        tools.append(tool_tiers.loader_tool(deferred))
    return tools


def _render(messages: list[dict]) -> str:
    """Readable text, so a diff shows the changed sentence and not an escaped JSON line."""
    return "".join(f"===== {m['role']} =====\n{m['content']}\n\n" for m in messages)


def _text_path(monkeypatch, tmp_path: Path) -> tuple[list[dict], list[dict]]:
    engine = _make_lite_engine(monkeypatch)
    monkeypatch.setattr(reference, "resolve_hermes_memory_dirs", lambda: [tmp_path / "hermes"])
    engine.history_file = tmp_path / "hist.json"
    engine.history = [dict(t) for t in HISTORY]
    engine.openai_tools = _openai_tools()
    seen: dict = {}

    def fake_stream(**kw):
        seen.update(kw)
        yield {"type": "done", "full_content": "ok"}

    monkeypatch.setattr(daemon, "stream_deepseek_sentences", fake_stream)
    engine.handle_text_query("What time is it?")
    return seen["messages"], seen["tools"]


def test_text_path_prompt_is_unchanged(fixed_world, monkeypatch, tmp_path) -> None:
    messages, _ = _text_path(monkeypatch, tmp_path)
    _check("prompt_text_path.txt", _render(messages))


def test_run_tool_line_for_both_shell_modes(fixed_world, monkeypatch) -> None:
    sandbox = daemon._run_tool_prompt_line()
    monkeypatch.setenv("KUREK_REMOTE_ALLOW_EXEC", "1")
    unrestricted = daemon._run_tool_prompt_line()
    assert sandbox != unrestricted
    _check("prompt_run_line.txt", f"--- sandboxed ---\n{sandbox}\n\n--- KUREK_REMOTE_ALLOW_EXEC=1 ---\n{unrestricted}\n")


def test_live_voice_instructions_are_unchanged(fixed_world, monkeypatch, tmp_path) -> None:
    talk, tools = live_voice.instructions(False), live_voice.instructions(True)
    monkeypatch.setattr(rules, "RULES_PATH", tmp_path / "no-rules.toml")
    bare = live_voice.instructions(True)
    assert "[USER RULES]" in talk and "[USER RULES]" not in bare
    _check("prompt_live_voice.txt",
           f"--- talk-only, with rules ---\n{talk}\n\n--- read-only tools, with rules ---\n{tools}\n\n"
           f"--- read-only tools, no rules ---\n{bare}\n")


def test_dream_cycle_prompts_are_unchanged(fixed_world, monkeypatch, tmp_path) -> None:
    dreams, memory = tmp_path / "dreams", tmp_path / "memory"
    memory.mkdir()
    (memory / "2026-12-07.md").write_text(
        "\n### [10:00:00] turn\n**User:** I switched my editor to helix.\n**Kurek:** Noted.\n", encoding="utf-8")
    monkeypatch.setattr(dream_cycle, "HOME", fixed_world)
    monkeypatch.setattr(dream_cycle, "DREAMS_DIR", dreams)
    monkeypatch.setattr(dream_cycle, "MEMORY_DIR", memory)
    monkeypatch.setattr(dream_cycle, "STATE_FILE", tmp_path / "ALIGNMENT_STATE.yaml")
    monkeypatch.setattr(proposals, "PROPOSALS_PATH", tmp_path / "kurek_proposed_rules.md")
    sent: list[str] = []
    replies = iter(["A quiet day of editing.", "NONE"])

    def fake_llm(**kw):
        sent.append(kw["messages"][0]["content"])
        return next(replies)

    monkeypatch.setattr("core.llm_client.query_deepseek", fake_llm)
    assert dream_cycle.execute_dream_cycle(day="2026-12-07")["status"] == "success"
    assert len(sent) == 2
    _check("prompt_dream_cycle.txt", f"--- dream prompt ---\n{sent[0]}\n--- proposal prompt ---\n{sent[1]}")


def test_recall_block_is_unchanged(fixed_world) -> None:
    (fixed_world / "memory").mkdir()
    (fixed_world / "memory" / "2026-12-07.md").write_text(
        "\n### [10:00:00] turn\n**User:** the phone app crashed when I rotate it\n**Kurek:** Noted.\n"
        "\n### [11:00:00] turn\n**User:** order pizza for tonight\n**Kurek:** Done.\n", encoding="utf-8")
    block = auto_recall.recall_block("what did I say yesterday about the phone app?", date(2026, 12, 8))
    assert block and block.startswith(auto_recall.HEADER)
    _check("prompt_recall_block.txt", block)


def test_tool_declarations_are_unchanged(fixed_world, monkeypatch, tmp_path) -> None:
    messages, tools = _text_path(monkeypatch, tmp_path)
    assert tools and tools[-1]["function"]["name"] == tool_tiers.LOADER
    assert len({t["function"]["name"] for t in tools}) == len(tools)
    _check("tools_text_path.json", json.dumps(tools, indent=1, ensure_ascii=False) + "\n")
    _check("tools_live_voice.json",
           json.dumps(live_voice.live_tools(_openai_tools()), indent=1, ensure_ascii=False) + "\n")


def test_golden_files_are_all_used() -> None:
    used = {"prompt_text_path.txt", "prompt_run_line.txt", "prompt_live_voice.txt",
            "prompt_dream_cycle.txt", "prompt_recall_block.txt", "tools_text_path.json", "tools_live_voice.json"}
    on_disk = {p.name for p in GOLDEN.glob("*")} if GOLDEN.exists() else set()
    assert on_disk <= used, f"stale golden file(s): {sorted(on_disk - used)}"


def test_update_mode_is_never_on_in_ci() -> None:
    assert not (UPDATING and os.environ.get("CI")), "UPDATE_GOLDEN=1 must not be set in CI"
