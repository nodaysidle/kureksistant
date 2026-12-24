"""
core/dream_cycle.py — Nightly Dream & Alignment Synthesis for Muse Memory.

Flow (runs early morning, reflects on the previous day by default):
  1. Reads the target day's dialogue turns from ~/memory/YYYY-MM-DD.md.
  2. Uses DeepSeek-Flash to compose an evocative prose "dream" reflecting that day.
  3. Writes dream to ~/dreams/YYYY-MM-DD.md (with <!-- prompt_hoisted: false -->).
     If the LLM call fails nothing is written, so the next hourly sweep retries.
  4. Turns the day's new facts and rules into *proposals* in
     ~/kurek_proposed_rules.md (core/proposals.py), each marked fact or rule. It
     sees current learned memory and rules first, so anything already known or
     since corrected is not proposed again. It never writes a file that reaches
     the prompt. A proposal needs the user's own words: the model must quote a
     User line of the day's log, the quote is checked in code and stored as
     "Heard (verbatim)", and a proposal without a real quote is dropped.
  5. Updates ~/ALIGNMENT_STATE.yaml when it exists.
"""
from __future__ import annotations

from typing import TypedDict
import hashlib
import json
import threading
import os
import re
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from core.proposals import PROPOSALS_PATH, propose
from core.rules import RulesError, load_rules
from memory import ledger, reference

HOME = Path.home()
DREAMS_DIR = HOME / "dreams"
MEMORY_DIR = HOME / "memory"
STATE_FILE = HOME / "ALIGNMENT_STATE.yaml"


def _atomic_write_text(path: Path, text: str) -> None:
    """Write via a same-directory temp file + fsync + os.replace (mode 0600 when new)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = path.stat().st_mode & 0o777
    except FileNotFoundError:
        mode = 0o600
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def text_from_llm_response(resp, default: str = "") -> str:
    """Normalise query_deepseek return values (str | dict | None) to plain text."""
    if isinstance(resp, str):
        return resp.strip()
    if isinstance(resp, dict):
        return (resp.get("content") or default).strip()
    return default


_NOTHING_NEW = re.compile(r"^\W*(none|nothing|no (new|explicit|standing|additional)\b)", re.IGNORECASE)


def guidance_items(text: str) -> list[tuple[str, str]]:
    """(kind, bullet) pairs: bullets under a heading that mentions facts are facts,
    everything else is a rule."""
    items, kind = [], "rule"
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("#"):
            kind = "fact" if "fact" in s.casefold() else "rule"
        elif s.startswith(("-", "*", "•")):
            bullet = s.lstrip("-*• ").strip()
            if bullet and not _NOTHING_NEW.match(bullet):
                items.append((kind, bullet))
    return items


def _known_now() -> str:
    """Learned memory and reference facts as they stand today, newest wins."""
    parts = [ledger.prompt_block(reference.MEMORY_FILE_MAX_CHARS), reference.prompt_block()]
    return "\n\n".join(p for p in parts if p).strip()


def _already_known(item: str, known: str) -> bool:
    """True when the proposal's text already appears in memory or the rules."""
    flat = " ".join(item.split()).casefold().strip(" .")
    return len(flat) > 8 and flat in " ".join(known.split()).casefold()


def _fold(text: str) -> str:
    return " ".join(text.split()).casefold()


# Only the **User:** line right after a turn header is the owner's: a reply that contains
# "**User:**" (quoted web text, an injection) must never count as something he said.
_USER_TURN_RE = re.compile(r"^### \[[^\]\n]*\] turn\n\*\*User:\*\*(.*?)(?=\n\*\*Kurek:\*\*|\n### \[|\Z)",
                           re.MULTILINE | re.DOTALL)


def _user_turns(log: str) -> list[str]:
    """What the user said, one folded string per turn: the **User:** line that opens each turn."""
    return [_fold(t) for t in _USER_TURN_RE.findall(log)]


def _existing_rules() -> str:
    try:
        return load_rules().render()
    except RulesError:
        return ""


class Checkpoint(TypedDict):
    digest: str
    prose: list[str]
    completed: int
    proposed: int


_cycle_lock = threading.Lock()


def _batches(text: str, limit: int = 12000):
    """Keep normal turns together. Split oversized turns without dropping any text."""
    batch = ""
    for turn in re.split(r"(?m)(?=^### \[[^\n]+\] turn$)", text):
        if batch.strip() and len(batch) + len(turn) > limit:
            yield batch
            batch = ""
        batch += turn
        while len(batch) > limit:
            yield batch[:limit]
            batch = batch[limit:]
    if batch.strip():
        yield batch


def pending_days() -> list[str]:
    """Retry unfinished days across midnight, excluding the current scheduled sweep."""
    yesterday = (datetime.now() - timedelta(days=1)).date().isoformat()
    return sorted(p.name[1:11] for p in DREAMS_DIR.glob(".????-??-??.progress.json")
                  if p.name[1:11] < yesterday and not (DREAMS_DIR / f"{p.name[1:11]}.md").exists())


def execute_dream_cycle(force: bool = False, day: str | None = None) -> dict:
    with _cycle_lock:
        return _execute(force, day)


def _execute(force: bool = False, day: str | None = None) -> dict:
    """Reflect on ``day`` (YYYY-MM-DD; default: yesterday).

    Returns {"status": "success", "date", "dream_file", "proposals_file", "proposed"},
    {"status": "skipped", "date", "message", "dream_file"} or
    {"status": "error", "date", "message"} (nothing written; safe to retry).
    """
    target_day = day or (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", target_day):
        raise ValueError("Expected YYYY-MM-DD")
    dream_file = DREAMS_DIR / f"{target_day}.md"

    if dream_file.exists() and not force:
        return {
            "status": "skipped",
            "date": target_day,
            "dream_file": str(dream_file),
            "message": f"Dream for {target_day} already exists.",
        }

    # 1. Gather the target day's memory turns
    recent_content = ""
    daily_file = MEMORY_DIR / f"{target_day}.md"
    if daily_file.exists():
        recent_content += daily_file.read_text(encoding="utf-8")
    from memory.forgetting import RetiredFacts
    retired = RetiredFacts()
    recent_content = retired.filter_log(recent_content)
    user_turns = _user_turns(recent_content)  # before the fallbacks below: only the real log counts

    if not recent_content.strip():
        # Fallback to recent core memory
        core_mem = HOME / "MEMORY.md"
        if core_mem.exists():
            recent_content = retired.filter_lines(core_mem.read_text(encoding="utf-8"))[-2000:]

    if not recent_content.strip():
        recent_content = "Quiet day on the workstation. Clean compiling and steady maintenance."

    # 2. Generate Prose Dream via DeepSeek
    from core.llm_client import query_deepseek

    checkpoint = DREAMS_DIR / f".{target_day}.progress.json"
    rules_now = _existing_rules()
    known_now = retired.filter_lines(_known_now())
    known = f"{rules_now}\n{known_now}"
    digest = hashlib.sha256((recent_content + "\0" + known).encode()).hexdigest()
    progress: Checkpoint = {"digest": digest, "prose": [], "completed": 0, "proposed": 0}
    if not force and checkpoint.is_file():
        try:
            saved = json.loads(checkpoint.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            saved = {}
        if (isinstance(saved, dict) and saved.get("digest") == digest
                and isinstance(saved.get("completed"), int) and isinstance(saved.get("proposed"), int)
                and isinstance(saved.get("prose"), list) and all(isinstance(s, str) for s in saved["prose"])
                and 0 <= saved["completed"] <= len(saved["prose"]) <= saved["completed"] + 1):
            progress = Checkpoint(digest=digest, completed=saved["completed"],
                                  proposed=saved["proposed"], prose=saved["prose"])
    proposed = progress["proposed"]
    no_quote = not_found = 0

    def save():
        _atomic_write_text(checkpoint, json.dumps(progress))

    for index, batch in enumerate(_batches(recent_content)):
        if index < progress["completed"]:
            continue
        if index == len(progress["prose"]):
            dream_prompt = f"""You are the subconscious reflective layer of Kurek (JARVIS).
Review the user interactions and activities from {target_day}:

{batch}

Write an evocative, prose reflection ("Dream") summarizing the day's technical achievements, human-agent collaboration, and cognitive themes.
Do not output robotic bullet points. Write 2-3 atmospheric paragraphs.
"""

            resp = query_deepseek(
                messages=[{"role": "user", "content": dream_prompt}],
                model="deepseek-flash"
            )
            dream_prose = text_from_llm_response(resp)
            if not dream_prose:
                msg = f"DeepSeek returned no dream for {target_day}; will retry on the next sweep."
                print(f"[Muse Dream] {msg}", flush=True)
                return {"status": "error", "date": target_day, "message": msg}

            progress["prose"].append(dream_prose)
            save()
        align_prompt = f"""Review the interactions from {target_day} and extract what is new and lasting:

{batch}

Rules the user already has. Do not repeat or rephrase any of them:
{rules_now or "(none)"}

What Kurek knows about the user TODAY (it may have been corrected after {target_day}; it wins over that day's conversation):
{known_now or "(nothing)"}

Return a concise Markdown block with exactly these two sections. End every bullet with " || " and the user's exact words, copied from a **User:** line above:
## Facts about the user
- (lasting facts: identity, setup, tools, places, preferences, one per bullet) || (exact words from a **User:** line)

## Rules for how Kurek should behave
- (standing instructions the user stated or clearly demonstrated, one per bullet) || (exact words from a **User:** line)

Only the user's own words count: leave out anything you saw only in a **Kurek:** line. Leave out anything the rules or today's knowledge already say, anything they contradict (it was corrected), one-off tasks, and remarks about Kurek's own mistakes. If there is nothing new, return exactly: NONE
"""
        align_resp = query_deepseek(
            messages=[{"role": "user", "content": align_prompt}],
            model="deepseek-flash"
        )
        guidance = text_from_llm_response(align_resp)
        if not guidance:
            return {"status": "error", "date": target_day,
                    "message": "Knowledge extraction incomplete. Will resume on the next sweep."}
        for kind, bullet in guidance_items(guidance):
            statement, _, quote = bullet.partition("||")
            statement, quote = statement.strip(), quote.strip().strip("\"“”'").strip()
            if _already_known(statement, known):
                continue
            if not quote:
                no_quote += 1
            elif not any(_fold(quote) in turn for turn in user_turns):
                not_found += 1
            else:
                proposed += propose(f"dream cycle ({target_day})", statement, heard=quote,
                                    source=f"memory/{target_day}.md", kind=kind)
        progress["completed"] = index + 1
        progress["proposed"] = proposed
        save()

    dream_prose = "\n\n".join(progress["prose"])
    # Write Dream Journal
    DREAMS_DIR.mkdir(parents=True, exist_ok=True)
    dream_header = f"""# Dream Journal: {target_day}
<!-- prompt_hoisted: false -->

{dream_prose}
"""
    _atomic_write_text(dream_file, dream_header)
    print(f"[Muse Dream] 🌙 Wrote dream journal: {dream_file.name}", flush=True)

    checkpoint.unlink(missing_ok=True)
    if no_quote or not_found:
        print(f"[Muse Dream] dropped {no_quote + not_found} proposal(s) without the user's own words: "
              f"{no_quote} with no quote, {not_found} whose quote is not in a User line of "
              f"memory/{target_day}.md", flush=True)
    print(f"[Muse Dream] 📝 {proposed} proposal(s) written to {PROPOSALS_PATH.name}", flush=True)

    # 5. Update companion YAML (only if the user created it)
    if STATE_FILE.exists():
        try:
            state = yaml.safe_load(STATE_FILE.read_text(encoding="utf-8")) or {}
            state["last_dream_cycle"] = target_day
            state["last_updated"] = datetime.now().isoformat()
            _atomic_write_text(STATE_FILE, yaml.safe_dump(state, sort_keys=False))
        except Exception as e:
            print(f"[Muse Dream] Could not update {STATE_FILE.name}: {e}", flush=True)
    else:
        print(f"[Muse Dream] {STATE_FILE.name} not present; skipping state update.", flush=True)

    return {
        "status": "success",
        "date": target_day,
        "dream_file": str(dream_file),
        "proposals_file": str(PROPOSALS_PATH),
        "proposed": proposed,
    }
