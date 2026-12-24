from datetime import datetime
import subprocess

from actions import workstation_radar as radar
from core import nightly, proactive


def test_silent_brief_defers_and_catches_up_once(monkeypatch, tmp_path):
    path = tmp_path / "commitments.db"
    queue = proactive.Coordinator(path)
    calls = []
    monkeypatch.setattr(nightly, "collect", lambda: calls.append(1) or "Sample summary")
    monkeypatch.setattr(proactive, "_runtime", queue)
    before = datetime(2026, 12, 21, 3, 59)
    due = datetime(2026, 12, 21, 4)
    nightly.run_due(queue, before)
    queue.focus(True)
    nightly.run_due(queue, due)
    assert not calls
    queue.focus(False)
    nightly.run_due(queue, due)
    queue = proactive.Coordinator(path)
    nightly.run_due(queue, datetime(2026, 12, 21, 12))
    assert calls == [1]
    result = radar.workstation_radar({"filter": "nightly"})
    assert "2026-12-21" in result and "Sample summary" in result
    assert not queue.events("speech") and not queue.events("phone") and not queue.recent()
    nightly.run_due(queue, datetime(2026, 12, 24, 2))
    assert len(calls) == 2
    assert "2026-12-23" in nightly.latest(queue)
    assert "skipped 1" in nightly.latest(queue)


def test_failed_collection_does_not_consume_slot(monkeypatch, tmp_path):
    queue = proactive.Coordinator(tmp_path / "db")
    import pytest
    monkeypatch.setattr(nightly, "collect", lambda: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        nightly.run_due(queue, datetime(2026, 12, 21, 5))
    monkeypatch.setattr(nightly, "collect", lambda: "Recovered")
    nightly.run_due(queue, datetime(2026, 12, 21, 6))
    assert "Recovered" in nightly.latest(queue)


def test_radar_checks_nested_repos_and_tracks_uncertainty(monkeypatch, tmp_path):
    root = tmp_path / "dev"
    nested = root / "nodaysidle"
    repo = nested / "project"
    repo.mkdir(parents=True)
    monkeypatch.setattr(radar, "WORKSPACE_ROOTS", [root, nested])

    def git(*args):
        subprocess.run(["git", "-c", "user.name=Tester", "-c", "user.email=t@example.org",
                        *args], cwd=repo, check=True, capture_output=True)

    git("init", "-b", "main")
    git("commit", "--allow-empty", "-m", "first")
    (repo / "private.txt").write_text("private")
    report = radar.workstation_radar()
    assert "project" in report and "1 untracked" in report and "unknown" in report
    assert "private" not in report and "All commits pushed" not in report
    git("branch", "base")
    git("branch", "--set-upstream-to=base")
    git("commit", "--allow-empty", "-m", "second")
    assert "1 ahead" in radar.workstation_radar()
    (nested / "link").symlink_to(repo, target_is_directory=True)
    (nested / "broken/.git").mkdir(parents=True)
    assert "1 unavailable" in radar.workstation_radar()
    git("config", "filter.unsafe.process", "false")
    assert "2 unavailable" in radar.workstation_radar()


def test_brief_bounded_and_partial(monkeypatch, tmp_path):
    monkeypatch.setattr(radar, "WORKSPACE_ROOTS", [tmp_path])
    monkeypatch.setattr(nightly.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    report = nightly.collect()
    assert "0 repos" in report and "RAM" in report and "unknown" in report
    assert len(report) <= 600


def test_defer_during_speech_and_phone_even_between_turns(monkeypatch):
    from threading import Lock
    from types import SimpleNamespace
    from core import live_voice

    engine = SimpleNamespace(state="idle", is_recording=False, tts=SimpleNamespace(is_playing=False),
                             _engine_lock=Lock(), _speaker_lock=Lock())
    manager = live_voice.LiveVoiceManager(engine, port=0)
    assert nightly.idle(engine, manager)
    with engine._engine_lock:
        assert not nightly.idle(engine, manager)
    engine.tts.is_playing = True
    assert not nightly.idle(engine, manager)
    engine.tts.is_playing = False

    def during_call():
        assert not nightly.idle(engine, manager)

    monkeypatch.setattr(live_voice, "LiveVoiceSession", lambda *a, **k: SimpleNamespace(run=during_call))
    manager._handle_connection(None)
    assert nightly.idle(engine, manager)


def test_opt_in_and_explicit_disable_take_precedence(monkeypatch, tmp_path):
    import os
    from core import policy
    key = "KUREK_NIGHTLY_BRIEF"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv(key, "0")
    monkeypatch.delenv(key)
    (tmp_path / "kurek").mkdir()
    policy.load_settings()
    assert key not in os.environ
    (tmp_path / "kurek/proactive.toml").write_text("nightly_brief = true\n")
    policy.load_settings()
    assert os.environ[key] == "1"
    monkeypatch.setenv(key, "0")
    policy.load_settings()
    assert os.environ[key] == "0"


def test_journal_limit_and_no_content_retained(monkeypatch, tmp_path):
    monkeypatch.setattr(radar, "WORKSPACE_ROOTS", [tmp_path])
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=b"private\n" * 101, stderr=b"")

    monkeypatch.setattr(nightly.subprocess, "run", run)
    report = nightly.collect()
    assert "private" not in report and "100+" in report
    assert [cmd[0] for cmd in commands] == ["systemctl", "systemctl", "journalctl"]
    assert "--output-fields=PRIORITY" in commands[-1]
