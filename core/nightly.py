"""One fixed read-only job. Reports never enter the speech or phone queue."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import sqlite3
import subprocess
import threading

import psutil

from actions import workstation_radar as radar
from core.tool_result import ToolResult


def _count(*command):
    try:
        result = subprocess.run(command, capture_output=True, timeout=4, check=True)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if result.stderr:
        return "unknown"
    count = len(result.stdout.splitlines())
    return "100+" if count > 100 else str(count)


def collect():
    from actions.system_monitor import _get_cpu_temp

    results, unavailable = radar.scan()
    units = ["list-units", "--failed", "--no-legend", "--no-pager", "--plain"]
    system = _count("systemctl", *units)
    user = _count("systemctl", "--user", *units)
    errors = _count("journalctl", "--no-pager", "--quiet", "--since=24 hours ago",
                    "--priority=err", "--lines=101", "--output=json", "--output-fields=PRIORITY")
    temp = _get_cpu_temp()
    degrees = f"{temp:.0f}°C" if temp > 0 else "unknown"
    cpu = psutil.cpu_percent(interval=0.2)
    ram = psutil.virtual_memory().percent
    disk = psutil.disk_usage("/").free / (1024 ** 3)
    return (f"{radar.summary(results, unavailable)} "
            f"CPU {cpu:.0f}%, temp {degrees}, RAM {ram:.0f}%, root free {disk:.1f} GiB. "
            f"Failed units: system {system}, user {user}. Visible journal errors (24h): {errors}.")[:600]


def latest(queue):
    if queue is not None:
        with queue.db() as db:
            row = db.execute("SELECT * FROM briefs ORDER BY day DESC LIMIT 1").fetchone()
        if row:
            created = datetime.fromtimestamp(row["created"])
            message = f"Nightly brief for {row['day']}, checked {created:%Y-%m-%d %H:%M}. {row['summary']}"
            return ToolResult(message, "ok", day=row["day"])
    return "No saved nightly brief is available."


def run_due(queue, now):
    day = now.date() if now.hour >= 4 else now.date() - timedelta(days=1)
    with queue.db() as db:
        last = db.execute("SELECT max(day) FROM briefs").fetchone()[0]
    # No retroactive run before the first 04:00. After outages check the latest
    # due slot only. Older states cannot be reconstructed from current metrics.
    if (not last and now.hour < 4) or (last and last >= day.isoformat()) or queue.focused():
        return
    skipped = (day - date.fromisoformat(last)).days - 1 if last else 0
    prefix = f"Schedule skipped {skipped} earlier slot(s). " if skipped else ""
    report = prefix + collect()
    with queue.db() as db:
        db.execute("INSERT OR IGNORE INTO briefs(day,created,summary) VALUES (?,?,?)",
                   (day.isoformat(), now.timestamp(), report[:600]))
        db.execute("DELETE FROM briefs WHERE day < ?", ((day - timedelta(days=29)).isoformat(),))


def idle(engine, live_manager):
    return (engine.state == "idle" and not engine.is_recording and not engine._engine_lock.locked()
            and not engine._speaker_lock.locked() and not getattr(engine.tts, "is_playing", False)
            and (live_manager is None or not live_manager.in_call()))


def start(queue, engine, live_manager, stop_event):
    def loop():
        while not stop_event.is_set():
            try:
                if idle(engine, live_manager):
                    run_due(queue, datetime.now())
            except (OSError, sqlite3.Error, ValueError, RuntimeError, psutil.Error) as exc:
                print(f"[Kurek Nightly] {type(exc).__name__}, retrying in one minute", flush=True)
            stop_event.wait(60)

    threading.Thread(target=loop, name="kurek-nightly", daemon=True).start()
