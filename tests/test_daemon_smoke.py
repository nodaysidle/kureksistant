"""Smoke test: daemon boots and GET /status returns idle without API keys.

Runs on a free throwaway port (never the live daemon port), from a copy of the tracked files
(so the repo's gitignored .env and config/api_keys.json are absent), with the temp HOME
and XDG dirs conftest sets up.
"""
from __future__ import annotations

import json
import os
import pwd
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
DAEMON = ROOT / "kurek_daemon.py"


def _wait_status(url: str, timeout: float = 90.0) -> dict:
    deadline = time.time() + timeout
    last_err: Exception | None = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_err = exc
            time.sleep(0.25)
    raise AssertionError(f"Daemon /status not ready within {timeout}s: {last_err}")


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_daemon_status_idle_without_api_keys(tmp_path: Path) -> None:
    assert DAEMON.is_file(), f"missing daemon entrypoint: {DAEMON}"

    deleted = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--deleted"],
        capture_output=True, text=True, timeout=30, check=True,
    ).stdout.strip()
    if deleted:
        pytest.skip("tracked file deleted in working tree")

    port = _free_port()
    assert port != 8790
    status_url = f"http://127.0.0.1:{port}/status"

    # The daemon is a subprocess, so conftest's monkeypatches do not reach it and it would read
    # <repo>/.env and <repo>/config/api_keys.json. Run it from a copy of the tracked files instead.
    src = tmp_path / "src"
    src.mkdir()
    subprocess.run(
        ["bash", "-c", 'git -C "$1" ls-files -z | tar -C "$1" --null -T - -cf - | tar -C "$2" -xf -',
         "_", str(ROOT), str(src)],
        check=True, timeout=60,
    )
    assert not (src / ".env").exists() and not (src / "config" / "api_keys.json").exists()

    (tmp_path / "boot.py").write_text(
        "import runpy, sys\n"
        f"mod = runpy.run_path({str(src / 'kurek_daemon.py')!r}, run_name='kurek_smoke')\n"
        "mod['run_server'](mod['KurekEngine'](), port=int(sys.argv[1]))\n"
    )

    env = os.environ.copy()
    # Ensure the smoke test does not pick up developer secrets if present.
    for key in (
        "DEEPSEEK_API_KEY",
        "XAI_API_KEY",
        "GEMINI_API_KEY",
        "DEEPGRAM_API_KEY",
        "TYPESAFE_API_KEY",
        "OPENROUTER_API_KEY",
        "LIQUID_API_KEY",
        "KUREK_REMOTE_TOKEN",
        "KUREK_REMOTE_BIND",
        "KUREK_BIND",
        "KUREK_REMOTE_ALLOW_EXEC",
    ):
        env.pop(key, None)
    env["OPENBLAS_NUM_THREADS"] = "1"

    # pyautogui opens $DISPLAY at import and the temp HOME has no .Xauthority (same as scripts/verify.sh).
    cmd = [sys.executable, "-u", str(tmp_path / "boot.py"), str(port)]
    if shutil.which("xvfb-run"):
        cmd = ["xvfb-run", "-a"] + cmd
        env.pop("DISPLAY", None)
        env.pop("WAYLAND_DISPLAY", None)
    elif env.get("DISPLAY"):
        real_xa = os.environ.get("XAUTHORITY")
        if not real_xa:
            candidate = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".Xauthority"
            real_xa = str(candidate) if candidate.is_file() else ""
        if not real_xa:
            fallback = Path(env["HOME"]) / ".Xauthority"
            fallback.touch()
            real_xa = str(fallback)
        env["XAUTHORITY"] = real_xa

    runtime_dir = os.environ["XDG_RUNTIME_DIR"]
    log_path = tmp_path / "daemon.log"
    with log_path.open("wb") as log_fh:
        proc = subprocess.Popen(
            cmd,
            cwd=str(src),
            env=env,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            payload = _wait_status(status_url, timeout=90.0)
            assert payload.get("state") == "idle", payload
        finally:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)
            subprocess.run(["pkill", "-f", f"input-ipc-server={runtime_dir}/kurek_mpv.sock"], timeout=5)
