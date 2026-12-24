"""Every bundled action loads. A broken import must fail here, not make a tool vanish."""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

import pytest  # noqa: E402

from core.action_loader import discover_actions  # noqa: E402

ACTIONS = Path(__file__).resolve().parents[1] / "actions"

# action file -> the tool name it registers. Adding, renaming or removing an action file is a
# deliberate edit to this table.
EXPECTED_TOOLS = {
    "browser_control.py": "browser_control",
    "camera_watch.py": "camera_watch",
    "clipboard_tool.py": "manage_clipboard",
    "code_helper.py": "code_helper",
    "codebase.py": "codebase",
    "commitments.py": "commitments",
    "computer_control.py": "computer_control",
    "computer_settings.py": "computer_settings",
    "desktop.py": "desktop_control",
    "dev_agent.py": "dev_agent",
    "draft_tool.py": "draft_to_clipboard",
    "dream_tool.py": "dream_tool",
    "file_controller.py": "file_controller",
    "file_processor.py": "file_processor",
    "flight_finder.py": "flight_finder",
    "game_updater.py": "game_updater",
    "memory_tool.py": "manage_memory",
    "open_app.py": "open_app",
    "process_sentinel.py": "process_sentinel",
    "reminder.py": "reminder",
    "run.py": "run",
    "screen_vision.py": "screen_vision",
    "send_message.py": "send_message",
    "system_monitor.py": "system_monitor",
    "vault_knowledge.py": "vault_knowledge",
    "weather_report.py": "weather_report",
    "web_search.py": "web_search",
    "workstation_radar.py": "workstation_radar",
    "youtube_video.py": "youtube_video",
}

# action file -> why it may legitimately fail to load on this platform. Empty on Linux: every
# bundled action loads (game_updater included). Each entry is a decision, with its reason, and
# test_expected_unloaded_entries_are_still_real fails once the entry goes stale.
EXPECTED_UNLOADED: dict[str, str] = {}

DISPLAY_HINT = ("A rejection that mentions 'DISPLAY' or '.Xauthority' means pyautogui found no X "
                "display: run the suite under `xvfb-run -a` (CI does).")


@pytest.fixture
def registry(monkeypatch, tmp_path):
    # pyautogui opens $DISPLAY at import; a temp HOME has no ~/.Xauthority and Xlib raises without one.
    if not os.environ.get("XAUTHORITY"):
        xauth = tmp_path / ".Xauthority"
        xauth.touch()
        monkeypatch.setenv("XAUTHORITY", str(xauth))
    return discover_actions(ACTIONS, logger=lambda _msg: None)


def test_no_bundled_action_is_rejected(registry):
    unexpected = [(f, e) for f, e in registry.rejected() if f not in EXPECTED_UNLOADED]
    assert not unexpected, f"actions failed to load: {unexpected}. {DISPLAY_HINT}"


def test_loaded_tools_are_exactly_the_expected_set(registry):
    want = {f: n for f, n in EXPECTED_TOOLS.items() if f not in EXPECTED_UNLOADED}
    assert registry.loaded() == want, DISPLAY_HINT


def test_expected_list_covers_every_action_file():
    on_disk = {p.name for p in ACTIONS.glob("*.py") if not p.name.startswith("_")}
    assert on_disk == set(EXPECTED_TOOLS), (
        "actions/*.py changed: update EXPECTED_TOOLS in tests/test_actions_all_load.py "
        "(helpers that are not tools must start with an underscore)")


def test_expected_unloaded_entries_are_still_real(registry):
    rejected = {f for f, _ in registry.rejected()}
    for name, reason in EXPECTED_UNLOADED.items():
        assert reason.strip(), f"{name}: an expected skip needs a reason"
        assert name in EXPECTED_TOOLS, f"{name}: not in EXPECTED_TOOLS"
        assert name in rejected, f"{name} now loads: delete it from EXPECTED_UNLOADED"


@pytest.fixture
def scratch_actions(tmp_path):
    actions_dir = tmp_path / "actions"
    actions_dir.mkdir()
    yield actions_dir
    for mod in [m for m in sys.modules if m.startswith("actions.zz_")]:
        del sys.modules[mod]


def _discover(actions_dir):
    return discover_actions(actions_dir, logger=lambda _msg: None)


def test_a_failed_import_is_recorded_as_rejected(scratch_actions):
    (scratch_actions / "zz_broken.py").write_text("import zz_no_such_module\nTOOL = {}\n")
    reg = _discover(scratch_actions)
    assert reg.names() == set()
    [(file, reason)] = reg.rejected()
    assert file == "zz_broken.py"
    assert "zz_no_such_module" in reason


def test_an_invalid_tool_dict_is_recorded_as_rejected(scratch_actions):
    (scratch_actions / "zz_bad.py").write_text(
        "TOOL = {'name': 'zz_bad', 'description': '', 'handler': print}\n")
    reg = _discover(scratch_actions)
    assert reg.names() == set()
    assert [f for f, _ in reg.rejected()] == ["zz_bad.py"]


def test_a_good_action_loads_and_a_helper_is_not_an_action(scratch_actions):
    (scratch_actions / "zz_good.py").write_text(
        "TOOL = {'name': 'zz_good', 'description': 'Does a thing.', 'handler': print}\n")
    (scratch_actions / "zz_helper.py").write_text("VALUE = 1\n")
    reg = _discover(scratch_actions)
    assert reg.loaded() == {"zz_good.py": "zz_good"}
    assert reg.rejected() == []
