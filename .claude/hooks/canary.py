#!/usr/bin/env python3
"""Claude Code Stop hook: the owner's "start every reply with ALAN" canary.

A reply that does not open with ALAN usually means the session lost its project instructions.
The hook logs the miss (never the reply text) and sends the agent back to reread them.
It switches itself off when no CLAUDE.md above the project carries the rule, so other clones are unaffected.

Exit 0 = fine or not applicable. Exit 2 = stderr goes back to the agent.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import sys
from pathlib import Path

RULE = "Start every reply with `ALAN`"
MESSAGE = ("Canary: your reply did not start with ALAN. Your project instructions may have dropped out of "
           "context: reread CLAUDE.md, AGENTS.md and HANDOFF.md, then continue.")


def _project() -> Path:
    return Path(os.environ.get("CLAUDE_PROJECT_DIR") or Path(__file__).resolve().parents[2]).resolve()


def rule_in_force(project: Path) -> bool:
    """True when a CLAUDE.md in a directory above the project (the ones Claude Code loads) has the rule."""
    for parent in project.parents:
        try:
            if RULE in (parent / "CLAUDE.md").read_text(encoding="utf-8"):
                return True
        except OSError:
            continue
    return False


def _is_prompt(entry: dict) -> bool:
    if entry.get("type") != "user":
        return False
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return bool(content)
    return isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "text" for b in content)


def reply_opening(transcript: Path) -> str | None:
    """The first text of the first assistant message after the last real prompt, or None."""
    entries: list[dict] = []
    with transcript.open(encoding="utf-8") as f:
        for line in f:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                entries.append(obj)
    last = max((i for i, e in enumerate(entries) if _is_prompt(e)), default=-1)
    for entry in entries[last + 1:]:
        if entry.get("type") != "assistant":
            continue
        content = (entry.get("message") or {}).get("content")
        if isinstance(content, str):
            blocks = [{"type": "text", "text": content}]
        else:
            blocks = content if isinstance(content, list) else []
        for block in blocks:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                return block["text"].lstrip()
    return None


def log_miss(session_id: str) -> None:
    state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    path = Path(state) / "kurek" / "agent-canary.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    session = re.sub(r"[^A-Za-z0-9_.-]", "", session_id)[:64] or "unknown"
    stamp = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    with path.open("a", encoding="utf-8") as f:
        f.write(f"{stamp} session={session} missed ALAN\n")


def main() -> int:
    try:
        data = json.load(sys.stdin)
        if not isinstance(data, dict) or data.get("stop_hook_active"):
            return 0
        if not rule_in_force(_project()):
            return 0
        transcript = data.get("transcript_path")
        if not isinstance(transcript, str) or not transcript:
            return 0
        opening = reply_opening(Path(transcript))
        if opening is None or opening.startswith("ALAN"):
            return 0
        try:
            log_miss(str(data.get("session_id") or ""))
        except OSError:
            pass
        print(MESSAGE, file=sys.stderr)
        return 2
    except Exception:  # noqa: BLE001 - a broken canary must never block the owner's work
        return 0


if __name__ == "__main__":
    sys.exit(main())
