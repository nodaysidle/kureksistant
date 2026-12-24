"""Structured outcomes with a string view for the existing tool and model APIs."""
from __future__ import annotations

import re
from typing import Literal

Status = Literal["ok", "failed", "pending_confirmation", "timed_out", "partial", "cancelled", "unknown", "not_run"]


class ToolResult(str):
    status: Status
    verified: bool
    evidence: dict

    def __new__(cls, message: str, status: Status, **evidence):
        result = super().__new__(cls, message)
        result.status = status
        result.verified = status == "ok" and bool(evidence)
        result.evidence = evidence
        return result


def verified_write(message, path, content, offset=0):
    expected = content.encode("utf-8")
    with path.open("rb") as stream:
        stream.seek(offset)
        if stream.read(len(expected) + 1) != expected:
            return ToolResult("Could not verify the file contents after writing.", "unknown")
    return ToolResult(message, "ok", path=str(path), bytes_written=len(expected))


def safe_args(args, redact):
    """Retain routing details, excluding payloads, commands, secrets and nested values."""
    return {k: redact(v, 160) for k, v in args.items()
            if k in {"action", "query", "path", "name", "category", "platform"}
            and isinstance(v, str)}


def history_outcomes(records):
    return [{"tool": r["tool"], "outcome": r["outcome"], "verified": r.get("verified", False)}
            for r in records if r["outcome"] != "not_run"]


def command_status(text: str) -> Status | None:
    match = re.match(r"^\[[^\]\n]+\] Exit: (-?\d+) \|", text)
    if match:
        return "ok" if int(match[1]) == 0 else "failed"
    if re.match(r"^\[[^\]\n]+\] OUTPUT LIMIT:", text):
        return "failed"
    return None
