"""
memory/ledger.py — append-only memory with provenance.

Rows are only ever added: triggers abort UPDATE and DELETE. Every row carries a
source, and a correction is a new row whose `supersedes` points at the one it
replaces, so history stays and the prompt sees only rows nothing has replaced.
A retraction is a kind='retract' row marked the same way; it is bookkeeping and
never reaches the prompt.
"""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from memory.atomic_io import chmod_private
from memory.paths import db_path as _default_db_path

_INITIAL_DB_PATH = _default_db_path()
DB_PATH: Path = _INITIAL_DB_PATH

_lock = threading.Lock()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    kind       TEXT NOT NULL,
    key        TEXT,
    text       TEXT NOT NULL CHECK (length(trim(text)) > 0),
    heard      TEXT,
    source     TEXT NOT NULL CHECK (length(trim(source)) > 0),
    supersedes INTEGER REFERENCES ledger(id)
);
CREATE TABLE IF NOT EXISTS memory_metadata (
    memory_id INTEGER PRIMARY KEY REFERENCES ledger(id),
    project TEXT, expires REAL, importance INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS project_records (
    memory_id INTEGER PRIMARY KEY REFERENCES ledger(id),
    topic TEXT NOT NULL, value TEXT NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ledger_replacements ON ledger(supersedes);
CREATE INDEX IF NOT EXISTS metadata_project ON memory_metadata(project);
CREATE TRIGGER IF NOT EXISTS ledger_no_update BEFORE UPDATE ON ledger
BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;
CREATE TRIGGER IF NOT EXISTS ledger_no_delete BEFORE DELETE ON ledger
BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;
"""

_ACTIVE = "SELECT * FROM ledger l WHERE NOT EXISTS (SELECT 1 FROM ledger n WHERE n.supersedes = l.id)"

PROMPT_HEADER = (
    "[LEARNED MEMORY]\n"
    "Learned from conversations, newest wins: an entry replaces the one it supersedes. "
    "[USER RULES] outrank all of it. Entries marked 'set by the user' were confirmed by the "
    "user outside the chat: treat them as current, over older chat turns and recalled logs, "
    "without asking again. To correct an entry, call manage_memory with replaces=<its #id>."
)

_warned_cut: set[int] = set()


class LedgerError(Exception):
    pass


def resolve_db_path(db_path: Path | None = None) -> Path:
    """Resolve the DB path, honoring explicit args, monkeypatched DB_PATH, or XDG env."""
    if db_path is not None:
        return db_path
    if DB_PATH != _INITIAL_DB_PATH:
        return DB_PATH
    return _default_db_path()


def _connect(db_path: Path | None) -> sqlite3.Connection:
    path = resolve_db_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10.0, isolation_level=None)
    chmod_private(path, f"{path}-wal", f"{path}-shm")
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    return conn


@dataclass(frozen=True)
class ProjectRecord:
    topic: str
    value: str
    state: str
    reason: str
    expected_id: int | None


def project_rows(project: str, *, history: bool = False, db_path: Path | None = None) -> list[sqlite3.Row]:
    """Walk backwards from live tips only. Withdrawing or expiring a tip hides its lineage."""
    with _lock:
        conn = _connect(db_path)
        try:
            return conn.execute("""
                WITH RECURSIVE versions(id, previous, successor) AS (
                    SELECT l.id,l.supersedes,NULL FROM memory_metadata m JOIN ledger l ON l.id=m.memory_id
                    WHERE m.project=:project AND (m.expires IS NULL OR m.expires>:now)
                    AND NOT EXISTS (SELECT 1 FROM ledger n WHERE n.supersedes=l.id)
                    UNION ALL
                    SELECT l.id,l.supersedes,v.id FROM versions v JOIN ledger l ON l.id=v.previous
                    JOIN memory_metadata m ON m.memory_id=l.id
                    WHERE :history AND m.project=:project AND (m.expires IS NULL OR m.expires>:now)
                )
                SELECT l.*, v.successor, m.expires, m.importance, p.topic,p.value,p.state,p.reason
                FROM versions v JOIN ledger l ON l.id=v.id
                JOIN memory_metadata m ON m.memory_id=l.id
                LEFT JOIN project_records p ON p.memory_id=l.id
                ORDER BY l.id DESC
            """, {"project": project, "history": history, "now": datetime.now().timestamp()}).fetchall()
        finally:
            conn.close()


def append(kind: str, text: str, source: str, *, key: str | None = None,
           heard: str | None = None, supersedes: int | None = None,
           db_path: Path | None = None, project: str | None = None,
           expires: float | None = None, importance: int = 0,
           record: ProjectRecord | None = None) -> int:
    """Add a row and return its id.

    A row with the same key as an active one supersedes it unless `supersedes` names
    another. Re-saving text that is already active returns the existing id, and the
    row it was meant to replace is still retired (a retract row "same as #id")."""
    text, source = " ".join(str(text).split()), " ".join(str(source).split())
    if not text or not source:
        raise LedgerError("text and source are both required")
    key = " ".join(key.split()).casefold() if key and key.strip() else None

    if importance not in (0, 1, 2):
        raise LedgerError("invalid importance")
    if project:
        key = f"{project.casefold()}/{key}" if key else None
        text = f"[{project}] {text}"

    with _lock:
        conn = _connect(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            # The row this save replaces: an explicit `supersedes`, else the active row with the same key.
            target = None
            replaced = False
            if supersedes is not None:
                if not conn.execute("SELECT 1 FROM ledger WHERE id = ?", (supersedes,)).fetchone():
                    raise LedgerError(f"no memory #{supersedes} to replace")
                replaced = conn.execute("SELECT 1 FROM ledger WHERE supersedes = ?",
                                        (supersedes,)).fetchone() is not None
                target = None if replaced else supersedes
            elif key:
                prev = conn.execute(f"SELECT id FROM ({_ACTIVE}) WHERE key = ? AND kind != 'retract' "
                                    "ORDER BY id DESC", (key,)).fetchone()
                target = prev["id"] if prev else None
            # Recheck the version the owner saw under the same lock as the insert.
            if record is not None:
                if not project or key != f"{project.casefold()}/{record.topic.casefold()}" or supersedes is not None:
                    raise LedgerError("invalid project record key")
                if expires is not None and expires <= datetime.now().timestamp():
                    raise LedgerError("expiry has passed")
                if target is not None:
                    meta = conn.execute("SELECT project,expires FROM memory_metadata WHERE memory_id=?", (target,)).fetchone()
                    if not meta or meta["project"] != project:
                        raise LedgerError("project scope mismatch")
                    if meta["expires"] is not None and meta["expires"] <= datetime.now().timestamp():
                        target = None
                if target != record.expected_id:
                    raise LedgerError("project memory changed, review the current entry first")
            elif target is not None and conn.execute(
                "SELECT 1 FROM project_records WHERE memory_id=?", (target,)
            ).fetchone():
                raise LedgerError("use the project and topic to update this record")
            # Same text already active (retract rows hold a reason, not a memory: never a match).
            dup = conn.execute(f"SELECT id FROM ({_ACTIVE}) WHERE text = ? AND kind != 'retract'",
                               (text,)).fetchone()
            if record is not None:
                # The tool handles idempotency before asking. A newly confirmed
                # version must own its metadata, even if a flat note has the same text.
                dup = None
            if dup and target == dup["id"]:
                meta = conn.execute(
                    "SELECT expires,importance FROM memory_metadata WHERE memory_id=?", (target,)
                ).fetchone()
                if meta and (meta["expires"] != expires or meta["importance"] != importance):
                    dup = None
                elif not meta and (expires is not None or importance):
                    dup = None
            if dup:
                if target is not None and target != dup["id"]:
                    # The correction must still land: retire the replaced row, keep the existing text.
                    conn.execute(
                        "INSERT INTO ledger (ts, kind, key, text, heard, source, supersedes) VALUES (?,?,?,?,?,?,?)",
                        (datetime.now().isoformat(timespec="seconds"), "retract", None,
                         f"same as #{dup['id']}", None, source, target),
                    )
                conn.execute("COMMIT")
                return int(dup["id"])
            if replaced:
                raise LedgerError(f"memory #{supersedes} was already replaced or forgotten")
            supersedes = target
            cur = conn.execute(
                "INSERT INTO ledger (ts, kind, key, text, heard, source, supersedes) VALUES (?,?,?,?,?,?,?)",
                (datetime.now().isoformat(timespec="seconds"), kind, key, text, heard, source, supersedes),
            )
            rowid = cur.lastrowid
            if rowid is None:
                raise RuntimeError("ledger insert returned no row id")
            if project or expires or importance:
                conn.execute("INSERT INTO memory_metadata VALUES (?,?,?,?)", (rowid, project, expires, importance))
            if record is not None:
                conn.execute("INSERT INTO project_records VALUES (?,?,?,?,?)",
                             (rowid, record.topic, record.value, record.state, record.reason))
            conn.execute("COMMIT")
            return rowid
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def retract(target_id: int, reason: str, source: str, *, db_path: Path | None = None) -> int:
    """Withdraw memory #target_id, keeping the row, and return the retraction's id.

    History stays: the target is superseded by a kind='retract' row that records
    why. The target leaves the prompt block; `active()` still lists both."""
    reason, source = " ".join(str(reason).split()), " ".join(str(source).split())
    if not reason or not source:
        raise LedgerError("a retraction needs a reason and a source")

    with _lock:
        conn = _connect(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM ledger WHERE id = ?", (target_id,)).fetchone():
                raise LedgerError(f"no memory #{target_id} to forget")
            if conn.execute("SELECT 1 FROM ledger WHERE supersedes = ?",
                            (target_id,)).fetchone():
                raise LedgerError(f"memory #{target_id} was already replaced or forgotten")
            cur = conn.execute(
                "INSERT INTO ledger (ts, kind, key, text, heard, source, supersedes) VALUES (?,?,?,?,?,?,?)",
                (datetime.now().isoformat(timespec="seconds"), "retract", None, reason, None,
                 source, int(target_id)),
            )
            rowid = cur.lastrowid
            if rowid is None:
                raise RuntimeError("ledger insert returned no row id")
            conn.execute("COMMIT")
            return rowid
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def active(db_path: Path | None = None) -> list[sqlite3.Row]:
    """Rows nothing has replaced, oldest first."""
    with _lock:
        conn = _connect(db_path)
        try:
            return conn.execute(f"{_ACTIVE} ORDER BY id").fetchall()
        finally:
            conn.close()


# Sources Kurek writes during a chat. A correction from any other source was made outside it.
_CHAT_SOURCES = ("manage_memory", "daily/", "jev")


def origin(source: str) -> str:
    """Where an entry came from, in the words the prompt shows."""
    if source.startswith("manage_memory"):
        return "said in chat"
    if source.startswith(_CHAT_SOURCES):
        return "inferred from chat"
    return "set by the user"


def outside_correction_ts(db_path: Path | None = None) -> str:
    """When memory was last corrected outside the chat (by hand or by another agent), or "".

    Chat turns from before then may still repeat what was corrected, and the model
    believes the chat over the memory block, so those turns stop going to the model."""
    with _lock:
        conn = _connect(db_path)
        try:
            rows = conn.execute(
                "SELECT ts, source FROM ledger WHERE supersedes IS NOT NULL ORDER BY id DESC"
            ).fetchall()
        finally:
            conn.close()
    return next((r["ts"] for r in rows if not r["source"].startswith(_CHAT_SOURCES)), "")


def relevant(db_path: Path | None = None, *, project: str | None = None, all_projects: bool = False) -> list[sqlite3.Row]:
    """Apply scope and lifetime at read time. Keep the audit view in active() unchanged."""
    with _lock:
        conn = _connect(db_path)
        try:
            return conn.execute(
                f"""SELECT l.* FROM ({_ACTIVE}) l LEFT JOIN memory_metadata m ON l.id=m.memory_id
                WHERE (m.expires IS NULL OR m.expires>?) AND (? OR m.project IS NULL OR m.project=?)
                ORDER BY coalesce(m.importance,0), l.id""",
                (datetime.now().timestamp(), all_projects, project),
            ).fetchall()
        finally:
            conn.close()


def prompt_block(limit: int, db_path: Path | None = None, *, project: str | None = None) -> str:
    """The learned-memory section of the system prompt, or "" when empty.

    Over `limit` the oldest rows are left out, with a warning once per row count."""
    rows = [r for r in relevant(db_path, project=project) if r["kind"] != "retract"]
    if not rows:
        return ""
    lines = [f"- [#{r['id']}] ({r['kind']}, {r['ts'][:10]}, {origin(r['source'])}) {r['text']}" for r in rows]
    kept = len(lines)
    while kept > 1 and len(PROMPT_HEADER) + sum(len(ln) + 1 for ln in lines[-kept:]) > limit:
        kept -= 1
    if kept < len(lines) and len(lines) not in _warned_cut:
        _warned_cut.add(len(lines))
        print(f"[Kurek Memory] WARNING: ledger has {len(lines)} active entries; only the newest "
              f"{kept} fit in {limit} chars. Raise KUREK_MEMORY_FILE_MAX_CHARS.", flush=True)
    hidden = len(lines) - kept
    note = [f"- ({hidden} older entries are not shown here; call manage_memory recall to find them.)"] if hidden else []
    return PROMPT_HEADER + "\n" + "\n".join(note + lines[-kept:])


def retired(db_path: Path | None = None) -> list[sqlite3.Row]:
    """Superseded values, excluding duplicates still present under an active id."""
    with _lock:
        conn = _connect(db_path)
        try:
            return conn.execute(
                f"""WITH live AS (
                        SELECT a.text, p.value, p.reason FROM ({_ACTIVE}) a
                        LEFT JOIN memory_metadata m ON a.id=m.memory_id
                        LEFT JOIN project_records p ON a.id=p.memory_id
                        WHERE a.kind!='retract' AND (m.expires IS NULL OR m.expires>:now)
                    )
                    SELECT l.key,l.text,
                        CASE WHEN p.value IS NULL OR NOT EXISTS
                            (SELECT 1 FROM live WHERE value=p.value) THEN l.heard END AS heard,
                        CASE WHEN NOT EXISTS (SELECT 1 FROM live WHERE reason=p.reason)
                             THEN p.reason END AS reason
                    FROM ledger l LEFT JOIN memory_metadata m ON l.id=m.memory_id
                    LEFT JOIN project_records p ON p.memory_id=l.id
                    WHERE l.kind!='retract' AND (m.expires<=:now OR EXISTS
                        (SELECT 1 FROM ledger n WHERE n.supersedes=l.id))
                    AND NOT EXISTS (SELECT 1 FROM live WHERE text=l.text)""",
                {"now": datetime.now().timestamp()}
            ).fetchall()
        finally:
            conn.close()
