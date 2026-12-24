"""Defer opening a display until an action actually needs desktop input."""
from functools import lru_cache


@lru_cache(maxsize=1)
def _load():
    try:
        import pyautogui
    except Exception as exc:
        raise RuntimeError("Desktop input is unavailable in this session.") from exc
    pyautogui.FAILSAFE = True
    pyautogui.PAUSE = 0.05
    return pyautogui


class _Desktop:
    def __getattr__(self, attr):
        return getattr(_load(), attr)


pyautogui = _Desktop()
