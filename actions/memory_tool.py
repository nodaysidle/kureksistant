"""
Memory tool for Kurek.
Allows storing, recalling and forgetting long-term user facts, preferences, identity, and notes.
Recall searches learned memory, reference facts, Hermes memories (see HERMES_* in .env)
and the daily logs of past conversations. Hermes files are read only, never written here.
"""
import json
import re
import sqlite3
from datetime import datetime

from memory import ledger, recall_index, reference


# Words that appear in nearly every turn; scoring them buries the real hits.
_FILLER = frozenset(
    "about after again all also and any are ask asked before but can could did does done for from "
    "had has have how into its just last let like me more my not now of off on or our out over said "
    "say says so some tell than that the their them then there these they this told to too was we "
    "were what when where which who why will with would you your".split()
)

# The model names a category; the ledger stores one of four kinds.
_KINDS = {
    "identity": "fact",
    "preferences": "preference",
    "projects": "fact",
    "relationships": "fact",
    "wishes": "preference",
    "notes": "note",
}


def _keywords(query: str) -> set[str]:
    return {w for w in re.findall(r"\w+", query.casefold()) if len(w) > 1 and w not in _FILLER}


def _score(text: str, words: set[str]) -> int:
    """How many of the query's keywords begin some word in the text.

    Matching whole-word prefixes keeps "crash" on "crashed" without letting
    "art" hit "start"."""
    text = text.casefold()
    return sum(bool(re.search(rf"\b{re.escape(w)}", text)) for w in words)


def _search_daily_logs(words: set[str], limit: int = 5) -> list[str]:
    """Past turns from the daily logs that best match the keywords, best match first.

    A daily log is what was said, not what is true, so each hit carries its date."""
    return [f"• [Said on {day}] {text[:400]}" for day, text in recall_index.search(words, limit=limit)]


def _recall_line(row) -> str:
    if row["kind"] == "retract":
        return f"• [Retracted #{row['supersedes']}] {row['text']}"
    return f"• [Learned #{row['id']}] {row['text']}"


def _forget(params: dict) -> str:
    target = _as_int(params.get("replaces"))
    if target is None:
        return "Say which memory to forget: pass its #id as replaces."
    reason = params.get("value", "").strip() or "forgotten by the user"
    try:
        ledger.retract(target, reason, f"manage_memory call {datetime.now():%Y-%m-%d}")
    except ledger.LedgerError as e:
        return f"Nothing was forgotten: {e}."
    from core.tool_result import ToolResult
    return ToolResult(f"Forgot memory #{target}.", "ok", memory_id=target)


def _remember_project(project, params):
    from actions._project_memory import field
    from core import confirm
    from core.tool_result import ToolResult

    topic = field(params, "key", 80)
    if not topic or "/" in topic:
        raise ValueError("use a stable topic key without slashes")
    key = f"{project}/{topic}".casefold()
    previous = next((r for r in ledger.project_rows(project) if r["key"] == key), None)
    expected = previous["id"] if previous else None
    if params.get("replaces") is not None and int(params["replaces"]) != expected:
        raise ValueError("that id is not the current entry for this project and topic")

    category = field(params, "category", 30).lower()
    kind = category if category in ("next_step", "decision") else "fact"
    value = field(params, "value", 400)
    reason = field(params, "reason", 400)
    state = field(params, "state", 12).lower()
    if previous and previous["topic"] and kind != previous["kind"]:
        raise ValueError(f"keep category {previous['kind']} for this topic")
    if kind == "next_step":
        state = state or (previous["state"] if previous else None) or "open"
        if state not in ("open", "paused", "done"):
            raise ValueError("use open, paused or done for a next step")
        if previous and not value:
            value = previous["value"]
        if previous and previous["value"] == value and not reason:
            reason = previous["reason"]
    elif state:
        raise ValueError("state applies only to next steps")
    if not value or (kind == "decision" and not reason):
        raise ValueError("include the value and, for decisions, the owner's reason")
    importance = int(params.get("importance", previous["importance"] if previous else 0))
    if importance not in (0, 1, 2):
        raise ValueError("invalid importance")
    expires = previous["expires"] if previous else None
    if params.get("expires"):
        expires = datetime.fromisoformat(params["expires"]).timestamp()
        if expires <= datetime.now().timestamp():
            raise ValueError("expiry must be in the future")
    record = ledger.ProjectRecord(topic, value, state, reason, expected)
    text = f"{topic}: {value}" + (f" [{state}]" if state else "") + (f" (why: {reason})" if reason else "")
    if (previous and previous["topic"] and previous["text"] == f"[{project}] {text}"
            and previous["expires"] == expires and previous["importance"] == importance):
        return ToolResult(f"Already recorded as #{expected}.", "ok", memory_id=expected)

    def save():
        ident = ledger.append(kind, text, "manage_memory confirmed project", project=project, key=topic,
                              heard=value, expires=expires, importance=importance, record=record)
        return ToolResult(f"Saved project memory #{ident}.", "ok", memory_id=ident)

    if confirm.is_pending():
        return ToolResult("Answer the waiting confirmation before adding another record.", "pending_confirmation")
    title = f"Replace project memory #{expected}?" if previous else "Save project memory?"
    details = (f"Previous: {previous['text']}\n" if previous else "") + f"{project} ({kind}): {text}"
    if expires is not None:
        details += f" until {datetime.fromtimestamp(expires):%Y-%m-%d %H:%M}"
    result = confirm.request("project-memory", title, details, save)
    if result.startswith("[CONFIRMATION_PENDING]"):
        return ToolResult(f"{result} Explain the proposed change from this data: {json.dumps(details)}",
                          "pending_confirmation")
    return ToolResult(result, "failed")


def _project_request(params):
    from actions import _project_memory
    from core import context, proactive
    from core.tool_result import ToolResult

    try:
        project = _project_memory.field(params, "project", 160)
        if not project and params.get("action") == "recall" and (queue := proactive.current()):
            project = queue.project
        if not project or project not in context.project_names() or (context.PROJECTS_DIR / project).is_symlink():
            raise ValueError("specify an exact project from ~/dev/nodaysidle")
        if params.get("action", "remember") == "remember":
            return _remember_project(project, params)
        return _project_memory.recall(project, params)
    except (ValueError, TypeError, OverflowError, ledger.LedgerError, OSError, sqlite3.Error) as exc:
        return ToolResult(f"Project memory unavailable: {exc}.", "failed")


def manage_memory(parameters: dict, **kwargs) -> str:
    params = parameters or {}
    action = params.get("action", "remember").lower()

    if action in ("remember", "recall") and (
        "project" in params or params.get("view") in ("project", "timeline")
        or str(params.get("category", "")).lower() in ("decision", "next_step")
        or "state" in params or "reason" in params
    ):
        return _project_request({**params, "action": action})

    if action == "recall":
        from core.tool_result import ToolResult
        words = _keywords(params.get("query", ""))
        if not words:
            return "No search query provided."

        found: list[tuple[int, str]] = []

        # 1. Hermes memories and reference facts (~/MEMORY.md)
        from memory.forgetting import RetiredFacts
        retired = RetiredFacts()
        for label, text in reference.entries():
            if retired.matches(text):
                continue
            if score := _score(text, words):
                found.append((score, f"• [{label}] {text}"))

        # 2. The learned-memory ledger, retractions included so recall shows what was withdrawn
        for row in ledger.relevant(all_projects=True):
            if score := _score(row["text"], words):
                found.append((score, _recall_line(row)))

        found.sort(key=lambda f: f[0], reverse=True)
        lines = [line for _, line in found[:6]] + _search_daily_logs(words)
        if not lines:
            return ToolResult(f"No memories or past conversations found matching '{params.get('query', '')}'.",
                              "ok", count=0)
        return ToolResult(f"Found {len(lines)} matches:\n" + "\n".join(lines), "ok", count=len(lines))

    if action == "forget":
        return _forget(params)

    if action != "remember":
        return "Unknown action: choose remember, recall or forget."
    if params.get("replaces") is not None and _as_int(params["replaces"]) is None:
        return "Nothing was saved: invalid memory id."

    # Default: remember
    key = params.get("key", "").strip()
    value = params.get("value", "").strip()
    category = params.get("category", "notes").strip().lower()
    kind = _KINDS.get(category, "note")

    if not key or not value:
        return "Please provide both a key and a value to remember."

    # Jev System One Triage (calibrated snap judgment)
    jev_meta = _triage_with_jev(key, value)
    if jev_meta:
        inferred_kind = jev_meta.get("kind", kind)
        if inferred_kind in ("preference", "boundary", "fact"):
            kind = inferred_kind

    try:
        expires = None
        if params.get("expires"):
            expires = datetime.fromisoformat(params["expires"]).timestamp()
            if expires <= datetime.now().timestamp():
                raise ledger.LedgerError("expiry must be in the future")
        memory_id = ledger.append(
            kind, f"{key}: {value}", f"manage_memory call {datetime.now():%Y-%m-%d}",
            key=key, supersedes=_as_int(params.get("replaces")),
            expires=expires, importance=int(params.get("importance", 0)),
        )
    except (ledger.LedgerError, TypeError, ValueError, OverflowError) as e:
        return f"Nothing was saved: {e}."

    from core.tool_result import ToolResult
    return ToolResult(f"Remembered: {kind}/{key} = {value} (saved as memory #{memory_id}).", "ok", memory_id=memory_id)


def _as_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _triage_with_jev(key: str, value: str) -> dict | None:
    try:
        from memory.config_manager import typesafe_client
        client = typesafe_client()
        if client is None:
            return None
        from typesafe_sdk import Choice, Score
        resp = client.system_one(
            state={"key": key, "value": value},
            questions={
                "kind": Choice(
                    instructions="What category best describes this information?",
                    criteria={
                        "preference": "User likes, dislikes, habits, or technical preferences",
                        "boundary": "Strict operational rule, forbidden behavior, or hard constraint",
                        "fact": "Static technical, hardware, location, or project detail",
                        "transient": "Temporary note, short-term task, or conversational passing detail",
                        "other": "None of the above"
                    }
                ),
                "salience": Score(
                    instructions="How critical is this memory for future interactions?",
                    criteria=[
                        "Disposable note or temporary context",
                        "Useful contextual detail",
                        "Permanent core preference, strict boundary, or system constraint"
                    ]
                )
            }
        )
        return {
            "kind": resp.answers["kind"].choice,
            "salience": resp.answers["salience"].score,
            "confidence": resp.answers["salience"].confidence
        }
    except Exception as e:
        print(f"[Memory Tool Jev Notice] {e}")
        return None


TOOL = {
    "name": "manage_memory",
    "description": "Store, recall or forget persistent facts, personal identity, user preferences, projects, relationships, or notes. Remember only on explicit request. For project decisions and next steps use remember with project, category and a stable key. Wait for human confirmation. For where we left off use recall with view=project. For what changed or why use recall with view=timeline. Historical values are not current. Use action='recall' to search learned memory, reference facts, Hermes memories and the daily logs of past conversations (each past-conversation hit carries its date). Use action='forget' with the #id of a learned memory to withdraw it, keeping the reason. Pass replaces=<#id> to correct an earlier learned memory.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "'remember' to save a new fact, 'recall' to search stored facts, or 'forget' to withdraw a memory by #id",
                "enum": ["remember", "recall", "forget"]
            },
            "project": {"type": "STRING", "description": "Optional exact repository name for project-specific knowledge only."},
            "view": {"type": "STRING", "enum": ["project", "timeline"], "description": "Project snapshot with current facts, local Git and reminders, or revision history. Specify project when known. Omit query for all topics."},
            "since": {"type": "STRING", "description": "Inclusive local YYYY-MM-DD for project records."},
            "until": {"type": "STRING", "description": "Inclusive local YYYY-MM-DD for project records."},
            "reason": {"type": "STRING", "description": "Owner's rationale. Required for decision. Ask if missing, never invent a reason."},
            "state": {"type": "STRING", "enum": ["open", "paused", "done"], "description": "For next_step. Reuse its key to change state. Omit value to keep the task."},
            "expires": {"type": "STRING", "description": "Only for explicit temporary facts, ISO date and time when the fact stops applying."},
            "importance": {"type": "INTEGER", "description": "0 normal, 1 important, 2 explicit lasting constraint."},
            "category": {
                "type": "STRING",
                "description": "Use decision or next_step with an explicit project. Reuse the same topic key for revisions.",
                "enum": ["identity", "preferences", "projects", "relationships", "wishes", "notes", "decision", "next_step"]
            },
            "key": {
                "type": "STRING",
                "description": "Short descriptor key (e.g. 'favorite_coffee', 'sister_name', 'current_project')"
            },
            "value": {
                "type": "STRING",
                "description": "The fact or detail to remember; for forget, why it is being withdrawn"
            },
            "replaces": {
                "type": "INTEGER",
                "description": "For remember: the #id of an earlier learned memory this one corrects or replaces. For forget: the #id of the memory to withdraw"
            },
            "query": {
                "type": "STRING",
                "description": "For recall: several keywords and synonyms separated by spaces, e.g. 'phone apk android crash rotate'. Any keyword can match; more matches rank higher."
            }
        },
        "required": ["action"]
    },
    "handler": manage_memory,
}
