"""Ensure the repo root is importable for offline unit tests."""
from __future__ import annotations

import os

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")  # numpy+PortAudio import deadlock; see scripts/verify.sh

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest


_LIVE_ENV = (
    "DEEPSEEK_API_KEY", "XAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY",
    "DEEPGRAM_API_KEY", "TYPESAFE_API_KEY",
    "LIQUID_API_KEY", "TYPESAFE_BASE_URL", "TYPESAFE_MODEL", "TYPESAFE_DEFAULT_MODEL",
)

# Import-time constants (e.g. MAX_RECORD_SECONDS) are read before fixtures run, so scrub at import too.
for _name in list(os.environ):
    if _name.startswith("KUREK_") or _name in _LIVE_ENV:
        del os.environ[_name]


@pytest.fixture(autouse=True)
def _clean_kurek_env(monkeypatch):
    """A shell that exports the live .env (KUREK_REMOTE_ALLOW_EXEC, keys)
    must not change test outcomes; tests opt in with monkeypatch.setenv."""
    for name in list(os.environ):
        if name.startswith("KUREK_") or name in _LIVE_ENV:
            monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _no_desktop_toasts(tmp_path_factory, monkeypatch):
    """Failure-path and camera tests call desktop/audio CLIs; shadow them so tests stay silent."""
    stub_dir = tmp_path_factory.getbasetemp() / "bin"
    stub_dir.mkdir(exist_ok=True)
    for tool_name in ("notify-send", "mpv", "paplay", "pw-play", "aplay", "pactl"):
        stub = stub_dir / tool_name
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("KUREK_DISABLE_ALERT_SOUND", "1")


@pytest.fixture(autouse=True)
def _isolated_xdg_dirs(tmp_path_factory, monkeypatch):
    """Redirect XDG data/state dirs so tests never touch ~/.local/share or ~/.local/state."""
    xdg_root = tmp_path_factory.mktemp("xdg")
    data_home = xdg_root / "data"
    state_home = xdg_root / "state"
    data_home.mkdir()
    state_home.mkdir()
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))


@pytest.fixture(autouse=True)
def _isolated_home_and_keys(tmp_path_factory, monkeypatch):
    """No test reads the owner's HOME, ~/.config/kurek/rules.toml, repo .env or config/api_keys.json."""
    root = tmp_path_factory.mktemp("home")
    home, cfg = root / "home", root / "config"
    home.mkdir()
    cfg.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg))
    from core import rules
    monkeypatch.setattr(rules, "RULES_PATH", cfg / "kurek" / "rules.toml")
    from memory import config_manager
    monkeypatch.setattr(config_manager, "_load_env_file", lambda: {})
    monkeypatch.setattr(config_manager, "CONFIG_DIR", root / "repo-config")
    monkeypatch.setattr(config_manager, "CONFIG_FILE", root / "repo-config" / "api_keys.json")
    from actions import screen_vision
    monkeypatch.setattr(screen_vision, "BASE_DIR", root / "repo")


@pytest.fixture(autouse=True)
def _isolated_memory_db(tmp_path, monkeypatch):
    """No test may open the live ~/.local/share/kurek or repo memory/kurek_memory.db."""
    from memory import ledger

    monkeypatch.setattr(ledger, "DB_PATH", tmp_path / "kurek_memory.db")


@pytest.fixture(autouse=True)
def _isolated_claim_log(tmp_path, monkeypatch):
    """Spoken-claim violations go to a temp file, never ~/.local/share/kurek."""
    monkeypatch.setenv("KUREK_CLAIM_LOG", str(tmp_path / "claim-violations.jsonl"))


@pytest.fixture(autouse=True)
def _no_user_vocabulary(tmp_path, monkeypatch):
    """Transcript corrections must not depend on the owner's real reverseduo dictionary."""
    monkeypatch.setenv("KUREK_VOCAB_FILE", str(tmp_path / "no-dictionary.json"))


@pytest.fixture(autouse=True)
def _pooled_sessions_follow_requests_post(monkeypatch):
    """STT, web_search and the DeepSeek client post on module-level sessions; older tests fake
    the network by replacing requests.post, so route those sessions through it (looked up at call time)."""
    import requests
    from actions import web_search
    from core import llm_client, stt
    for mod in (stt, web_search, llm_client):
        # setitem on the instance dict: the undo deletes the key instead of leaving a bound method behind.
        monkeypatch.setitem(vars(mod._HTTP), "post", lambda *a, **k: requests.post(*a, **k))


@pytest.fixture(autouse=True)
def _isolated_runtime_dir(tmp_path_factory, monkeypatch):
    """XDG_RUNTIME_DIR is a private per-test temp dir, so no test can reach the live daemon's kurek.sock
    or its mpv (kurek_mpv.sock, e.g. through the real TTSPlayer.stop()), whatever env pytest starts from."""
    from core import mpv_sink

    run_dir = tmp_path_factory.mktemp("run")  # short path: AF_UNIX socket paths are limited to 108 bytes
    run_dir.chmod(0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(run_dir))
    monkeypatch.setattr(mpv_sink, "_GLOBAL_SINK", None)  # the shared sink resolves its socket in this dir
    yield
    sink = mpv_sink._GLOBAL_SINK
    if isinstance(sink, mpv_sink.MpvPipeWireSink):
        sink.shutdown()  # an mpv this test started ends with it instead of piling up until exit
