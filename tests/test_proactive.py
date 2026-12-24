from core.proactive import Coordinator


def test_reboot_duplicate_focus_and_delivery(tmp_path):
    path = tmp_path / "events.db"
    first = Coordinator(path)
    first.watch("Test the APK", due=100)
    first.focus(True)
    again = Coordinator(path)
    assert again.pending()
    again.poll(now=101)
    again.poll(now=102)
    assert not again.pending()
    assert not again.events("speech", now=103)
    again.focus(False)
    event, = again.events("speech", now=104)
    again.mark(event["id"], "speech")
    assert not again.events("speech", now=104)
    assert len(again.events("phone", now=104)) == 1
    again.snooze(event["id"], until=110)
    assert not again.events("phone", now=109)
    assert again.events("speech", now=110)
    again.mark(event["id"], "ack")
    assert not again.events("phone", now=112)
    assert not again.events("speech", now=112)


def test_return_to_project_and_pid_reuse(tmp_path):
    c = Coordinator(tmp_path / "events.db")
    c.watch("Check microphone", project="kurek")
    c.poll(project="other")
    assert not c.events("speech")
    c.poll(project="kurek")
    assert len(c.events("speech")) == 1
    c.watch("Gradle", pid=42, birth=123.5)
    c.poll(identity=lambda pid: 456)
    assert not c.pending()
    msg = c.events("speech")[-1]["message"]
    assert "exit status" in msg and "success" not in msg


def test_cancel_and_dedup(tmp_path):
    c = Coordinator(tmp_path / "events.db")
    one = c.watch("First", due=100)
    assert c.cancel(one)
    c.poll(now=120)
    assert not c.events("speech", now=120)
    c.emit("resource", "CPU busy", now=120)
    c.emit("resource", "CPU busy", now=121)
    assert len(c.events("speech", now=121)) == 1


def test_actions_and_project_boundaries(monkeypatch, tmp_path):
    from core import proactive
    from actions import commitments
    c = Coordinator(tmp_path / "actions.db")
    monkeypatch.setattr(proactive, "_runtime", c)
    monkeypatch.setattr(commitments, "project_names", lambda: ["kurek"])
    assert not proactive.active_project("kurek-android", ["kurek"])
    assert proactive.active_project("file | kurek", ["kurek"]) == "kurek"
    call = commitments.commitments
    assert call({"action": "project", "project": "kurek", "message": "Test APK"}).verified
    assert "Test APK" in call({"action": "list"})
    assert call({"action": "cancel", "id": 1}).verified
    assert not c.pending()
    assert call({"action": "at", "time": "yesterday"}).status == "failed"
    assert call({"action": "process", "pid": -100}).status == "failed"


def test_journal_and_repeated_failure(tmp_path):
    from datetime import date
    c = Coordinator(tmp_path / "events.db")
    c.project = "kurek"
    for _ in range(4):
        c.record("run", "exec", "failed")
    event, = c.events("speech")
    assert event["kind"] == "repeated failure"
    assert c.journal(date.today().isoformat()) == [
        dict(project="kurek", tool="run", operation="exec", status="failed", verified=0, attempts=4)]


def test_settings_are_opt_in_and_only_restrict_remote(monkeypatch, tmp_path):
    from core import policy
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    for key in ("KUREK_PHONE_EVENTS", "KUREK_REMOTE_DENY", "KUREK_PROACTIVE", "KUREK_SEMANTIC"):
        monkeypatch.setenv(key, "0")
        monkeypatch.delenv(key)
    (tmp_path / "kurek").mkdir()
    (tmp_path / "kurek/proactive.toml").write_text(
        'phone_events=true\nremote_deny=["send_message", "manage_memory.forget"]\n')
    policy.load_settings()
    assert not policy.remote_permitted("manage_memory", "forget")
    assert policy.remote_permitted("manage_memory", "recall")
    assert not policy.remote_permitted("send_message", "")
