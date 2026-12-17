import io
import json
import platform
import re
import shutil
import string
import subprocess
import sys
import time
import random
from pathlib import Path

from actions import _wtype
from actions._hypr import active_window_info, hypr_dispatch, list_clients, window_matches

try:
    import pyautogui
    pyautogui.FAILSAFE = True
    pyautogui.PAUSE    = 0.05
    _PYAUTOGUI = True
except ImportError:
    _PYAUTOGUI = False

try:
    import pyperclip
    _PYPERCLIP = True
except ImportError:
    _PYPERCLIP = False

def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


_BASE         = _base_dir()
_CONFIG_PATH  = _BASE / "config" / "api_keys.json"

def _load_config() -> dict:
    try:
        return json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}

def _platform_os() -> str:
    return {"Darwin": "mac", "Linux": "linux"}.get(
        platform.system(), "linux"
    )

def _get_os() -> str:
    real = _platform_os()
    cfg = _load_config().get("os_system", "").lower()
    if cfg in ("mac", "linux") and cfg == real:
        return cfg
    return real


def _get_api_key() -> str:
    from memory.config_manager import get_gemini_key
    return get_gemini_key()

_SAFE_SCREENSHOT_ROOTS = (
    Path.home(),
)

def _safe_screenshot_path(requested: str | None) -> Path:
    fallback = Path.home() / "Desktop" / "jarvis_screenshot.png"
    if not requested:
        return fallback
    try:
        p = Path(requested).expanduser().resolve()
        for root in _SAFE_SCREENSHOT_ROOTS:
            if p.is_relative_to(root.resolve()):
                p.parent.mkdir(parents=True, exist_ok=True)
                return p
    except Exception:
        pass
    return fallback

def _require_pyautogui():
    if not _PYAUTOGUI:
        raise RuntimeError("PyAutoGUI not installed. Run: pip install pyautogui")

_FIRST_NAMES = [
    "Alex", "Jordan", "Taylor", "Morgan", "Casey", "Riley", "Drew", "Quinn",
    "Avery", "Blake", "Cameron", "Dakota", "Emerson", "Finley", "Harper",
]
_LAST_NAMES = [
    "Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller",
    "Davis", "Wilson", "Moore", "Taylor", "Anderson", "Thomas", "Jackson",
]
_DOMAINS = ["gmail.com", "yahoo.com", "outlook.com", "proton.me", "mail.com"]


def _random_data(data_type: str) -> str:
    dt = data_type.lower().strip()

    if dt == "first_name":
        return random.choice(_FIRST_NAMES)

    if dt == "last_name":
        return random.choice(_LAST_NAMES)

    if dt == "name":
        return f"{random.choice(_FIRST_NAMES)} {random.choice(_LAST_NAMES)}"

    if dt == "email":
        first = random.choice(_FIRST_NAMES).lower()
        last  = random.choice(_LAST_NAMES).lower()
        num   = random.randint(10, 999)
        return f"{first}.{last}{num}@{random.choice(_DOMAINS)}"

    if dt == "username":
        return f"{random.choice(_FIRST_NAMES).lower()}{random.randint(100, 9999)}"

    if dt == "password":
        chars = string.ascii_letters + string.digits + "!@#$%"
        raw   = (
            random.choice(string.ascii_uppercase)
            + random.choice(string.digits)
            + random.choice("!@#$%")
            + "".join(random.choices(chars, k=9))
        )
        return "".join(random.sample(raw, len(raw)))

    if dt == "phone":
        return f"+1{random.randint(200,999)}{random.randint(1_000_000, 9_999_999)}"

    if dt == "birthday":
        y = random.randint(1980, 2000)
        m = random.randint(1, 12)
        d = random.randint(1, 28)
        return f"{m:02d}/{d:02d}/{y}"

    if dt == "address":
        num    = random.randint(100, 9999)
        street = random.choice(["Main St", "Oak Ave", "Park Blvd", "Elm St", "Cedar Ln"])
        return f"{num} {street}"

    if dt == "zip_code":
        return str(random.randint(10000, 99999))

    if dt == "city":
        return random.choice(["New York", "Los Angeles", "Chicago", "Houston", "Phoenix"])

    return f"random_{data_type}_{random.randint(1000, 9999)}"

def _parse_kv_fact(text: str) -> tuple[str, str] | None:
    """Parse '- key: value' or 'key: value' into (lowercase_key, value)."""
    cleaned = str(text).lstrip("-").strip()
    if ":" not in cleaned:
        return None
    k, v = cleaned.split(":", 1)
    k_norm = k.strip().lower()
    v_norm = v.strip()
    if not k_norm or not v_norm:
        return None
    return k_norm, v_norm


def _user_profile() -> dict:
    """Read identity fields from reference facts and active ledger entries (ledger wins)."""
    profile: dict[str, str] = {}
    try:
        from memory import reference

        for _label, text in reference.entries():
            parsed = _parse_kv_fact(text)
            if parsed:
                profile[parsed[0]] = parsed[1]
    except Exception as e:
        print(f"[ComputerControl] Error loading reference profile: {e}")

    try:
        from memory import ledger

        for row in ledger.active():
            if row["kind"] == "retract":
                continue
            raw_text = str(row["text"]).lstrip("-").strip()
            key_col = (row["key"] or "").strip().lower() if "key" in row.keys() else ""
            if key_col:
                prefix = f"{key_col}:"
                val = raw_text[len(prefix):].strip() if raw_text.lower().startswith(prefix) else raw_text
                if val:
                    profile[key_col] = val
            else:
                parsed = _parse_kv_fact(raw_text)
                if parsed:
                    profile[parsed[0]] = parsed[1]
    except Exception as e:
        print(f"[ComputerControl] Error loading ledger profile: {e}")

    return profile

def _type(text: str, interval: float = 0.03) -> str:
    if _wtype.available():
        time.sleep(0.3)
        err = _wtype.run(_wtype.text_argv(text))
        if err:
            return f"Typing failed (wtype): {err}"
        return f"Typed: {text[:60]}{'…' if len(text) > 60 else ''}"
    _require_pyautogui()
    time.sleep(0.3)
    pyautogui.typewrite(text, interval=interval)
    return f"Typed: {text[:60]}{'…' if len(text) > 60 else ''}"


def _smart_type(text: str, clear_first: bool = True) -> str:
    if _wtype.available():
        if clear_first:
            _clear_field()
            time.sleep(0.1)
        err = _wtype.run(_wtype.text_argv(text))
        if err:
            return f"Typing failed (wtype): {err}"
        return f"Smart-typed: {text[:60]}{'…' if len(text) > 60 else ''}"
    _require_pyautogui()
    if clear_first:
        _clear_field()
        time.sleep(0.1)

    if len(text) > 20 and _PYPERCLIP:
        pyperclip.copy(text)
        time.sleep(0.1)
        paste_key = "command" if _get_os() == "mac" else "ctrl"
        pyautogui.hotkey(paste_key, "v")
        return f"Smart-typed (clipboard): {text[:60]}{'…' if len(text) > 60 else ''}"

    pyautogui.typewrite(text, interval=0.04)
    return f"Smart-typed: {text[:60]}{'…' if len(text) > 60 else ''}"


def _click(x=None, y=None, button: str = "left", clicks: int = 1) -> str:
    _require_pyautogui()
    if x is not None and y is not None:
        pyautogui.click(x, y, button=button, clicks=clicks)
        return f"{'Double-c' if clicks == 2 else 'C'}licked ({x}, {y}) [{button}]"
    pyautogui.click(button=button, clicks=clicks)
    return f"Clicked at current position [{button}]"


def _hotkey(*keys) -> str:
    if _wtype.available():
        err = _wtype.run(_wtype.hotkey_argv(*keys))
        if err:
            return f"Hotkey {'+'.join(keys)} failed (wtype): {err}"
        return f"Hotkey: {'+'.join(keys)}"
    _require_pyautogui()
    pyautogui.hotkey(*keys)
    return f"Hotkey: {'+'.join(keys)}"


def _press(key: str) -> str:
    if _wtype.available():
        err = _wtype.run(_wtype.key_argv(key))
        if err:
            return f"Pressing {key} failed (wtype): {err}"
        return f"Pressed: {key}"
    _require_pyautogui()
    pyautogui.press(key)
    return f"Pressed: {key}"


def _scroll(direction: str = "down", amount: int = 3) -> str:
    _require_pyautogui()
    vertical   = direction in ("up", "down")
    clicks     = amount if direction in ("up", "right") else -amount
    pyautogui.scroll(clicks) if vertical else pyautogui.hscroll(clicks)
    return f"Scrolled {direction} ×{amount}"


def _move(x: int, y: int, duration: float = 0.3) -> str:
    _require_pyautogui()
    pyautogui.moveTo(x, y, duration=duration)
    return f"Mouse → ({x}, {y})"


def _drag(x1: int, y1: int, x2: int, y2: int, duration: float = 0.5) -> str:
    _require_pyautogui()
    pyautogui.moveTo(x1, y1, duration=0.2)
    pyautogui.dragTo(x2, y2, duration=duration, button="left")
    return f"Dragged ({x1},{y1}) → ({x2},{y2})"


def _clipboard_get() -> str:
    if _PYPERCLIP:
        return pyperclip.paste()
    _hotkey("ctrl", "c")
    time.sleep(0.2)
    return "(copied — pyperclip unavailable for read)"


def _clipboard_paste(text: str) -> str:
    if _PYPERCLIP:
        pyperclip.copy(text)
        time.sleep(0.1)
        if _wtype.available():
            err = _wtype.run(_wtype.hotkey_argv("ctrl", "v"))
            if err:
                return f"Paste failed (wtype): {err}"
            return f"Pasted: {text[:60]}{'…' if len(text) > 60 else ''}"
        _require_pyautogui()
        paste_key = "command" if _get_os() == "mac" else "ctrl"
        pyautogui.hotkey(paste_key, "v")
        return f"Pasted: {text[:60]}{'…' if len(text) > 60 else ''}"
    return "pyperclip not available"


def _screenshot(save_path: str | None = None) -> str:
    path = _safe_screenshot_path(save_path)
    if shutil.which("grim"):
        try:
            subprocess.run(["grim", str(path)], check=True, capture_output=True, timeout=5.0)
            return f"Screenshot saved: {path}"
        except Exception as e:
            print(f"[ComputerControl] grim screenshot failed: {e}")
    if shutil.which("screencapture"):
        try:
            subprocess.run(["screencapture", "-x", str(path)], check=True, capture_output=True, timeout=5.0)
            return f"Screenshot saved: {path}"
        except Exception as e:
            print(f"[ComputerControl] screencapture failed: {e}")
    _require_pyautogui()
    img  = pyautogui.screenshot()
    img.save(str(path))
    return f"Screenshot saved: {path}"


def _clear_field() -> str:
    if _wtype.available():
        err = (_wtype.run(_wtype.hotkey_argv("ctrl", "a"))
               or _wtype.run(_wtype.key_argv("delete")))
        return f"Clear field failed (wtype): {err}" if err else "Field cleared"
    _require_pyautogui()
    select_key = "command" if _get_os() == "mac" else "ctrl"
    pyautogui.hotkey(select_key, "a")
    time.sleep(0.1)
    pyautogui.press("delete")
    return "Field cleared"

def _focus_window(title: str) -> str:
    os_name = _get_os()

    if os_name == "mac":
        script = (
            f'tell application "System Events" to '
            f'set frontmost of (first process whose name contains "{title}") to true'
        )
        try:
            subprocess.run(
                ["osascript", "-e", script],
                capture_output=True, timeout=5,
            )
            time.sleep(0.3)
            return f"Focused window: {title}"
        except Exception as e:
            return f"focus_window (macOS) failed: {e}"

    if os_name == "linux":
        if shutil.which("hyprctl"):
            try:
                res = subprocess.run(["hyprctl", "clients", "-j"], capture_output=True, text=True, timeout=2.0)
                if res.returncode == 0 and res.stdout.strip():
                    clients = json.loads(res.stdout)
                    clean_target = re.sub(r"[^a-zA-Z0-9]", "", title).lower()
                    target_lower = title.lower()
                    match = None
                    for c in clients:
                        props = [c.get("class", ""), c.get("title", ""), c.get("initialClass", ""), c.get("initialTitle", "")]
                        if any(target_lower in p.lower() for p in props if p):
                            match = c
                            break
                        if any(clean_target in re.sub(r"[^a-zA-Z0-9]", "", p).lower() for p in props if p):
                            match = c
                            break
                    if match:
                        ws_id = match.get("workspace", {}).get("id")
                        done = True
                        if ws_id is not None:
                            done = hypr_dispatch(f"hl.dsp.focus({{ workspace = {int(ws_id)} }})", ["workspace", str(ws_id)])
                        addr = match.get("address")
                        if addr:
                            done = hypr_dispatch(f"hl.dsp.focus({{ window = {json.dumps(f'address:{addr}')} }})",
                                                 ["focuswindow", f"address:{addr}"]) and done
                        if not done:
                            return f"Found window '{match.get('title') or title}' but Hyprland did not accept the focus request."
                        time.sleep(0.3)
                        return f"Focused window: {match.get('title') or title} (workspace {ws_id})"
            except Exception as e:
                print(f"[ComputerControl] Hyprland focus error: {e}")
        try:
            result = subprocess.run(
                ["wmctrl", "-a", title],
                capture_output=True, timeout=5,
            )
            if result.returncode == 0:
                time.sleep(0.3)
                return f"Focused window: {title}"
        except FileNotFoundError:
            pass
        try:
            result = subprocess.run(
                ["xdotool", "search", "--name", title, "windowactivate"],
                capture_output=True, timeout=5,
            )
            if result.returncode != 0:
                return f"Could not find a window matching '{title}'."
            time.sleep(0.3)
            return f"Focused window: {title}"
        except FileNotFoundError:
            return "focus_window (Linux) requires wmctrl or xdotool"
        except Exception as e:
            return f"focus_window (Linux) failed: {e}"

    return f"focus_window: unknown OS '{os_name}'"

def _screen_find(description: str) -> tuple[int, int] | None:
    api_key = _get_api_key()
    if not api_key:
        print("[ComputerControl] ⚠️ No API key for screen_find")
        return None

    try:
        from google import genai
        from google.genai import types as gtypes

        _require_pyautogui()
        w, h  = pyautogui.size()
        img   = pyautogui.screenshot()
        buf   = io.BytesIO()
        img.save(buf, format="PNG")
        image_bytes = buf.getvalue()

        client = genai.Client(api_key=api_key, http_options={"timeout": 60_000})
        prompt = (
            f"This is a screenshot of a {w}×{h} pixel screen. "
            f"Locate the UI element described as: '{description}'. "
            f"Reply with ONLY the center coordinates as: x,y "
            f"If the element is not visible, reply: NOT_FOUND"
        )

        response = client.models.generate_content(
            model="gemini-flash-lite-latest",
            contents=[
                gtypes.Part.from_bytes(data=image_bytes, mime_type="image/png"),
                prompt,
            ],
        )

        text = (response.text or "").strip()
        if "NOT_FOUND" in text.upper():
            return None

        match = re.search(r"(\d+)\s*,\s*(\d+)", text)
        if match:
            return int(match.group(1)), int(match.group(2))

    except Exception as e:
        print(f"[ComputerControl] ⚠️ screen_find failed: {e}")

    return None

_FOCUS_GUARDED_ACTIONS = frozenset({
    "type", "smart_type", "click", "left_click", "double_click", "right_click",
    "hotkey", "press", "clear_field", "paste",
})


def _format_window_tag(info: dict | None) -> str:
    if not info:
        return "none"
    cls = info.get("class") or info.get("initialClass") or "?"
    title = info.get("title") or "?"
    ws = info.get("workspace")
    ws_part = f" ws={ws}" if ws is not None else ""
    return f"{cls} ('{title}'{ws_part})"


def _verify_os_note(expected_window: str = "") -> str:
    """Fast local OS check via Hyprland metadata to avoid redundant vision turns."""
    info = active_window_info()
    if info is None:
        return "[verify_os: unavailable]"
    tag = _format_window_tag(info)
    if expected_window and not window_matches(info, expected_window):
        return f"[verify_mismatch: expected='{expected_window}' active={tag}]"
    return f"[verify_os: active={tag}]"


def _window_state_summary() -> str:
    """Return active Hyprland window and open windows without capturing pixels."""
    info = active_window_info()
    active_line = f"Active: {_format_window_tag(info)}"
    clients = list_clients()
    if not clients:
        return active_line
    lines = [active_line, "Open windows:"]
    for c in clients[:25]:
        cls = c.get("class") or c.get("initialClass") or "?"
        title = c.get("title") or "?"
        ws = (c.get("workspace") or {}).get("id")
        lines.append(f"- {cls}: '{title}' (ws {ws})")
    return "\n".join(lines)


def _execute_single_action(action: str, params: dict) -> str:
    """Execute one primitive computer_control action."""
    if action == "type":
        return _type(params.get("text", ""))

    if action == "smart_type":
        return _smart_type(
            params.get("text", ""),
            clear_first=params.get("clear_first", True),
        )

    if action in ("click", "left_click"):
        return _click(params.get("x"), params.get("y"), "left", 1)

    if action == "double_click":
        return _click(params.get("x"), params.get("y"), "left", 2)

    if action == "right_click":
        return _click(params.get("x"), params.get("y"), "right", 1)

    if action == "move":
        return _move(int(params.get("x", 0)), int(params.get("y", 0)))

    if action == "drag":
        return _drag(
            int(params.get("x1", 0)), int(params.get("y1", 0)),
            int(params.get("x2", 0)), int(params.get("y2", 0)),
        )

    if action == "hotkey":
        raw = params.get("keys", "")
        keys = [k.strip() for k in raw.split("+")] if isinstance(raw, str) else raw
        return _hotkey(*keys)

    if action == "press":
        return _press(params.get("key", "enter"))

    if action == "scroll":
        return _scroll(
            direction=params.get("direction", "down"),
            amount=int(params.get("amount", 3)),
        )

    if action == "copy":
        return _clipboard_get()

    if action == "paste":
        return _clipboard_paste(params.get("text", ""))

    if action == "screenshot":
        return _screenshot(params.get("path"))

    if action == "screen_find":
        coords = _screen_find(params.get("description", ""))
        return f"{coords[0]},{coords[1]}" if coords else "NOT_FOUND"

    if action == "screen_click":
        desc = params.get("description", "")
        coords = _screen_find(desc)
        if coords:
            time.sleep(0.2)
            _click(x=coords[0], y=coords[1])
            return f"Clicked '{desc}' at {coords}"
        return f"Element not found on screen: '{desc}'"

    if action == "wait":
        secs = min(float(params.get("seconds", 1.0)), 30.0)
        time.sleep(secs)
        return f"Waited {secs}s"

    if action == "clear_field":
        return _clear_field()

    if action == "focus_window":
        return _focus_window(params.get("title", ""))

    if action == "window_state":
        return _window_state_summary()

    if action == "random_data":
        dt = params.get("type", "name")
        result = _random_data(dt)
        print(f"[ComputerControl] 🎲 random {dt} → {result}")
        return result

    if action == "user_data":
        field = str(params.get("field") or "name").strip()
        profile = _user_profile()
        value = profile.get(field.lower(), "")
        if not value:
            # Never invent personal data: a random email typed into a real form is worse than asking.
            print(f"[ComputerControl] ⚠️ No '{field}' in memory")
            return f"No {field} in memory."
        return value

    return f"Unknown action: '{action}'"


def _run_sequence(steps: list, expected_window: str = "", guard_focus: bool = True) -> str:
    """Run multiple GUI steps in one turn, aborting if window focus shifts unexpectedly."""
    if not isinstance(steps, list) or not steps:
        return "sequence requires a non-empty 'steps' list."

    results: list[str] = []
    pinned_address = ""
    if guard_focus and not expected_window:
        initial = active_window_info()
        if initial:
            pinned_address = initial.get("address", "")

    for idx, raw_step in enumerate(steps, start=1):
        if not isinstance(raw_step, dict):
            return f"Sequence aborted at step {idx}: step must be an object."
        step_action = str(raw_step.get("action", "")).lower().strip()
        if not step_action or step_action == "sequence":
            return f"Sequence aborted at step {idx}: invalid or nested action '{step_action}'."

        if guard_focus and step_action in _FOCUS_GUARDED_ACTIONS:
            current = active_window_info()
            if expected_window and current and not window_matches(current, expected_window):
                return (
                    f"Sequence aborted at step {idx} ({step_action}): focus changed; "
                    f"expected '{expected_window}', active={_format_window_tag(current)}. "
                    f"Completed={results}"
                )
            if not expected_window and pinned_address and current and current.get("address") != pinned_address:
                return (
                    f"Sequence aborted at step {idx} ({step_action}): active window shifted to "
                    f"{_format_window_tag(current)}. Completed={results}"
                )

        out = _execute_single_action(step_action, raw_step)
        results.append(f"{idx}:{step_action} -> {out}")

        if step_action == "focus_window":
            if "did not accept" in out or "Could not find" in out:
                return f"Sequence aborted at step {idx} (focus_window): {out}"
            refreshed = active_window_info()
            if refreshed and guard_focus and not expected_window:
                pinned_address = refreshed.get("address", "")

    return " | ".join(results) + f" {_verify_os_note(expected_window)}"


def computer_control(
    parameters: dict,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    """
    Dispatch table for all computer control actions.

    parameters keys (all optional unless noted):
      action          : (required) one of the actions listed below
      text            : text to type or paste
      x, y            : screen coordinates
      button          : 'left' | 'right' (default: left)
      keys            : hotkey string, e.g. 'ctrl+c'
      key             : single key name, e.g. 'enter'
      direction       : 'up' | 'down' | 'left' | 'right'
      amount          : scroll amount (default: 3)
      seconds         : wait duration
      title           : window title fragment for focus_window
      description     : natural-language element description for screen_find/click
      type            : data type for random_data
      field           : memory field name for user_data
      clear_first     : bool, clear field before typing (default: true)
      path            : save path for screenshot (must be inside home dir)
      steps           : list of action dicts for 'sequence'
      expected_window : expected window class/title for focus guard or verify_os
      guard_focus     : bool, abort sequence if active window shifts (default: true)
      verify_os       : bool, append local Hyprland state after action

    Actions:
      type          — type text at cursor
      smart_type    — clear field + type (clipboard-backed)
      click         — left click
      double_click  — double left click
      right_click   — right click
      move          — move mouse
      drag          — click-drag between two points
      hotkey        — key combination
      press         — single key
      scroll        — scroll the wheel
      copy          — read clipboard
      paste         — write + paste clipboard
      screenshot    — capture screen (safe path only)
      wait          — sleep N seconds
      clear_field   — select-all + delete
      focus_window  — bring window to foreground
      window_state  — read active window + open windows locally (no vision call)
      sequence      — run guarded multi-step actions in one turn
      screen_find   — AI element finder (returns x,y)
      screen_click  — AI element finder + click
      random_data   — generate fake form data
      user_data     — pull real data from memory
    """
    params = parameters or {}
    action = params.get("action", "").lower().strip()

    if not action:
        return "No action specified for computer_control."

    if player:
        player.write_log(f"[Computer] {action}")

    print(f"[ComputerControl] ▶ {action}  {params}")

    try:
        if action == "sequence":
            return _run_sequence(
                params.get("steps") or [],
                expected_window=str(params.get("expected_window") or ""),
                guard_focus=bool(params.get("guard_focus", True)),
            )

        out = _execute_single_action(action, params)
        expected = str(params.get("expected_window") or "")
        if params.get("verify_os") or expected:
            out = f"{out} {_verify_os_note(expected)}"
        return out

    except Exception as e:
        print(f"[ComputerControl] ❌ {action}: {e}")
        return f"computer_control '{action}' failed: {e}"


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "computer_control",
    "description": "Direct computer control: type, click, hotkeys, scroll, move mouse, screenshots, window_state, guarded multi-step sequence, and screen element finding.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "type | smart_type | click | double_click | right_click | hotkey | press | scroll | move | copy | paste | screenshot | wait | clear_field | focus_window | window_state | sequence | screen_find | screen_click | random_data | user_data"
            },
            "text": {
                "type": "STRING",
                "description": "Text to type or paste"
            },
            "x": {
                "type": "INTEGER",
                "description": "X coordinate"
            },
            "y": {
                "type": "INTEGER",
                "description": "Y coordinate"
            },
            "keys": {
                "type": "STRING",
                "description": "Key combination e.g. 'ctrl+c'"
            },
            "key": {
                "type": "STRING",
                "description": "Single key e.g. 'enter'"
            },
            "direction": {
                "type": "STRING",
                "description": "up | down | left | right"
            },
            "amount": {
                "type": "INTEGER",
                "description": "Scroll amount (default: 3)"
            },
            "seconds": {
                "type": "NUMBER",
                "description": "Seconds to wait"
            },
            "title": {
                "type": "STRING",
                "description": "Window title for focus_window"
            },
            "description": {
                "type": "STRING",
                "description": "Element description for screen_find/screen_click"
            },
            "type": {
                "type": "STRING",
                "description": "Data type for random_data"
            },
            "field": {
                "type": "STRING",
                "description": "Field for user_data: name|email|city"
            },
            "clear_first": {
                "type": "BOOLEAN",
                "description": "Clear field before typing (default: true)"
            },
            "path": {
                "type": "STRING",
                "description": "Save path for screenshot"
            },
            "steps": {
                "type": "ARRAY",
                "description": "Ordered list of action objects for 'sequence' (runs in one turn with focus guard)"
            },
            "expected_window": {
                "type": "STRING",
                "description": "Expected window class/title for focus guard or verify_os"
            },
            "guard_focus": {
                "type": "BOOLEAN",
                "description": "Abort sequence if active window shifts unexpectedly (default: true)"
            },
            "verify_os": {
                "type": "BOOLEAN",
                "description": "Append local Hyprland window verification after the action"
            }
        },
        "required": [
            "action"
        ]
    },
    "handler": computer_control,
}
