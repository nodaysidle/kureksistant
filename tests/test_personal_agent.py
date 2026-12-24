import json

import pytest

from actions import computer_settings, memory_tool
from core import auto_recall, claim_gate, context, dream_cycle
from memory import ledger


@pytest.mark.parametrize("line, expected", [
    ("Nothing was saved: invalid id", "failed"),
    ("Please provide both a key and a value to remember.", "failed"),
    ("[test] Exit: 1 | Duration: 0.02s", "failed"),
    ("[test] Exit: 0 | Duration: 0.02s\n0 failed, 12 passed", "ok"),
])
def test_machine_outcome(line, expected):
    assert claim_gate.classify(line) == expected


def test_desktop_policy(monkeypatch):
    assert not computer_settings._detect_action("close this")["action"]
    current = [60]
    monkeypatch.setattr(computer_settings, "volume_get", lambda: current[0])
    monkeypatch.setattr(computer_settings, "volume_set", lambda v: current.__setitem__(0, v))
    for prompt, expected in [("lower volume by 25%", 35), ("raise volume by 10%", 45),
                             ("set volume to 22%", 22)]:
        result = computer_settings.computer_settings({"description": prompt})
        assert current[0] == expected
        assert f"{expected}%" in result


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(ledger, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(dream_cycle, "MEMORY_DIR", tmp_path / "memory")
    monkeypatch.setattr(dream_cycle, "DREAMS_DIR", tmp_path / "dreams")
    monkeypatch.setattr("core.proposals.PROPOSALS_PATH", tmp_path / "proposals.md")
    (tmp_path / "memory").mkdir()
    return tmp_path


def test_forget_across_sources(home, monkeypatch):
    msg = "My bicycle is turquoise"
    (home / "memory/2026-03-01.md").write_text(f"\n### [12:00:00] turn\n**User:** {msg}\n**Kurek:** OK\n")
    ident = ledger.append("fact", "bicycle: turquoise", "manage_memory", key="bicycle")
    assert auto_recall.recall_block("What did I say about the bicycle?")
    memory_tool.manage_memory({"action": "forget", "replaces": ident})
    assert "turquoise" not in memory_tool.manage_memory({"action": "recall", "query": "bicycle"})
    assert not auto_recall.recall_block("What did I say about the bicycle?")
    messages = context.build_messages("", "question", [{"role": "user", "content": msg}])
    assert "turquoise" not in json.dumps(messages)
    prompts = []
    def answer(**kw):
        prompts.append(str(kw))
        return "NONE"
    monkeypatch.setattr("core.llm_client.query_deepseek", answer)
    dream_cycle.execute_dream_cycle(day="2026-03-01")
    assert "turquoise" not in str(prompts)


def test_dream_covers_full_day_and_resumes(home, monkeypatch):
    day = "2026-03-01"
    log = "".join(f"\n### [12:00:00] turn\n**User:** marker-{i:03d}\n**Kurek:** {'x'*1000}\n" for i in range(32))
    (home / f"memory/{day}.md").write_text(log)
    sent = []
    def fake(**kwargs):
        prompt = kwargs["messages"][0]["content"]
        sent.append(prompt)
        return None if len(sent) == 2 else "NONE"
    monkeypatch.setattr("core.llm_client.query_deepseek", fake)
    assert dream_cycle.execute_dream_cycle(day=day)["status"] == "error"
    assert dream_cycle.execute_dream_cycle(day=day)["status"] == "success"
    assert sent.count(sent[0]) == 1
    extraction = [s for s in sent if "## Facts about the user" in s]
    assert all(f"marker-{i:03d}" in str(extraction) for i in range(32))
    assert dream_cycle.execute_dream_cycle(day=day)["status"] == "skipped"


def test_scoped_facts_expire_without_changing_audit(home):
    ledger.append("fact", "editor: helix", "manage_memory", key="editor", project="demo")
    ledger.append("fact", "editor: nano", "manage_memory", key="editor", project="other")
    ledger.append("fact", "location: Dublin", "manage_memory", expires=1)
    assert "helix" not in ledger.prompt_block(6000)
    block = ledger.prompt_block(6000, project="demo")
    assert "helix" in block and "nano" not in block and "Dublin" not in block
    assert len(ledger.active()) == 3
    assert "location: Dublin" not in memory_tool.manage_memory({"action": "recall", "query": "Dublin"})


def test_semantic_recall_preserves_date_and_forgetting(home, monkeypatch):
    from memory import semantic, recall_index
    import numpy as np
    import threading
    monkeypatch.setattr(semantic, "_ready", threading.Event())
    monkeypatch.setattr(semantic, "enabled", lambda: True)
    monkeypatch.setattr(semantic, "encode", lambda texts: np.array(
        [[1., 0.] if "rotation" in t or "orientation" in t else [0., 1.] for t in texts], dtype=np.float32))
    (home / "memory/2026-03-01.md").write_text("\n### [12:00:00] turn\n**User:** change orientation\n**Kurek:** OK\n")
    semantic.refresh()
    assert recall_index.search({"rotation", "bug"})
    assert not recall_index.search({"rotation", "bug"}, days=["2026-03-02"])
    ledger.retract(ledger.append("fact", "change orientation", "test"), "retired", "test")
    assert not recall_index.search({"rotation", "bug"})
