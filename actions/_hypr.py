"""Hyprland window-manager dispatch shared by open_app / computer_control / computer_settings.

Hyprland >= 0.55 with a Lua config no longer parses `hyprctl dispatch focuswindow ...`;
it prints `error: ...` and still exits 0, so the exit code cannot be trusted. Leading
underscore keeps action_loader from treating this as a tool.
"""
from __future__ import annotations

import json
import subprocess
from typing import Any


def _reply(cmd: list[str]) -> str | None:
    """hyprctl stdout (it prints `error:`/`warning:` there), or None when hyprctl could not be run or exited non-zero."""
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=2.0)
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    return (res.stdout or "").strip().lower()


def _accepted(out: str | None) -> bool:
    # "invalid" is what a pre-Lua Hyprland answers to a Lua expression.
    return out is not None and not out.startswith(("error", "invalid")) and "not found" not in out


def hypr_dispatch(lua_expr: str, legacy: list[str]) -> bool:
    """Run a Hyprland dispatcher; True only if Hyprland accepted and ran it.

    Tries the Lua form first (`lua_expr`, e.g. 'hl.dsp.focus({ workspace = 3 })'), then
    the old-style argv (`legacy`, e.g. ['workspace', '3']) for non-Lua Hyprland."""
    out = _reply(["hyprctl", "dispatch", lua_expr])
    if _accepted(out):
        return True
    if out is not None and out.startswith("warning") and "not found" in out:
        return False  # it parsed and ran; the target is gone, the legacy form would find nothing either
    return _accepted(_reply(["hyprctl", "dispatch", *legacy]))


def active_window_info() -> dict[str, Any] | None:
    """Return active Hyprland window metadata from `hyprctl activewindow -j`, or None."""
    try:
        res = subprocess.run(["hyprctl", "activewindow", "-j"], capture_output=True, text=True, timeout=1.5)
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0 or not (res.stdout or "").strip():
        return None
    try:
        data = json.loads(res.stdout)
    except ValueError:
        return None
    if not isinstance(data, dict) or not (data.get("address") or data.get("class") or data.get("title")):
        return None
    ws = data.get("workspace")
    ws_id = ws.get("id") if isinstance(ws, dict) else None
    ws_name = ws.get("name") if isinstance(ws, dict) else None
    return {
        "address": str(data.get("address") or ""),
        "class": str(data.get("class") or ""),
        "initialClass": str(data.get("initialClass") or ""),
        "title": str(data.get("title") or ""),
        "initialTitle": str(data.get("initialTitle") or ""),
        "workspace_id": ws_id,
        "workspace": ws_name if ws_name is not None else ws_id,
    }


def window_matches(info: dict[str, Any] | None, expected: str) -> bool:
    """True when `expected` matches the active window's address, class, or title."""
    if not info or not expected:
        return False
    needle = expected.strip().lower()
    if not needle:
        return False
    fields = (
        info.get("address", ""),
        info.get("class", ""),
        info.get("initialClass", ""),
        info.get("title", ""),
        info.get("initialTitle", ""),
    )
    return any(needle in str(val).lower() for val in fields if val)


def list_clients() -> list[dict[str, Any]]:
    """Return open Hyprland client dicts from `hyprctl clients -j`, or []."""
    try:
        res = subprocess.run(["hyprctl", "clients", "-j"], capture_output=True, text=True, timeout=1.5)
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0 or not (res.stdout or "").strip():
        return []
    try:
        data = json.loads(res.stdout)
    except ValueError:
        return []
    return data if isinstance(data, list) else []
