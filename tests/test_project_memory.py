"""No owner data, audio devices or network required."""
from datetime import datetime, timedelta
import json
from threading import Event, Lock
from types import SimpleNamespace

import pytest

from actions import memory_tool, workstation_radar
from core import confirm, context, proactive, project_return
from memory import ledger
from memory.forgetting import RetiredFacts


@pytest.fixture
def env(tmp_path, monkeypatch):
    for name in ("alpha", "beta"):
        (tmp_path / name / ".git").mkdir(parents=True)
    monkeypatch.setattr(ledger, "DB_PATH", tmp_path / "ledger.db")
    monkeypatch.setattr(context, "PROJECTS_DIR", tmp_path)
    queue = proactive.Coordinator(tmp_path / "events.db")
    queue.project = "alpha"
    monkeypatch.setattr(proactive, "_runtime", queue)
    monkeypatch.setattr(confirm, "_pending", None)
    shown, completed = [], Event()
    monkeypatch.setattr(confirm, "_show_cb", lambda title, details: shown.append(details))
    monkeypatch.setattr(confirm, "_hide_cb", lambda: None)
    monkeypatch.setattr(confirm, "_log_cb", None)
    monkeypatch.setattr(proactive, "record_completion", lambda *_: completed.set())
    monkeypatch.setattr(workstation_radar, "_check_single_repo", lambda _: {"ahead": 2})
    return SimpleNamespace(queue=queue, shown=shown, completed=completed)


def propose(**params):
    return memory_tool.manage_memory({"action": "remember", "project": "alpha", "category": "decision",
                                      "key": "storage", "value": "SQLite", "reason": "offline access", **params})


def save(env, **params):
    env.completed.clear()
    assert propose(**params).status == "pending_confirmation"
    confirm.resolve(True)
    assert env.completed.wait(2)
    return ledger.project_rows(params.get("project", "alpha"))[0]["id"]


def read(**params):
    result = memory_tool.manage_memory({"action": "recall", "project": "alpha", "view": "timeline", **params})
    return json.loads(result[result.index("{"):])


def test_confirm_decline_correct_and_forget_chain(env):
    old = save(env)
    assert propose().verified and not confirm.is_pending()
    env.shown.clear()
    change = {"value": "Postgres", "reason": "concurrent writers"}
    assert propose(**change).status == "pending_confirmation"
    assert propose(**change).status == "pending_confirmation"
    assert len(env.shown) == 1 and "SQLite" in env.shown[0] and "Postgres" in env.shown[0]
    confirm.resolve(False)
    assert len(ledger.active()) == 1 and read()["records"][0]["id"] == old
    new = save(env, **change)
    assert new != old
    assert propose(replaces=old).status == "failed"
    current, previous = read()["records"]
    assert current["replaces"] == old and previous["superseded_by"] == new
    assert previous["reason"] == "offline access" and current["reason"] == "concurrent writers"
    assert read(view="project")["records"] == [current]
    assert read(query="offline")["records"] == [previous]
    assert read(until="2000-01-01")["records"] == []
    block = ledger.prompt_block(4000, project="alpha")
    assert "concurrent writers" in block and "offline access" not in block
    assert "Postgres" not in ledger.prompt_block(4000, project="beta")
    assert RetiredFacts().matches("We used SQLite")
    assert RetiredFacts().matches("We chose it for offline access")
    ledger.retract(new, "withdrawn", "test")
    assert read()["records"] == []
    assert not ledger.prompt_block(4000, project="alpha")


def test_stale_confirmation_and_other_project_cannot_replace(env):
    old = save(env)
    assert propose(project="beta", replaces=old).status == "failed"
    assert propose(key="other", replaces=old).status == "failed"
    assert propose(project="../alpha").status == "failed"
    assert propose(reason="").status == "failed"
    assert propose(expires="2020-01-01").status == "failed"
    with pytest.raises(ledger.LedgerError):
        ledger.append("note", "override", "test", supersedes=old)
    assert propose(value="new").status == "pending_confirmation"
    ledger.retract(old, "withdrawn", "test")
    with pytest.raises(ledger.LedgerError):
        confirm._pending.run()
    assert read()["records"] == []


def test_expiry_hides_history_and_actions(env, monkeypatch):
    save(env)
    tomorrow = datetime.now() + timedelta(days=1)
    save(env, value="temporary", expires=tomorrow.isoformat())
    assert read()["records"][0]["expires"] == tomorrow.isoformat()

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return tomorrow + timedelta(minutes=1)

    monkeypatch.setattr(ledger, "datetime", Later)
    assert not read()["records"]
    assert not ledger.prompt_block(4000, project="alpha")


def test_project_snapshot_keeps_legacy_data_and_scope(env):
    ledger.append("fact", "legacy: blue", "test", key="legacy", project="alpha")
    ledger.append("fact", "other: private", "test", key="other", project="beta")
    env.queue.watch("pending", project="alpha")
    env.queue.watch("hidden", project="beta")
    env.queue.record("dev_agent", "build", "failed")
    env.queue.project = "beta"
    env.queue.record("run", "exec", "ok", True)
    snapshot = read(view="project")
    assert "blue" in str(snapshot) and "private" not in str(snapshot)
    assert snapshot["pending_reminders"] == ["pending"]
    assert snapshot["git_local_refs"]["ahead"] == 2
    assert [r["status"] for r in snapshot["recent_tools_while_focused"]] == ["failed"]
    assert "private" in str(memory_tool.manage_memory({"action": "recall", "view": "project"}))
    assert not proactive.active_project("alpha | beta", ["alpha", "beta"])


def test_task_pause_resume_done(env):
    fields = dict(category="next_step", key="mobile", reason="")
    save(env, **fields, value="Check the headset")
    for state in ("paused", "open", "done"):
        save(env, **fields, state=state, value="")
        row = read(view="project")["records"][0]
        assert row["value"] == "Check the headset" and row["state"] == state
    assert len(read()["records"]) == 4


def engine(spoken):
    return SimpleNamespace(state="idle", is_recording=False, tts=SimpleNamespace(is_playing=False),
                           _engine_lock=Lock(), _speaker_lock=Lock(), announce=spoken.append)


def test_spoken_return_once_after_dwell_across_restarts(env):
    save(env, category="next_step", value="Check USB audio")
    spoken = []
    now = datetime(2026, 12, 24, 11).timestamp()
    for delta in (0, 3600, 86400):
        tracker = project_return.Returns(env.queue)
        for seconds in (0, 19, 20, 40):
            tracker.check(engine(spoken), None, lambda: {"title": "alpha"}, now + delta + seconds)
            if delta == 0 and seconds < 20:
                assert not spoken
    assert len(spoken) == 2 and "Check USB audio" in spoken[0] and "2 commits" in spoken[0]
    assert not env.queue.events("phone") and not env.queue.events("speech")


@pytest.mark.parametrize("block", ["paused", "done", "focus", "call", "night", "fullscreen", "switched", "forgotten"])
def test_suppressed_return_never_queues_stale_speech(env, monkeypatch, block):
    ident = save(env, category="next_step", state=block if block in ("paused", "done") else "open")
    if block == "focus":
        env.queue.focus(True)
    if block == "forgotten":
        def withdraw(repo):
            ledger.retract(ident, "retired", "test")
        monkeypatch.setattr(workstation_radar, "_check_single_repo", withdraw)
    tracker = project_return.Returns(env.queue)
    now = datetime(2026, 12, 24, 22 if block == "night" else 11).timestamp()
    spoken = []
    for seconds in (0, 20):
        tracker.check(engine(spoken), SimpleNamespace(in_call=lambda: block == "call"),
                      lambda: {"title": "beta" if block == "switched" else "alpha",
                               "fullscreen": block == "fullscreen"}, now + seconds)
    env.queue.focus(False)
    tracker.check(engine(spoken), None, lambda: {"title": "alpha"}, now + 120)
    assert not spoken and not env.queue.recent()


def test_real_local_git_snapshot_and_redaction(tmp_path, monkeypatch):
    import subprocess
    repo = tmp_path / "demo"
    repo.mkdir()
    monkeypatch.setattr(context, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(ledger, "DB_PATH", tmp_path / "ledger.db")
    monkeypatch.setattr(proactive, "_runtime", None)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "synthetic-credential-for-test")
    for args in (["init", "-b", "main"], ["commit", "--allow-empty", "-m",
                                            "Synthetic change synthetic-credential-for-test"]):
        subprocess.run(["git", "-c", "user.name=Tester", "-c", "user.email=t@example.org",
                        *args], cwd=repo, check=True, capture_output=True)
    data = read(project="demo", view="project")
    assert data["git_local_refs"]["branch"] == "main"
    assert data["git_local_refs"]["ahead"] is None
    assert "Synthetic change" in data["last_commit"]["subject"]
    assert "synthetic-credential-for-test" not in str(data)


def test_same_value_new_state_does_not_retire_task(env):
    save(env, category="next_step", value="Run the acceptance tests")
    save(env, category="next_step", value="", state="paused", reason="")
    assert not RetiredFacts().matches("Run the acceptance tests")
    assert not RetiredFacts().matches("offline access")
    save(env, category="next_step", value="Run the acceptance tests", reason="New rationale")
    assert read()["records"][0]["state"] == "paused"


def test_named_project_beats_foreground_and_ambiguity_does_not_leak(env, monkeypatch):
    from core import rules
    from memory import reference
    monkeypatch.setattr(reference, "prompt_block", lambda: "")
    monkeypatch.setattr(rules, "prompt_block", lambda: "")
    monkeypatch.setattr(rules, "pinned_block", lambda: "")
    save(env, value="AlphaChoice")
    save(env, project="beta", value="BetaChoice")
    prompt = context.build_messages("test", "Where did we leave off in beta.", [])[0]["content"]
    assert "BetaChoice" in prompt and "AlphaChoice" not in prompt
    both = context.build_messages("test", "Compare alpha and beta", [])[0]["content"]
    assert "AlphaChoice" not in both and "BetaChoice" not in both
    assert "AlphaChoice" in context.build_messages("test", "Where were we?", [])[0]["content"]


def test_remote_snapshot_honors_existing_denials(env, monkeypatch):
    from kurek_daemon import KurekEngine
    for blocked in ("commitments.journal", "workstation_radar", "manage_memory.recall"):
        monkeypatch.setenv("KUREK_REMOTE_DENY", blocked)
        result = KurekEngine._run_tool(None, "manage_memory", {"action": "recall", "view": "project"}, remote=True)
        assert "disabled" in result


def test_report_contents_do_not_classify_the_read_as_failed(env, monkeypatch):
    from actions import commitments
    from core import claim_gate, nightly
    q = env.queue
    monkeypatch.setattr(nightly, "collect", lambda: "Failed units: system 0, user 0.")
    nightly.run_due(q, datetime(2026, 12, 24, 5))
    q.record("run", "exec", "failed")
    q.emit("alert", "build failed")
    q.watch("check failed build", project="alpha")
    save(env, value="failed build", reason="Error: check logs")
    results = [
        workstation_radar.workstation_radar({"filter": "nightly"}),
        memory_tool.manage_memory({"action": "recall", "project": "alpha", "view": "project"}),
        memory_tool.manage_memory({"action": "recall", "project": "alpha", "view": "timeline"}),
        *(commitments.commitments({"action": op}) for op in ("list", "recent", "journal")),
    ]
    for result in results:
        assert "failed" in result.lower()
        assert claim_gate.classify(result) == "ok"
    assert claim_gate.classify("Tool 'run' failed: unavailable") == "failed"
