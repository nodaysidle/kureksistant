"""
core/confirm.py — a confirmation the model cannot forge.

THE PROBLEM WITH THE OLD GATE
    computer_settings guarded shutdown and restart like this:

        confirmed = str(params.get("confirmed", "")).lower()
        if confirmed not in ("yes", "true", "1", "confirm"):
            return "Please confirm by calling again with confirmed=yes."

    `confirmed` is a tool parameter, which means the *model* writes it. Nothing
    stops it from sending confirmed=yes on the first call, and nothing checks
    that a human was ever involved. It is a convention, not a gate — and its
    coverage was two actions, so deleting files and switching off the WiFi the
    assistant is talking over went through with no gate at all.

THE DESIGN HERE
    The confirmation token is issued by the *interface*, never by the model:

      1. An action calls `request(...)` with a callable that does the real work.
      2. This module shows a desktop notification through the bound callback and
         returns IMMEDIATELY with a sentence for the model to say out loud.
      3. If — and only if — the user answers yes (by voice, CLI or the phone app),
         the daemon calls `resolve()`, which runs the stored callable on a worker
         thread.

    Nothing blocks. The model keeps talking while the confirmation waits, so this
    costs no latency at all; in fact it is cheaper than the old gate, which
    burned two tool round trips (reject, then re-call) on every shutdown.

WHAT BELONGS HERE AND WHAT DOES NOT
    Only genuinely irreversible things. Anything that can be reversed should be
    done at once and pushed onto core/undo.py instead — undo is faster than a
    question, and an assistant that asks before every action is one nobody uses.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

# A pending confirmation is abandoned after this long. Chosen to outlast a
# normal "hang on, let me look at the screen" pause without leaving a live
# shutdown waiting for a stray "yes" for the rest of the day.
TIMEOUT_SECONDS = 90.0


@dataclass
class _Pending:
    key:     str
    title:   str
    detail:  str
    run:     Callable[[], str]
    at:      float


_pending: Optional[_Pending] = None
_lock = threading.Lock()

# Set once at startup by the daemon (kurek_daemon.py). Signature: (title, detail) -> None
# for show, and () -> None for hide.
_show_cb: Optional[Callable[[str, str], None]] = None
_hide_cb: Optional[Callable[[], None]] = None
_log_cb:  Optional[Callable[[str], None]] = None


def bind(show, hide, log=None) -> None:
    """Wire this module to the daemon's notifications. Called once at startup."""
    global _show_cb, _hide_cb, _log_cb
    _show_cb, _hide_cb, _log_cb = show, hide, log


def _log(msg: str) -> None:
    """Send to the bound log callback; fall back to stdout (journald) otherwise."""
    if _log_cb:
        try:
            _log_cb(msg)
            return
        except Exception:
            pass
    print(f"[Confirm] {msg}", flush=True)


def request(key: str, title: str, detail: str, run: Callable[[], str]) -> str:
    """Park an irreversible action behind the on-screen gate.

    Returns the sentence the tool should hand back to the model — phrased as an
    instruction so the assistant asks the user out loud in its own words,
    rather than reading this string verbatim."""
    global _pending

    if _show_cb is None:
        # No interface bound (headless, or a very early call). Refuse rather
        # than silently performing something irreversible.
        return (f"I cannot confirm '{title}' right now because the interface is "
                f"not available, so I have not done it.")

    with _lock:
        replaced = _pending
        _pending = _Pending(key=key, title=title, detail=detail,
                            run=run, at=time.monotonic())
    if replaced is not None and time.monotonic() - replaced.at <= TIMEOUT_SECONDS:
        _log(f"SYS: Replaced pending confirmation — {replaced.title} (superseded by {title})")

    try:
        _show_cb(title, detail)
    except Exception as e:
        with _lock:
            _pending = None
        return f"Could not ask for confirmation: {e}. Nothing was done."

    _log(f"SYS: Awaiting confirmation — {title}")
    return (
        f"[CONFIRMATION_PENDING] A confirmation is waiting for: {title}. "
        f"Ask the user to answer "
        f"yes or no before you do it. Do not claim it is done."
    )


def resolve(accepted: bool) -> None:
    """Called by the daemon when the user answers yes or no.

    Runs the stored callable on a worker thread, so a slow or machine-stopping
    action never blocks the turn that resolved it."""
    global _pending

    with _lock:
        p, _pending = _pending, None

    if _hide_cb:
        try:
            _hide_cb()
        except Exception:
            pass

    if p is None:
        return

    if time.monotonic() - p.at > TIMEOUT_SECONDS:
        _log(f"SYS: Confirmation expired — {p.title}")
        return

    if not accepted:
        _log(f"SYS: Cancelled — {p.title}")
        return

    def _worker():
        try:
            from core import proactive
            result = p.run() or "Completion unverified."
            proactive.record_completion("confirmation", result)
            _log(f"SYS: Confirmed — {p.title}. {result}")
        except Exception as e:
            _log(f"ERR: {p.title} failed — {e}")
            proactive.record_completion("confirmation", "Error: action failed")

    threading.Thread(target=_worker, daemon=True,
                     name=f"confirm-{p.key}").start()


def is_pending() -> bool:
    """Return True if a confirmation is currently pending and not expired."""
    with _lock:
        if _pending is None:
            return False
        if time.monotonic() - _pending.at > TIMEOUT_SECONDS:
            return False
        return True


def pending_title() -> str:
    """'' when nothing is waiting. Lets an action avoid stacking two banners."""
    with _lock:
        if _pending is None:
            return ""
        if time.monotonic() - _pending.at > TIMEOUT_SECONDS:
            return ""
        return _pending.title
