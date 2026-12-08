#!/usr/bin/env python3
"""Claude Code PreToolUse hook: the owner's standing rules for coding agents on this repo.

It limits coding agents only. Kurek's own runtime tools are guarded elsewhere and are not touched here.

  deny (exit 2, reason on stderr)
    1. the kurek CLIs (bare `bin/kurek` toggles the live microphone)
    2. adb, unless `-s <serial>` names a device listed in ~/.config/kurek/agent-adb-allow
    4. printing secret files (.env*, api_keys.json) from Bash, Read or Grep
  ask the owner (JSON on stdout, exit 0)
    3. commands that touch the live daemon (systemctl --user ... kurek, :8790, :8791, kurek.sock)
    5. writing rules.toml or a secret file (a timestamped backup is saved first)
  everything else: exit 0 with no output. A bug in this file must never block the owner's work.

Standard library only. Shell parsing is best effort: it catches honest mistakes, not an adversary.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import sys
from dataclasses import dataclass, field

ALLOW, ASK, DENY = 0, 1, 2

KUREK_CLIS = frozenset({"kurek", "kurek-trigger", "kurek-ask"})
INTERPRETERS = frozenset({"bash", "sh", "python", "python3", "fish", "zsh"})
SHELLS = frozenset({"bash", "sh", "zsh", "fish", "dash"})
LIVE_NET_TOOLS = frozenset({"curl", "wget", "nc", "ncat", "socat", "http", "xh"})
LIVE_ENDPOINT_RE = re.compile(r":(?:8790|8791)(?!\d)|kurek\.sock")
READERS = frozenset(
    "cat bat less more head tail sed awk gawk grep rg ugrep strings xxd od hexdump base64 nl tac cut sort uniq "
    "diff cmp jq python python3 cp scp rsync".split()
)
ENV_TEMPLATES = frozenset({".env.example", ".env.sample", ".env.template"})
WRITERS_ANY = frozenset({"tee", "mv", "truncate", "install"})

# Programs whose first positional argument is a pattern or script, not a file.
PATTERN_FIRST = frozenset({"grep", "egrep", "fgrep", "rg", "ugrep", "sed", "awk", "gawk", "jq"})
# Short options that take the next token as a value (only matters for PATTERN_FIRST programs).
ARG_SHORT_OPTS = {
    "grep": set("mABCDd"), "egrep": set("mABCDd"), "fgrep": set("mABCDd"), "ugrep": set("mABCDd"),
    "rg": set("gtTmABCjMEr"), "sed": set("l"), "awk": set("Fv"), "gawk": set("Fv"),
}
PATTERN_LONG_OPTS = frozenset({"--regexp", "--expression"})
FILE_LONG_OPTS = frozenset({"--file"})
# Long options whose value may be the next token (`grep --exclude .env foo` names a glob, it does not read it).
VALUE_LONG_OPTS = frozenset({"--exclude", "--include", "--exclude-dir", "--include-dir", "--glob", "--iglob",
                             "--type", "--type-not", "--max-count", "--after-context", "--before-context",
                             "--context", "--max-depth", "--threads"})

MSG_KUREK = ("Blocked: the kurek CLIs control the owner's live daemon (bare bin/kurek toggles the microphone). "
             "Use tests or scripts/verify.sh instead.")
MSG_ADB = "Blocked: adb needs -s <serial> naming a device in ~/.config/kurek/agent-adb-allow (the tablet is never allowed)."
MSG_LIVE = "This touches the owner's live Kurek daemon. Approve only if the owner asked for it."
MSG_SECRET = "Blocked: never print secret files (.env*, api_keys.json). Refer to them by file:line and credential type only."

_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
_BACKUP_SUFFIX_RE = re.compile(r"\.bak-[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{6}(?:-[0-9]+)?-agent$")


# ───────────────────────────── shell parsing ─────────────────────────────

@dataclass
class Segment:
    words: list[str] = field(default_factory=list)   # command words, redirections removed
    writes: list[str] = field(default_factory=list)  # targets of > >> >| &> redirections
    raw: str = ""                                    # the segment's original text


def split_command(cmd: str) -> list[Segment]:
    """Split a shell command line into simple commands, honouring quotes, redirections and heredocs.

    Boundaries: ; & && | || newline and ( ). The body of `$(...)` and of backticks, quoted or not, is scanned
    as its own commands, while the outer word carries on (so `$(pwd)/.env` is still the word `$/.env`).
    Heredoc bodies are skipped, so prose in a commit message is never read as a command.
    """
    return _scan(cmd, 0, "")[0]


def _scan(cmd: str, start: int, term: str) -> tuple[list[Segment], int]:
    """Scan from `start` until the end, or until the unquoted `term` (")" or a backtick) closes a substitution."""
    segs: list[Segment] = []
    cur = Segment()
    buf: list[str] = []
    in_word = False
    quote = ""
    pending = ""              # redirection operator waiting for its target word
    heredocs: list[tuple[str, bool]] = []
    seg_start = start
    i, n = start, len(cmd)

    def flush_word() -> None:
        nonlocal buf, in_word, pending
        if not in_word:
            return
        word = "".join(buf)
        buf, in_word = [], False
        if not pending:
            cur.words.append(word)
            return
        op, pending = pending, ""
        if op in ("<<", "<<-"):
            heredocs.append((word, op == "<<-"))
        elif op == "<<<":
            pass
        elif op.startswith(("<",)):
            cur.words.append(word)                      # input redirection: the file is read
        elif not (word.isdigit() or word == "-"):       # `>&2`, `>&-` are descriptors, not files
            cur.writes.append(word)

    def end_segment(upto: int) -> None:
        nonlocal cur, seg_start, pending
        flush_word()
        pending = ""
        if cur.words or cur.writes:
            cur.raw = cmd[seg_start:upto]
            segs.append(cur)
        cur = Segment()
        seg_start = upto + 1

    while i < n:
        c = cmd[i]
        if quote == "'":
            if c == "'":
                quote = ""
            else:
                buf.append(c)
            i += 1
            continue
        if quote == '"':
            if c == "\\" and i + 1 < n and cmd[i + 1] in '"\\$`\n':
                if cmd[i + 1] != "\n":
                    buf.append(cmd[i + 1])
                i += 2
                continue
            if c == "`" or (c == "$" and cmd.startswith("$(", i)):
                buf.append("$")
                sub, i = _scan(cmd, i + (1 if c == "`" else 2), "`" if c == "`" else ")")
                segs.extend(sub)
                continue
            if c == '"':
                quote = ""
            else:
                buf.append(c)
            i += 1
            continue
        if c == term:                                    # the end of a substitution body
            end_segment(i)
            return segs, i + 1
        if c == "`" or (c == "$" and cmd.startswith("$(", i)):
            buf.append("$")
            in_word = True
            sub, i = _scan(cmd, i + (1 if c == "`" else 2), "`" if c == "`" else ")")
            segs.extend(sub)
            continue
        if c == "\\":
            if i + 1 < n and cmd[i + 1] != "\n":
                buf.append(cmd[i + 1])
                in_word = True
            i += 2
            continue
        if c in "'\"":
            quote, in_word = c, True
            i += 1
            continue
        if c == "#" and not in_word:
            while i < n and cmd[i] != "\n":
                i += 1
            continue
        if c in " \t":
            flush_word()
            i += 1
            continue
        if c == "\n":
            end_segment(i)
            i += 1
            while heredocs:                              # skip heredoc bodies
                delim, strip_tabs = heredocs.pop(0)
                while i < n:
                    j = cmd.find("\n", i)
                    line = cmd[i:] if j < 0 else cmd[i:j]
                    i = n if j < 0 else j + 1
                    if (line.lstrip("\t") if strip_tabs else line) == delim:
                        break
            seg_start = i
            continue
        if c in "<>" or (c == "&" and i + 1 < n and cmd[i + 1] == ">"):
            if in_word and "".join(buf).isdigit():       # `2>file`: the digit is a descriptor
                buf, in_word = [], False
            else:
                flush_word()
            for op in ("<<<", "<<-", "<<", "&>>", ">>", ">|", ">&", "<&", "<>", "&>", ">", "<"):
                if cmd.startswith(op, i):
                    pending = op
                    i += len(op)
                    break
            continue
        if c in ";|&()":
            end_segment(i)
            i += 1
            if c in "&|;" and i < n and cmd[i] == c:     # && || ;;
                i += 1
                seg_start = i
            continue
        buf.append(c)
        in_word = True
        i += 1
    end_segment(n)
    return segs, n


# Wrappers that run another command. Value: short options that consume the next token.
WRAPPERS: dict[str, set[str]] = {
    "sudo": set("ugpCDRTU"), "env": set("uCS"), "time": set(), "nice": set("n"), "timeout": set("sk"),
    "command": set(), "exec": set("a"), "nohup": set(), "setsid": set(),
}


def command_of(words: list[str]) -> tuple[str, list[str], dict[str, str]]:
    """Return (program basename, its argument words, VAR=value prefixes), skipping wrappers."""
    env: dict[str, str] = {}
    w = list(words)
    while w:
        m = _ASSIGN_RE.match(w[0])
        if m:
            env[m.group(1)] = m.group(2)
            w.pop(0)
            continue
        wrapper = os.path.basename(w[0])
        if wrapper not in WRAPPERS:
            break
        w.pop(0)
        takes = WRAPPERS[wrapper]
        if wrapper == "command" and w and w[0] in ("-v", "-V"):
            return "", [], env                           # `command -v kurek` only looks the name up
        while w and w[0].startswith("-") and w[0] != "-":
            opt = w.pop(0)
            if not opt.startswith("--") and len(opt) == 2 and opt[1] in takes and w:
                w.pop(0)
        if wrapper == "timeout" and w:
            w.pop(0)                                     # the duration
    if not w:
        return "", [], env
    return os.path.basename(w[0]), w[1:], env


# ───────────────────────────── path helpers ─────────────────────────────

def is_secret_name(path: str) -> bool:
    base = _BACKUP_SUFFIX_RE.sub("", os.path.basename(path).lower())   # this guard's own backups are as secret
    if base == "api_keys.json":
        return True
    return base.startswith(".env") and base not in ENV_TEMPLATES


def expand(path: str) -> str:
    return os.path.normpath(os.path.expanduser(os.path.expandvars(path)))


def is_rules_toml(path: str) -> bool:
    return expand(path).endswith("/kurek/rules.toml")


def is_owner_only(path: str) -> bool:
    return bool(path) and (is_secret_name(path) or is_rules_toml(path))


def adb_allow_list() -> set[str]:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    try:
        with open(os.path.join(base, "kurek", "agent-adb-allow"), encoding="utf-8") as f:
            lines = [ln.strip() for ln in f]
    except OSError:
        return set()
    return {ln for ln in lines if ln and not ln.startswith("#")}


def backup(path: str) -> str | None:
    """Copy an existing owner-only file to <file>.bak-<stamp>-agent, same mode. Never reads it into output."""
    src = os.path.abspath(expand(path))
    if not os.path.isfile(src):
        return None
    stamp = datetime.datetime.now().strftime("%Y-%m-%d-%H%M%S")
    dst = f"{src}.bak-{stamp}-agent"
    k = 1
    while os.path.exists(dst):
        k += 1
        dst = f"{src}.bak-{stamp}-{k}-agent"
    shutil.copy2(src, dst)
    os.chmod(dst, os.stat(src).st_mode & 0o7777)
    return dst


# ───────────────────────────── the rules ─────────────────────────────

@dataclass
class Verdict:
    level: int = ALLOW
    reasons: list[str] = field(default_factory=list)
    to_backup: list[str] = field(default_factory=list)

    def add(self, level: int, reason: str, files: list[str] | None = None) -> None:
        self.level = max(self.level, level)
        if reason not in self.reasons:
            self.reasons.append(reason)
        for f in files or []:
            if f not in self.to_backup:
                self.to_backup.append(f)


def _is_option(tok: str) -> bool:
    return tok.startswith("-") and tok != "-"


def read_targets(program: str, args: list[str]) -> list[str]:
    """Words a reader command would open as files (patterns, scripts and option values left out)."""
    skip_first = program in PATTERN_FIRST
    short_args = ARG_SHORT_OPTS.get(program, set())
    out: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        i += 1
        if tok == "--":
            out.extend(args[i:])
            break
        if tok.startswith("--"):
            name, eq, value = tok.partition("=")
            if name in PATTERN_LONG_OPTS:
                skip_first = False
                if not eq:
                    i += 1
            elif name in FILE_LONG_OPTS:
                skip_first = False
                if eq:
                    out.append(value)
            elif name in VALUE_LONG_OPTS and not eq:
                i += 1
            continue
        if _is_option(tok):
            cluster = tok[1:]
            if program in PATTERN_FIRST and ("e" in cluster or "f" in cluster):
                skip_first = False
            if cluster[-1:] == "e" and program in PATTERN_FIRST:
                i += 1                                   # the pattern/script itself
            elif cluster[-1:] in short_args:
                i += 1
            continue
        if skip_first:
            skip_first = False
            continue
        out.append(tok)
    return out


def in_place(args: list[str]) -> bool:
    return any(a.startswith("--in-place") or re.match(r"^-[A-Za-z]*i", a) for a in args)


def positionals(args: list[str]) -> list[str]:
    out: list[str] = []
    for a in args:
        if a == "--":
            continue
        if not _is_option(a):
            out.append(a)
    return out


def check_segment(seg: Segment, verdict: Verdict, depth: int = 0) -> None:
    program, args, env = command_of(seg.words)
    if not program:
        # a bare redirection such as `> .env` still writes
        owners = [t for t in seg.writes if is_owner_only(t)]
        if owners:
            verdict.add(ASK, "", owners)
        return

    # 1. kurek CLIs
    if program in KUREK_CLIS or (program in INTERPRETERS and _runs_kurek_cli(args)):
        verdict.add(DENY, MSG_KUREK)
        return

    # `bash -c "..."`: look inside the string
    if program in SHELLS and depth < 3:
        for idx, a in enumerate(args[:-1]):
            if a.startswith("-") and not a.startswith("--") and a.endswith("c"):
                for inner in split_command(args[idx + 1]):
                    check_segment(inner, verdict, depth + 1)
                break

    # 2. adb
    if program == "adb":
        serial = _adb_serial(args, env)
        allowed = adb_allow_list()
        host = serial.rsplit(":", 1)[0] if serial and ":" in serial else serial
        if not serial or not (serial in allowed or host in allowed):
            verdict.add(DENY, MSG_ADB)
            return

    # 3. the live daemon
    if (program == "systemctl" and any("kurek" in a for a in args)) or \
            (program in LIVE_NET_TOOLS and LIVE_ENDPOINT_RE.search(seg.raw)):
        verdict.add(ASK, MSG_LIVE)
        return

    # 4. secret reads
    sed_in_place = program in ("sed", "perl") and in_place(args)
    if program in READERS and not sed_in_place:
        targets = read_targets(program, args)
        if program == "cp" and not any(a == "-t" or a.startswith("--target-directory") for a in args) and targets:
            targets = targets[:-1]                       # the destination is handled by rule 5
        if any(is_secret_name(t) for t in targets):
            verdict.add(DENY, MSG_SECRET)
            return
    if program == "dd" and any(a.startswith("if=") and is_secret_name(a[3:]) for a in args):
        verdict.add(DENY, MSG_SECRET)
        return

    # 5. owner-only files written from Bash
    touched: list[str] = [t for t in seg.writes if is_owner_only(t)]
    pos = positionals(args)
    if program in WRITERS_ANY or sed_in_place:
        touched += [t for t in pos if is_owner_only(t)]
    elif program == "cp" and pos:
        touched += [pos[-1]] if is_owner_only(pos[-1]) else []
    elif program == "dd":
        touched += [a[3:] for a in args if a.startswith("of=") and is_owner_only(a[3:])]
    if touched:
        verdict.add(ASK, "", touched)


def _runs_kurek_cli(args: list[str]) -> bool:
    """`bash bin/kurek`, `python3 -u bin/kurek-ask`: any later word naming a kurek CLI.

    Scanning stops at -m and -c (module and inline-code mode), so `python3 -m pytest -k kurek` is not
    mistaken for a launch; `bash -c '...'` strings are parsed separately.
    """
    for a in args:
        if a in ("-m", "-c"):
            return False
        if os.path.basename(a) in KUREK_CLIS:
            return True
    return False


def _adb_serial(args: list[str], env: dict[str, str]) -> str:
    serial = env.get("ANDROID_SERIAL", "")
    i = 0
    while i < len(args):                                 # global options come before the subcommand
        a = args[i]
        if not _is_option(a):
            if a in ("connect", "disconnect", "pair"):
                return args[i + 1] if i + 1 < len(args) else ""
            break
        if a in ("-s", "-t", "-H", "-P") and i + 1 < len(args):
            if a == "-s":
                serial = args[i + 1]
            i += 1
        i += 1
    return serial


def check_bash(command: str, verdict: Verdict) -> None:
    for seg in split_command(command):
        check_segment(seg, verdict)


def check(data: dict) -> Verdict:
    verdict = Verdict()
    tool = data.get("tool_name") or ""
    ti = data.get("tool_input")
    if not isinstance(ti, dict):
        return verdict
    if tool == "Bash":
        cmd = ti.get("command")
        if isinstance(cmd, str):
            check_bash(cmd, verdict)
    elif tool == "Read":
        if is_secret_name(str(ti.get("file_path") or "")):
            verdict.add(DENY, MSG_SECRET)
    elif tool == "Grep":
        if is_secret_name(str(ti.get("path") or "")):
            verdict.add(DENY, MSG_SECRET)
    elif tool in ("Edit", "Write", "MultiEdit"):
        path = str(ti.get("file_path") or "")
        if is_owner_only(path):
            verdict.add(ASK, "", [path])
    return verdict


def finish(verdict: Verdict) -> int:
    if verdict.level == DENY:
        print("\n".join(r for r in verdict.reasons if r), file=sys.stderr)
        return 2
    if verdict.level == ASK:
        saved: list[str] = []
        for path in verdict.to_backup:
            try:
                made = backup(path)
            except OSError as e:
                print(f"[guard] backup failed: {type(e).__name__}", file=sys.stderr)
                made = None
            if made:
                saved.append(made)
        reasons = [r for r in verdict.reasons if r]
        if verdict.to_backup:
            where = f"Backup saved at {', '.join(saved)}." if saved else "No existing file to back up."
            reasons.append(f"Owner-only file. {where} Approve only if the owner asked for this edit.")
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "ask",
            "permissionDecisionReason": " ".join(reasons),
        }}))
    return 0


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
        return 0
    try:
        if not isinstance(data, dict):
            return 0
        return finish(check(data))
    except Exception as e:  # noqa: BLE001 - a broken guard must never block the owner's work
        print(f"[guard] internal error: {type(e).__name__}", file=sys.stderr)
        return 0


if __name__ == "__main__":
    sys.exit(main())
