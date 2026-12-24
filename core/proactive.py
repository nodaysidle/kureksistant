"""Durable, local notifications. A watch can create an event, never invoke a tool."""
from __future__ import annotations

import math
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import psutil

from memory.paths import state_dir


def process_identity(pid):
    try:
        proc = psutil.Process(pid)
        return None if proc.status() == psutil.STATUS_ZOMBIE else proc.create_time()
    except psutil.NoSuchProcess:
        return None


def active_project(title: str, projects: list[str], fallback: str = "") -> str:
    """An ambiguous title or query cannot select a project. Never persist window titles."""
    matches = [name for name in projects
               if re.search(r"(?<![\w.-])" + re.escape(name) + r"(?![\w-]|\.\w)", title, re.I)]
    if not matches:
        return fallback
    return matches[0] if len(matches) == 1 else ""


class Coordinator:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.touch(mode=0o600, exist_ok=True)
        path.chmod(0o600)
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS watches(
                  id INTEGER PRIMARY KEY AUTOINCREMENT, message TEXT NOT NULL,
                  due REAL, project TEXT, pid INTEGER, birth REAL, armed INTEGER DEFAULT 1);
                CREATE TABLE IF NOT EXISTS events(
                  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, message TEXT, priority INTEGER,
                  created REAL, available REAL, speech INTEGER DEFAULT 0, phone INTEGER DEFAULT 0,
                  ack INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS activity(
                  id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL, project TEXT,
                  tool TEXT, operation TEXT, status TEXT, verified INTEGER);
                CREATE INDEX IF NOT EXISTS activity_time ON activity(created);
                CREATE TABLE IF NOT EXISTS project_visits(
                  project TEXT PRIMARY KEY, seen REAL NOT NULL, spoken TEXT);
                CREATE TABLE IF NOT EXISTS briefs(
                  day TEXT PRIMARY KEY, created REAL NOT NULL, summary TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
            """)
        self.project = ""

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=3)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def focus(self, value):
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES ('focus',?)", (str(int(value)),))

    def focused(self):
        with self.db() as db:
            return bool(db.execute("SELECT 1 FROM settings WHERE key='focus' AND value='1'").fetchone())

    def watch(self, message, *, due=None, project=None, pid=None, birth=None):
        message = " ".join(message.split())
        if not message or len(message) > 400:
            raise ValueError("Use a reminder between 1 and 400 characters.")
        if sum((due is not None, bool(project), pid is not None)) != 1:
            raise ValueError("Specify exactly one time, project or process.")
        if due is not None and not math.isfinite(due):
            raise ValueError("Invalid time.")
        if pid is not None and (pid <= 0 or birth is None):
            raise ValueError("Process is not running.")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("""SELECT id FROM watches WHERE message=? AND due IS ?
                       AND project IS ? AND pid IS ? AND birth IS ?""",
                       (message, due, project, pid, birth)).fetchone()
            if prior:
                return prior["id"]
            if db.execute("SELECT COUNT(*) FROM watches").fetchone()[0] >= 100:
                raise ValueError("Too many pending reminders.")
            return db.execute("""INSERT INTO watches(message,due,project,pid,birth,armed)
                    VALUES (?,?,?,?,?,?)""",
                    (message, due, project, pid, birth, int(not project or project != self.project))).lastrowid

    def pending(self):
        with self.db() as db:
            return [dict(row) for row in db.execute("SELECT * FROM watches ORDER BY id")]

    def cancel(self, ident):
        with self.db() as db:
            return bool(db.execute("DELETE FROM watches WHERE id=?", (ident,)).rowcount)

    @staticmethod
    def _insert(db, kind, message, now, priority):
        db.execute("""INSERT INTO events(kind,message,created,available,priority)
                      VALUES (?,?,?,?,?)""", (kind, message, now, now, priority))

    def emit(self, kind, message, *, priority=1, now=None):
        now = time.time() if now is None else now
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM events WHERE kind=? AND message=? AND created>?",
                              (kind, message, now - 300)).fetchone():
                self._insert(db, kind, message, now, priority)

    def poll(self, *, now=None, project="", identity=process_identity):
        now = time.time() if now is None else now
        self.project = project
        for row in self.pending():
            message = row["message"]
            if row["pid"]:
                try:
                    if identity(row["pid"]) == row["birth"]:
                        continue
                except psutil.AccessDenied:
                    continue
                kind = "process"
                message = f"Watched process {row['pid']} ended. Its exit status is unknown. {message}"
            elif row["project"]:
                if project != row["project"]:
                    if not row["armed"]:
                        with self.db() as db:
                            db.execute("UPDATE watches SET armed=1 WHERE id=?", (row["id"],))
                    continue
                if not row["armed"]:
                    continue
                kind = "project"
                message = f"Back in {project}. {message}"
            elif now >= row["due"]:
                kind = "reminder"
            else:
                continue
            with self.db() as db:
                if db.execute("DELETE FROM watches WHERE id=?", (row["id"],)).rowcount:
                    self._insert(db, kind, message, now, 1)
        with self.db() as db:
            db.execute("DELETE FROM activity WHERE created<?", (now - 90 * 86400,))
            db.execute("DELETE FROM events WHERE available<? AND (ack=1 OR speech=1 OR phone=1)",
                       (now - 30 * 86400,))

    def events(self, channel, *, now=None):
        if channel not in ("speech", "phone"):
            raise ValueError("Invalid channel")
        now = time.time() if now is None else now
        with self.db() as db:
            rows = db.execute(f"""SELECT id,kind,message,created,priority FROM events
                    WHERE {channel}=0 AND ack=0 AND available<=? AND priority>=?
                    ORDER BY priority DESC,id LIMIT 20""", (now, 2 if self.focused() else 0))
            return [dict(row) for row in rows]

    def mark(self, ident, channel):
        if channel not in ("speech", "phone", "ack"):
            raise ValueError("Invalid channel")
        with self.db() as db:
            return bool(db.execute(f"UPDATE events SET {channel}=1 WHERE id=?", (ident,)).rowcount)

    def snooze(self, ident, until):
        with self.db() as db:
            return bool(db.execute("""UPDATE events SET available=?,speech=0,phone=0
                                      WHERE id=? AND ack=0""", (until, ident)).rowcount)

    def record(self, tool, operation, status, verified=False):
        """Keep routing information only. Never persist commands, file bodies or window titles."""
        if not re.fullmatch(r"[a-zA-Z0-9_]{1,60}", operation):
            operation = ""
        if not re.fullmatch(r"[a-zA-Z0-9_]{1,60}", tool):
            tool = "unknown"
        now = time.time()
        with self.db() as db:
            db.execute("INSERT INTO activity(created,project,tool,operation,status,verified) VALUES(?,?,?,?,?,?)",
                       (now, self.project, tool, operation, status, verified))
            if status == "failed":
                count = db.execute("""SELECT count(*) FROM activity WHERE project=? AND tool=? AND operation=?
                                       AND status='failed' AND created>=?""",
                                   (self.project, tool, operation, now - 3600)).fetchone()[0]
                if count == 3:
                    self._insert(db, "repeated failure", f"{tool} {operation} failed three times in the last hour.", now, 1)

    def journal(self, day):
        from datetime import date, datetime, timedelta
        start = datetime.combine(date.fromisoformat(day), datetime.min.time())
        with self.db() as db:
            rows = db.execute("""SELECT project,tool,operation,status,verified,COUNT(*) AS attempts
                FROM activity WHERE created>=? AND created<? GROUP BY project,tool,operation,status,verified
                ORDER BY max(created) DESC""", (start.timestamp(), (start + timedelta(days=1)).timestamp()))
            return [dict(row) for row in rows]

    def recent(self):
        with self.db() as db:
            return [dict(r) for r in db.execute(
                "SELECT id,kind,message,created FROM events ORDER BY id DESC LIMIT 10")]


_runtime = None


def current() -> Coordinator | None:
    return _runtime


def start(engine):
    """One bounded dispatcher. No model calls, screenshots or shell commands."""
    global _runtime  # noqa: PLW0603 — the daemon owns a single dispatcher
    from core import context
    from core.hyprland_watcher import get_hyprland_watcher

    if os.getenv("KUREK_PROACTIVE", "1") == "0":
        return
    coordinator = Coordinator(state_dir() / "commitments.db")
    _runtime = coordinator
    print("[Kurek Events] Persistent reminders ready.", flush=True)

    def loop():
        projects = []
        refresh = 0.0
        while True:
            time.sleep(3)
            try:
                if time.monotonic() >= refresh:
                    projects = context.project_names()
                    refresh = time.monotonic() + 60
                watcher = get_hyprland_watcher()
                window = watcher.get_active_window_context() if watcher else {}
                coordinator.poll(project=active_project(window.get("title", ""), projects))
                if engine.is_recording or engine._engine_lock.locked() or engine._speaker_lock.locked():
                    continue
                for event in coordinator.events("speech")[:1]:
                    if event["priority"] < 2 and (window.get("fullscreen") or
                            re.search(r"zoom|teams|mpv|vlc", window.get("class", ""), re.I)):
                        continue
                    if engine.announce(event["message"]):
                        coordinator.mark(event["id"], "speech")
                    else:
                        coordinator.snooze(event["id"], time.time() + 60)
            except (OSError, sqlite3.Error, ValueError, RuntimeError, psutil.Error) as exc:
                print(f"[Kurek Events] {type(exc).__name__}: {exc}", flush=True)
                time.sleep(15)

    threading.Thread(target=loop, name="kurek-events", daemon=True).start()


def record_action(tool, operation, outcome):
    if events := current():
        try:
            events.record(tool, operation, outcome["outcome"], outcome.get("verified", False))
        except (sqlite3.Error, OSError) as exc:
            print(f"[Kurek Events] Activity unavailable: {exc}", flush=True)


def record_completion(tool, result):
    from core.claim_gate import classify
    if events := current():
        status = classify(result) if result else "unknown"
        verified = bool(getattr(result, "verified", False))
        record_action(tool, "background", {"outcome": status, "verified": verified})
        if status == "ok" and not verified:
            message = "finished without independent verification"
        else:
            message = "completed" if verified else status.replace("_", " ")
        try:
            events.emit("background", f"Background {tool} {message}.")
        except (sqlite3.Error, OSError) as exc:
            print(f"[Kurek Events] Cannot save completion: {exc}", flush=True)
