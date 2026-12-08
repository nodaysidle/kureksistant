#!/usr/bin/env bash
# scripts/verify.sh [SHA | --worktree] — owner-agent self-check for kureksistant.
# Runs a commit headlessly in an ISOLATED temp copy and prints PASS/FAIL.
#
# Safety (never touches a live install):
#   * code comes from `git archive <SHA>` into a temp dir (repo-relative
#     memory/kurek_memory.db of the live checkout is never opened)
#   * --worktree verifies uncommitted work (tracked + new, non-ignored files) via a throwaway index
#   * HOME, XDG_RUNTIME_DIR, XDG_CONFIG_HOME, XDG_DATA_HOME, XDG_STATE_HOME
#     point into the temp dir (no ~/.env keys, no live kurek.sock or DB)
#   * daemon binds 127.0.0.1 only on a throwaway port (default 18791,
#     refuses 8790); KUREK_REMOTE_BIND/KUREK_BIND are unset
#   * tests/test_daemon_smoke.py is deselected because it hardcodes :8790;
#     step 2 replaces it on the throwaway port
#   * test_find_grok_desktop_file is deselected: it needs grok-bot.desktop
#     installed in the real ~/.local/share/applications (host-dependent)
# GUI/voice (mic, TTS, pyautogui, Hyprland) are NOT driven: not reliable
# headless. Step 2 boots the real daemon engine instead.
#
# Runs under `env -i` with an allowlist (PATH, HOME, LANG, TERM, DISPLAY, ...).
# Env: PYTHON (default: .venv/bin/python if present, else python3)
#      VERIFY_PORT (default 18791)  VERIFY_KEEP=1 keeps the temp dir
# Exit 0 = PASS. Writes verify-result.txt (SHA + PASS/FAIL) into $VERIFY_OUT if set.
set -uo pipefail
# Re-exec under an allowlisted environment so the commit under test cannot read
# ambient secrets (cloud/GitHub tokens, API keys, ...).
if [ -z "${VERIFY_SANITIZED:-}" ]; then
  keep=(VERIFY_SANITIZED=1 "PATH=$PATH" "HOME=$HOME" "LANG=${LANG:-C.UTF-8}" "TERM=${TERM:-dumb}")
  for v in PYTHON VERIFY_PORT VERIFY_OUT VERIFY_KEEP DISPLAY WAYLAND_DISPLAY XAUTHORITY; do
    [ -n "${!v:-}" ] && keep+=("$v=${!v}")
  done
  # resolve the real env(1): ~/.local/bin/env can be a non-executable shim (uv)
  exec "$(PATH=/usr/bin:/bin command -v env)" -i "${keep[@]}" bash "$0" "$@"
fi
REPO_ROOT=$(git rev-parse --show-toplevel) || { echo "FAIL: not a git repo"; exit 2; }
WORKTREE=0
if [ "${1:-}" = "--worktree" ]; then WORKTREE=1; shift; fi
BASE_SHA=$(git -C "$REPO_ROOT" rev-parse "${1:-HEAD}^{commit}") || { echo "FAIL: bad rev"; exit 2; }
SHA=$BASE_SHA
DIRTY=$(git -C "$REPO_ROOT" status --porcelain --untracked-files=normal | wc -l)
if [ "$WORKTREE" = 1 ]; then
  [ -z "${1:-}" ] || { echo "FAIL: --worktree takes no revision"; exit 2; }
  # Snapshot tracked + new non-ignored files through a throwaway index: the real
  # index, working tree, refs and stash are untouched (a stash snapshot would miss new files).
  IDX=$(mktemp -t kurek-verify-index-XXXXXX)
  if ! { GIT_INDEX_FILE=$IDX git -C "$REPO_ROOT" read-tree HEAD &&
         GIT_INDEX_FILE=$IDX git -C "$REPO_ROOT" add -A &&
         TREE=$(GIT_INDEX_FILE=$IDX git -C "$REPO_ROOT" write-tree) &&
         SHA=$(git -C "$REPO_ROOT" -c user.name=verify -c user.email=verify@localhost \
           commit-tree "$TREE" -p HEAD -m "verify worktree"); }; then
    rm -f "$IDX"; echo "FAIL: cannot snapshot the working tree"; exit 2
  fi
  rm -f "$IDX"
elif [ -z "${1:-}" ] && [ "$DIRTY" -gt 0 ]; then
  printf '\033[1mverifying %s; the working tree has %s uncommitted change(s) NOT included (use --worktree)\033[0m\n' \
    "$(git -C "$REPO_ROOT" rev-parse --short "$SHA")" "$DIRTY"
fi
PORT=${VERIFY_PORT:-18791}
if ! [[ "$PORT" =~ ^[1-9][0-9]{0,4}$ ]] || [ "$PORT" -gt 65535 ]; then
    echo "FAIL: bad VERIFY_PORT"
    exit 2
fi
[ "$PORT" -eq 8790 ] && { echo "FAIL: refusing live port 8790"; exit 2; }
if [ -z "${PYTHON:-}" ]; then
  if [ -x "$REPO_ROOT/.venv/bin/python" ]; then PYTHON="$REPO_ROOT/.venv/bin/python"; else PYTHON=python3; fi
fi
TMP=$(mktemp -d -t kurek-verify-XXXXXX)
DPID=""
cleanup(){
  [ -n "$DPID" ] && kill -TERM -- "-$DPID" 2>/dev/null
  sleep 0.5
  [ -n "$DPID" ] && kill -KILL -- "-$DPID" 2>/dev/null
  # Belt and braces: mpv is spawned by the daemon under test. If the daemon is
  # SIGKILLed it cannot run any shutdown hook, so reap anything still bound to
  # this run's temp runtime dir. Without this, each run orphaned one idle mpv
  # forever (observed: 20 leaked processes, ~250 MB, over 21 h).
  pkill -f -- "input-ipc-server=$TMP/run/kurek_mpv.sock" 2>/dev/null
  [ "${VERIFY_KEEP:-0}" = 1 ] || rm -rf "$TMP"
}
trap cleanup EXIT
ORIG_HOME=$HOME
mkdir -p "$TMP/src" "$TMP/home" "$TMP/run" "$TMP/cfg" "$TMP/data" "$TMP/state"; chmod 700 "$TMP/run"
git -C "$REPO_ROOT" archive "$SHA" | tar -x -C "$TMP/src"
cd "$TMP/src" || { echo "FAIL: cannot cd to $TMP/src"; exit 2; }
# some tests call `git ls-files`: give the copy its own throwaway git index
git init -q . && git add -A && git -c user.name=verify -c user.email=verify@localhost commit -qm "verify $SHA" >/dev/null
export HOME="$TMP/home" XDG_RUNTIME_DIR="$TMP/run" XDG_CONFIG_HOME="$TMP/cfg" XDG_DATA_HOME="$TMP/data" XDG_STATE_HOME="$TMP/state" PYTHONDONTWRITEBYTECODE=1
unset KUREK_REMOTE_BIND KUREK_BIND KUREK_REMOTE_ALLOW_EXEC KUREK_REMOTE_TOKEN \
  DEEPSEEK_API_KEY XAI_API_KEY GEMINI_API_KEY DEEPGRAM_API_KEY TYPESAFE_API_KEY OPENROUTER_API_KEY
# Deterministic gate: kurek_daemon.py does `import numpy` (which starts one
# OpenBLAS thread per core) before `import sounddevice`, which dlopen()s
# PortAudio. The glibc loader lock then races those fresh threads and the
# daemon deadlocks at import -- measured 7/30 starts hung (23%), each one
# surfacing here as a bogus `daemon not up` / `FAIL bind`. One BLAS thread
# removes the race without changing what the daemon does.
export OPENBLAS_NUM_THREADS=1
RES=(); ok=1
step(){ local name=$1; shift; if "$@" >"$TMP/$name.log" 2>&1; then RES+=("PASS $name"); else RES+=("FAIL $name (log: $TMP/$name.log)"); ok=0; VERIFY_KEEP=1; fi; }

# pyautogui/mouseinfo open $DISPLAY at import, and the temp HOME has no
# Xauthority. Prefer a private Xvfb; else reuse the session's Xauthority; else
# give Xlib an (empty) file so the import succeeds. Sets DISPLAY_PRE.
# Needed by BOTH the pytest step AND the daemon boot step: the daemon imports
# actions/computer_control.py -> pyautogui too, so without this it dies before
# it can bind and daemon_auth/bind fail.
DISPLAY_PRE=()
prepare_display(){
  DISPLAY_PRE=()
  if command -v xvfb-run >/dev/null; then
    DISPLAY_PRE=(/usr/bin/env -u DISPLAY -u WAYLAND_DISPLAY xvfb-run -a)
  elif [ -n "${DISPLAY:-}" ]; then
    local xa=${XAUTHORITY:-$ORIG_HOME/.Xauthority}
    if [ -f "$xa" ]; then export XAUTHORITY="$xa"; else : >"$HOME/.Xauthority"; fi
  fi
}

# 1. test suite (minus the :8790 smoke test)
run_tests(){
  prepare_display
  "${DISPLAY_PRE[@]}" "$PYTHON" -m pytest -q -p no:cacheprovider \
    --deselect tests/test_daemon_smoke.py \
    --deselect tests/test_open_app_grokbot.py::test_find_grok_desktop_file \
    tests
}
step tests run_tests

# 2+3. daemon boot on throwaway port + token auth (loopback only)
TOKEN=$("$PYTHON" -c 'import secrets;print(secrets.token_hex(32))')
cat > "$TMP/boot.py" <<PY
import runpy, sys
mod = runpy.run_path("kurek_daemon.py", run_name="kurek_verify")
mod["run_server"](mod["KurekEngine"](), port=int(sys.argv[1]))
PY
daemon_and_auth(){
  prepare_display
  KUREK_REMOTE_TOKEN="$TOKEN" setsid "${DISPLAY_PRE[@]}" "$PYTHON" -u "$TMP/boot.py" "$PORT" >"$TMP/daemon.out" 2>&1 &
  DPID=$!
  PORT="$PORT" TOKEN="$TOKEN" "$PYTHON" - <<'PY'
import json, os, time, urllib.request, urllib.error
base = f"http://127.0.0.1:{os.environ['PORT']}"
tok = os.environ["TOKEN"]
def req(path, method="GET", hdr=None, body=None):
    r = urllib.request.Request(base + path, method=method, data=body, headers=hdr or {})
    try:
        with urllib.request.urlopen(r, timeout=3) as f: return f.status, f.read()
    except urllib.error.HTTPError as e: return e.code, e.read()
deadline = time.time() + 90
while True:
    try:
        s, b = req("/status"); break
    except Exception as e:
        if time.time() > deadline: raise SystemExit(f"daemon not up: {e}")
        time.sleep(0.5)
st = json.loads(b); print("status", s, st)
assert s == 200 and st.get("state") == "idle", st
j = {"Content-Type": "application/json"}
s, _ = req("/remote/prompt", "POST", j, b"{}"); print("no token ->", s); assert s == 401
s, _ = req("/remote/prompt", "POST", {**j, "Authorization": "Bearer " + "x"*64}, b"{}"); print("bad token ->", s); assert s == 401
# valid token + empty prompt: auth passes, handler returns 400 before running anything
s, _ = req("/remote/prompt", "POST", {**j, "Authorization": "Bearer " + tok}, b"{}"); print("good token ->", s); assert s == 400
print("auth OK (200 status / 401 missing+bad / authorized 400 no-op)")
PY
}
step daemon_auth daemon_and_auth
grep -q "Listening at http://127.0.0.1:$PORT" "$TMP/daemon.out" || { RES+=("FAIL bind (no loopback bind on $PORT; daemon died or hung at startup -- see $TMP/daemon.out)"); ok=0; }
grep -Eq "Listening at http://([0-9.]+):" "$TMP/daemon.out" && grep -Eo "Listening at http://[0-9.]+" "$TMP/daemon.out" | grep -qv 127.0.0.1 && { RES+=("FAIL bind (non-loopback host)"); ok=0; }

# 4. learned memory stays append-only on a temp DB
ledger_check(){ "$PYTHON" - <<'PY'
import sqlite3, tempfile, pathlib
from memory import ledger
db = pathlib.Path(tempfile.mkdtemp()) / "m.db"
old = ledger.append("fact", "city: Oslo", "verify", key="city", db_path=db)
new = ledger.append("fact", "city: Bergen", "verify", key="city", db_path=db)
assert [r["id"] for r in ledger.active(db)] == [new], "a same-key row must supersede the old one"
c = sqlite3.connect(db)
for sql in ("update ledger set text='x'", "delete from ledger"):
    try:
        c.execute(sql)
        raise SystemExit(f"ledger accepted: {sql}")
    except sqlite3.DatabaseError as e:
        assert "append-only" in str(e), e
print("ledger OK")
PY
}
step ledger ledger_check

# 5. the repo's prose rules (scripts/lint_rules.py): nothing new beyond the committed baseline
step lint_rules "$PYTHON" scripts/lint_rules.py --strict
step ruff_ratchet "$PYTHON" scripts/ruff_ratchet.py --strict

# 6. the mypy ratchet. CI is the gate; here it runs only where mypy is already installed
# (verify.sh runs under a temporary HOME and must not download anything or touch the venv).
if "$PYTHON" -c 'import mypy' 2>/dev/null; then
  step mypy_ratchet "$PYTHON" scripts/mypy_ratchet.py --strict
else
  RES+=("SKIP mypy_ratchet (mypy not installed; CI runs it)")
fi

RESULT=$([ $ok = 1 ] && echo PASS || echo FAIL)
LABEL="sha=$SHA"
[ "$WORKTREE" = 1 ] && LABEL="sha=$SHA (working tree on $(git -C "$REPO_ROOT" rev-parse --short "$BASE_SHA"))"
{ echo "VERIFY $RESULT $LABEL"; printf '  %s\n' "${RES[@]}"; } | tee "${VERIFY_OUT:-/dev/null}"
[ $ok = 1 ]
