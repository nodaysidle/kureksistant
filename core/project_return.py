"""One opportunity to speak a confirmed open step on a sustained project return."""
from __future__ import annotations

from datetime import datetime
import re
import sqlite3
import threading
import time

from core import confirm, context, nightly, proactive
from memory import ledger


class Returns:
    def __init__(self, queue):
        self.queue = queue
        self.project = ""
        self.entered = 0.0
        self.checked = False
        self.last_touch = 0.0

    def due(self, project, now):
        """One check after 20s, never replay a deferred announcement later."""
        if project != self.project:
            self.project, self.entered, self.checked = project, now, False
        if not project or now - self.entered < 20 or (self.checked and now - self.last_touch < 60):
            return False
        self.last_touch = now
        with self.queue.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT seen,spoken FROM project_visits WHERE project=?", (project,)).fetchone()
            db.execute("""INSERT INTO project_visits(project,seen) VALUES(?,?)
                          ON CONFLICT(project) DO UPDATE SET seen=excluded.seen""", (project, now))
        first = not self.checked
        self.checked = True
        local = datetime.fromtimestamp(now)
        return (first and 8 <= local.hour < 21 and
                (not row or (self.entered - row["seen"] >= 1800 and row["spoken"] != local.date().isoformat())))

    def check(self, engine, live_manager, window, now):
        project = self.queue.project
        if not self.due(project, now):
            return

        def ready():
            win = window()
            return (nightly.idle(engine, live_manager) and not confirm.is_pending()
                    and not self.queue.focused() and not self.queue.events("speech")
                    and self.queue.project == project and not win.get("fullscreen")
                    and not re.search(r"zoom|teams|mpv|vlc|discord|meet", win.get("class", ""), re.I)
                    and proactive.active_project(win.get("title", ""), context.project_names()) == project)

        if not ready() or (context.PROJECTS_DIR / project).is_symlink():
            return
        step = next((r for r in ledger.project_rows(project) if r["state"] == "open"), None)
        if not step:
            return
        from actions.workstation_radar import _check_single_repo

        git = _check_single_repo(context.PROJECTS_DIR / project)
        message = f"Back in {project}. Your open step: {step['value'][:180]}."
        if git and git["ahead"]:
            n = git["ahead"]
            message += f" The current branch is {n} commit{'s' if n != 1 else ''} ahead of its local upstream ref."
        # The window, task or focus mode may have changed during Git inspection.
        if not ready() or not any(r["id"] == step["id"] for r in ledger.project_rows(project)):
            return
        with self.queue.db() as db:
            day = datetime.fromtimestamp(now).date().isoformat()
            claimed = db.execute("""UPDATE project_visits SET spoken=? WHERE project=? AND spoken IS NOT ?""",
                                 (day, project, day)).rowcount
        if claimed:
            engine.announce(message)


def start(queue, engine, live_manager, stop_event):
    from core.hyprland_watcher import get_hyprland_watcher

    def window():
        watcher = get_hyprland_watcher()
        return watcher.get_active_window_context() if watcher else {}

    def loop():
        tracker = Returns(queue)
        while not stop_event.wait(4):
            try:
                tracker.check(engine, live_manager, window, time.time())
            except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
                print(f"[Kurek Projects] Return skipped: {type(exc).__name__}", flush=True)

    threading.Thread(target=loop, name="kurek-project-returns", daemon=True).start()
