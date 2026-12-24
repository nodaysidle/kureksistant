"""Owner-requested reminders and focus controls, backed by the local event queue."""
from datetime import datetime
import time

from core import proactive
from core.context import project_names
from core.tool_result import ToolResult


def describe(rows):
    if not rows:
        return "No pending commitments."
    lines = []
    for row in rows:
        when = (datetime.fromtimestamp(row["due"]).isoformat(timespec="minutes") if row["due"]
                else row["project"] or f"PID {row['pid']}")
        lines.append(f"#{row['id']} ({when}) {row['message']}")
    return "\n".join(lines)


def commitments(parameters: dict, **kwargs):
    queue = proactive.current()
    if queue is None:
        return ToolResult("Commitments are unavailable.", "failed")
    op = parameters.get("action")
    try:
        if op == "list":
            rows = queue.pending()
            return ToolResult(describe(rows), "ok", count=len(rows))
        if op == "journal":
            import json
            day = parameters.get("day") or datetime.now().date().isoformat()
            rows = queue.journal(day)
            return ToolResult(json.dumps(rows), "ok", count=len(rows))
        if op == "recent":
            rows = queue.recent()
            text = "\n".join(f"#{r['id']} {r['kind']}: {r['message']}" for r in rows) or "No recent events."
            return ToolResult(text, "ok", count=len(rows))
        if op in ("focus", "resume"):
            queue.focus(op == "focus")
            return "Focus mode on." if queue.focused() else "Focus mode off."
        if op in ("cancel", "ack", "snooze"):
            ident = int(parameters.get("id", 0))
            if op == "cancel":
                changed = queue.cancel(ident)
            elif op == "ack":
                changed = queue.mark(ident, "ack")
            else:
                minutes = int(parameters.get("minutes", 10))
                if not 1 <= minutes <= 10080:
                    raise ValueError("Snooze for 1 to 10080 minutes.")
                changed = queue.snooze(ident, time.time() + minutes * 60)
            if not changed:
                return ToolResult("No matching commitment or notification.", "failed")
            return ToolResult(f"Updated #{ident} ({op}).", "ok", id=ident)
        from actions.run import _redact_secrets
        raw = parameters.get("message", "")
        if not isinstance(raw, str) or len(raw) > 400:
            raise ValueError("Use a reminder between 1 and 400 characters.")
        message = _redact_secrets(raw)
        if op == "at":
            due = datetime.fromisoformat(parameters["time"]).timestamp()
            if due <= time.time():
                raise ValueError("Specify a future date and time.")
            ident = queue.watch(message, due=due)
        elif op == "project":
            project = parameters["project"]
            if project not in project_names():
                raise ValueError("Specify an existing repository name.")
            ident = queue.watch(message, project=project)
        elif op == "process":
            pid = int(parameters["pid"])
            ident = queue.watch(message, pid=pid, birth=proactive.process_identity(pid))
        else:
            raise ValueError("Choose a supported action.")
    except (ValueError, KeyError, TypeError, OverflowError, OSError) as exc:
        return ToolResult(f"Could not update commitments: {exc}", "failed")
    return ToolResult(f"Reminder #{ident} scheduled: {message}", "ok", id=ident)


TOOL = {
    "name": "commitments",
    "description": "Only on request, persist a reminder for a local ISO time, return to a named project or end of a PID. Never executes commands. List unfinished commitments, cancel one by id, enable focus or resume notifications, list recent events, acknowledge or snooze an event id.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {"type": "STRING", "enum": ["at", "project", "process", "list", "cancel", "focus", "resume", "journal", "recent", "ack", "snooze"]},
            "day": {"type": "STRING", "description": "For journal, local YYYY-MM-DD. Returns project tool outcomes, counts and verification flags."},
            "message": {"type": "STRING"},
            "project": {"type": "STRING"},
            "time": {"type": "STRING"},
            "pid": {"type": "INTEGER"},
            "id": {"type": "INTEGER"},
            "minutes": {"type": "INTEGER"}
        },
        "required": ["action"]
    },
    "handler": commitments,
}
