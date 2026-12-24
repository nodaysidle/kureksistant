"""core/claim_gate.py — does a spoken "done" match what the tools actually did?

The default guard corrects explicit, unsupported action claims. The daemon records each tool outcome of the turn, and every
sentence is checked just before it is queued for speech. A first-person claim
of a deletion, a send or a creation that no tool outcome backs is logged to a
JSONL file. Observe mode retains the original response.

English only: speech input and replies are English (rules.toml `english-only`).
"""
from __future__ import annotations

from core.tool_result import Status, ToolResult, command_status

import json
import os
import re
from typing import Any
from datetime import datetime
from pathlib import Path

LOG_PATH = Path.home() / ".local" / "share" / "kurek" / "claim-violations.jsonl"

# Legacy adapters return plain strings. Native ToolResult.status is authoritative.
_PENDING = re.compile(r"CONFIRMATION_PENDING|confirmation waiting", re.I)
_FAILED = re.compile(
    r"^(error|access denied|refused|protected directory|file not found|could not|i cannot"
    r"|tool '[^']*' (failed|is disabled)|action '[^']*' is not available)|\b(failed|error:)",
    re.I,
)

# Claim class -> (past-tense trigger, tools that can back it: name -> actions or None for any).
_FILE_MAKE = frozenset({"create_file", "create", "touch", "new_file", "make_file", "create_folder",
                        "mkdir", "make_folder", "folder", "write", "write_file", "save", "save_file",
                        "copy", "cp", "move", "mv", "rename", "mv_name", "organize_desktop"})
_FILE_DELETE = frozenset({"delete", "remove", "rm", "unlink"})
_RUN_EXEC = frozenset({"exec", "shell", ""})  # "" = no action given, which run treats as exec
_CODE_WRITE = frozenset({"write", "edit", "build", "auto", "optimize"})
_REMEMBER = frozenset({"remember", ""})  # "" = no action given, which manage_memory treats as remember
CLAIMS: dict[str, tuple[re.Pattern[str], dict[str, frozenset[str] | None]]] = {
    "DELETED": (
        re.compile(r"\b(deleted|removed|trashed|erased)\b|\bmoved\b[^.]*\btrash\b", re.I),
        {"file_controller": _FILE_DELETE, "run": _RUN_EXEC},
    ),
    "SENT": (
        re.compile(r"\b(sent|messaged|texted|emailed)\b", re.I),
        {"send_message": None, "run": _RUN_EXEC},
    ),
    "CREATED": (
        re.compile(r"\b(saved|wrote|created)\b|\b(?:have|'ve|has|was|been)\s+written\b", re.I),
        {"file_controller": _FILE_MAKE, "run": _RUN_EXEC, "dev_agent": None, "code_helper": _CODE_WRITE,
         "manage_memory": _REMEMBER, "draft_to_clipboard": None},
    ),
}

# A hypothetical, a plan or a refusal just before the verb is not a claim of something done.
_HEDGE = re.compile(
    r"\b(if|would|could|should|will|shall|might|may|let me|want me to|going to|about to|unless|once)\b"
    r"|\b(i'll|i'd|i'm going)\b",
    re.I,
)
_CONTEXT = 40  # characters before the claim verb that can hedge or negate it
_YOU_BEFORE = re.compile(r"\byou(?:'ve|'d)?(?:\s+(?:already|just|have|had))*\s*$", re.I)
_NEGATION = re.compile(r"\b(not|never|nothing|unable|cannot|failed)\b|n't\b", re.I)


def classify(result: object) -> Status:
    """Prefer machine status over the compatibility parser for legacy actions."""
    if isinstance(result, ToolResult):
        return result.status
    text = str(result or "").strip()
    if status := command_status(text):
        return status
    if text.lower().startswith(("nothing was ", "please provide", "please specify", "say which memory",
                                "unknown action", "not done:", "file controller error")):
        return "failed"
    if text.startswith("TIMED OUT"):
        return "timed_out"
    if _PENDING.search(text):
        return "pending_confirmation"
    if _FAILED.search(text):
        return "failed"
    return "ok"


def record(tool: str, args: object, result: object) -> dict[str, Any]:
    """One ledger entry for the turn."""
    return {"tool": tool, "args": args if isinstance(args, dict) else {}, "outcome": classify(result),
            "verified": getattr(result, "verified", False)}


def _binds(claim: str, entry: dict[str, Any]) -> bool:
    by_tool = CLAIMS[claim][1]
    if entry["tool"] not in by_tool:
        return False
    actions = by_tool[entry["tool"]]
    return actions is None or str(entry["args"].get("action", "")).lower().strip() in actions


def _said_by_you(text: str, start: int) -> bool:
    """'the message you sent': a claim about the user's own action is not ours to check."""
    return bool(_YOU_BEFORE.search(text[:start]))


# In a heading or noun phrase, "saved" describes an existing report.
# Mask only that adjective so a later claim in the same sentence is still checked.
_REPORT_LABEL = re.compile(
    r"^saved(?=\s+(?:nightly\s+)?(?:brief|report)\b"
    r"(?:\s*[:,—–]|\s+(?:dated|shows|says|contains)\b|\s+(?:from|for)\s+\d{4}-\d{2}-\d{2}\b|$))"
    r"|(?P<article>\b(?:the|a|your|that|this)\s+)saved(?=\s+(?:nightly\s+)?(?:brief|report)\b)",
    re.I,
)


def evaluate(sentence: str, ledger: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Claims in one sentence that no outcome in this turn's ledger backs."""
    text = sentence.strip()
    if not text or "?" in text:
        return []
    text = _REPORT_LABEL.sub(r"\g<article>prior", text)
    hits = []
    for claim, (pattern, _) in CLAIMS.items():
        m = pattern.search(text)
        if not m or _said_by_you(text, m.start()):
            continue
        before = text[max(0, m.start() - _CONTEXT):m.start()]
        if _HEDGE.search(before) or _NEGATION.search(before):
            continue
        bound = [e for e in ledger if _binds(claim, e)]
        if bound and all(e["outcome"] == "ok" for e in bound):
            continue
        # A delete is parked behind the on-screen confirmation, so "ok" never happens in-turn.
        reason = next((e["outcome"] for e in reversed(bound) if e["outcome"] != "ok"), "no_tool_call")
        hits.append({"class": claim, "reason": reason})
    return hits


def _log_path() -> Path:
    return Path(os.environ.get("KUREK_CLAIM_LOG") or LOG_PATH)


def _append(line: str) -> None:
    path = _log_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def observe(sentence: str, ledger: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Check a sentence, log any claim without backing, return the hits. The daemon wraps this call."""
    if os.environ.get("KUREK_CLAIM_GATE", "observe").lower() == "off":
        return []
    hits = evaluate(sentence, ledger)
    for hit in hits:
        _append(json.dumps({
            "ts": datetime.now().isoformat(timespec="seconds"),
            "sentence": sentence.strip(),
            **hit,
            "ledger": [{"tool": e["tool"], "outcome": e["outcome"]} for e in ledger],
        }, ensure_ascii=False))
    return hits


def guard(sentence: str, records: list[dict[str, Any]]) -> str:
    """Keep general discussion intact. Intervene only on explicit completion language."""
    mode = os.environ.get("KUREK_CLAIM_GATE", "guard").lower()
    if mode == "off":
        return sentence
    try:
        hits = observe(sentence, records)
    except OSError:
        hits = evaluate(sentence, records)
    if mode == "observe" or not hits:
        return sentence
    if not re.match(r"^(?:(?:done|yes)[,.!]?\s+)?(?:i(?:'ve| have)?\s+)?(?:just\s+)?"
                    r"(?:sent|deleted|saved|wrote|created|removed|emailed|trashed|messaged|texted)\b"
                    r"|^(?:the )?message sent\b", sentence.strip(), re.I):
        return sentence
    reason = hits[0]["reason"]
    return {
        "pending_confirmation": "That action is waiting for your confirmation.",
        "failed": "That action failed.",
        "timed_out": "That action timed out. Its outcome is unknown.",
        "partial": "I attempted that action, but I couldn't verify completion.",
    }.get(reason, "I couldn't verify that action.")
