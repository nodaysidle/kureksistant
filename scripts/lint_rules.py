#!/usr/bin/env python3
"""Mechanical checks for the repo's prose rules (.claude/rules/*.md, docs/ANTI-DRIFT.md).

    python scripts/lint_rules.py                 # whole tree, fail on NEW violations
    python scripts/lint_rules.py FILE [FILE...]  # only these files (editor hook)
    python scripts/lint_rules.py --strict        # CI: also fail when the baseline is stale-high
    python scripts/lint_rules.py --update-baseline
    python scripts/lint_rules.py --list          # print every violation, baselined or not

A single deliberate exception goes on the offending line as `# lint-rules: allow <rule> <reason>`.
Exit 0 = nothing new. Exit 1 = new violations (printed as path:line: RULE message).
The baseline (scripts/lint_rules_baseline.json) stores per-rule, per-file COUNTS of the
violations that existed when the rule was added. A file may never exceed its count.
Standard library only; whole tree runs in well under a second.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE_REL = "scripts/lint_rules_baseline.json"

# Production code the rules apply to. tests/ is exempt (except the *.bak rule).
PROD_PREFIXES = ("actions/", "core/", "memory/", "config/", "scripts/")
PROD_FILES = ("kurek_daemon.py",)

SUBPROCESS_FUNCS = {"run", "check_output", "check_call", "call"}
TERMINAL_RE = re.compile(
    r"(?<![\w-])(ghostty|alacritty|kitty|foot|footclient|wezterm|konsole|xterm|urxvt|"
    r"gnome-terminal|xfce4-terminal|terminator|tilix|monstar)(?![\w-])", re.I)
OS_STRING_RE = re.compile(r"^(Darwin|Windows|win32|darwin)$")
OS_NAMES = {"is_mac", "is_windows", "winreg", "CREATE_NO_WINDOW"}
RULES_FILE_STR_RE = re.compile(r"rules\.toml|KUREK_RULES_FILE")
SECRET_ENV_RE = re.compile(r"(API_KEY|_TOKEN|_SECRET|PASSWORD)$")

ALLOW = {
    "hyprctl": {"actions/_hypr.py"},
    "terminal": set(),                                   # no module owns terminal names; use xdg-terminal-exec
    "rules-file": {"core/rules.py", "actions/_safe_paths.py", "actions/run.py"},
    "ledger-write": {"actions/memory_tool.py"},          # plus everything under memory/
    "secret-read": {"memory/config_manager.py"},
}


@dataclass(frozen=True)
class Violation:
    rule: str
    path: str
    line: int
    msg: str


SELF = "scripts/lint_rules.py"  # its own patterns and allowlists name every forbidden thing


def is_prod(rel: str) -> bool:
    return rel != SELF and (rel in PROD_FILES or rel.startswith(PROD_PREFIXES))


def _docstring_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                ids.add(id(body[0].value))
    return ids


class _Visitor(ast.NodeVisitor):
    def __init__(self, rel: str, tree: ast.AST):
        self.rel = rel
        self.out: list[Violation] = []
        self.doc_ids = _docstring_ids(tree)
        self.sub_mods: set[str] = set()      # names bound to the subprocess module
        self.sub_funcs: dict[str, str] = {}  # local name -> subprocess function
        self.ledger_mods: set[str] = set()
        self.ledger_funcs: dict[str, str] = {}
        self.popen_names: set[str] = set()   # "p" or "self.proc" assigned from Popen(...)
        self.func_depth = 0

    def add(self, rule: str, node: ast.AST, msg: str) -> None:
        self.out.append(Violation(rule, self.rel, getattr(node, "lineno", 0), msg))

    # -- imports ---------------------------------------------------------------
    def visit_Import(self, node: ast.Import) -> None:
        for a in node.names:
            if a.name == "subprocess":
                self.sub_mods.add(a.asname or "subprocess")
            if a.name == "memory.ledger" and a.asname:
                self.ledger_mods.add(a.asname)
            if a.name == "winreg":
                self.add("os-branch", node, "imports winreg (Linux only)")
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for a in node.names:
            local = a.asname or a.name
            if node.module == "subprocess":
                self.sub_funcs[local] = a.name
            if node.module == "memory" and a.name == "ledger":
                self.ledger_mods.add(local)
            if node.module == "memory.ledger" and a.name in {"append", "retract"}:
                self.ledger_funcs[local] = a.name
        self.generic_visit(node)

    # -- scopes ----------------------------------------------------------------
    def _scope(self, node: ast.AST) -> None:
        self.func_depth += 1
        self.generic_visit(node)
        self.func_depth -= 1

    visit_FunctionDef = visit_AsyncFunctionDef = visit_Lambda = _scope

    def _is_sub_call(self, call: ast.Call, names: set[str]) -> str | None:
        f = call.func
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) \
                and f.value.id in self.sub_mods and f.attr in names:
            return f.attr
        if isinstance(f, ast.Name) and self.sub_funcs.get(f.id) in names:
            return self.sub_funcs[f.id]
        return None

    @staticmethod
    def _key(node: ast.AST) -> str | None:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            return f"{node.value.id}.{node.attr}"
        return None

    # -- assignments / with: remember Popen handles -----------------------------
    def _track_popen(self, target: ast.AST, value: ast.AST | None) -> None:
        if isinstance(value, ast.Call) and self._is_sub_call(value, {"Popen"}):
            key = self._key(target)
            if key:
                self.popen_names.add(key)

    def visit_Assign(self, node: ast.Assign) -> None:
        for t in node.targets:
            self._track_popen(t, node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._track_popen(node.target, node.value)
        self.generic_visit(node)

    def visit_With(self, node: ast.With) -> None:
        for item in node.items:
            if item.optional_vars is not None:
                self._track_popen(item.optional_vars, item.context_expr)
        self.generic_visit(node)

    # -- module-level Path.home() (A8) -------------------------------------------
    # handled in visit_Call via func_depth

    def visit_Call(self, node: ast.Call) -> None:
        kw = {k.arg for k in node.keywords}
        # R1 subprocess timeouts
        name = self._is_sub_call(node, SUBPROCESS_FUNCS)
        if name and "timeout" not in kw and None not in kw:
            self.add("subprocess-timeout", node, f"subprocess.{name}() without timeout=")
        f = node.func
        if isinstance(f, ast.Attribute) and f.attr in {"wait", "communicate"} \
                and self._key(f.value) in self.popen_names:
            has_t = "timeout" in kw or (f.attr == "wait" and node.args) \
                or (f.attr == "communicate" and len(node.args) >= 2)
            if not has_t:
                self.add("subprocess-timeout", node, f"Popen.{f.attr}() without timeout")
        # ledger writes
        if isinstance(f, ast.Attribute) and f.attr in {"append", "retract"} \
                and isinstance(f.value, ast.Name) and f.value.id in self.ledger_mods:
            self.add("ledger-write", node, f"ledger.{f.attr}() outside the memory writers")
        if isinstance(f, ast.Name) and f.id in self.ledger_funcs:
            self.add("ledger-write", node, f"ledger.{self.ledger_funcs[f.id]}() outside the memory writers")
        # secrets: os.getenv("X_API_KEY") / os.environ.get("X_API_KEY")
        if self._is_env_read(f) and node.args:
            self._check_secret_arg(node.args[0], node)
        # platform.system()
        if isinstance(f, ast.Attribute) and f.attr == "system" and isinstance(f.value, ast.Name) \
                and f.value.id == "platform":
            self.add("os-branch", node, "platform.system() (Linux only)")
        if isinstance(f, ast.Name) and f.id in {"is_mac", "is_windows"}:
            self.add("os-branch", node, f"{f.id}() (Linux only)")
        # module-level Path.home()
        if self.func_depth == 0 and isinstance(f, ast.Attribute) and f.attr == "home" \
                and isinstance(f.value, ast.Name) and f.value.id == "Path":
            self.add("module-home", node, "Path.home() evaluated at import time")
        self.generic_visit(node)

    @staticmethod
    def _is_env_read(f: ast.AST) -> bool:
        if isinstance(f, ast.Attribute) and f.attr == "getenv" and isinstance(f.value, ast.Name) and f.value.id == "os":
            return True
        return (isinstance(f, ast.Attribute) and f.attr == "get" and isinstance(f.value, ast.Attribute)
                and f.value.attr == "environ")

    def _check_secret_arg(self, arg: ast.AST, node: ast.AST) -> None:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and SECRET_ENV_RE.search(arg.value):
            self.add("secret-read", node, f"reads secret env var {arg.value} outside memory/config_manager.py")

    def visit_Subscript(self, node: ast.Subscript) -> None:
        v = node.value
        if isinstance(v, ast.Attribute) and v.attr == "environ":
            sl = node.slice
            self._check_secret_arg(sl, node)
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.value, ast.Name) and node.value.id == "sys" and node.attr == "platform":
            self.add("os-branch", node, "sys.platform (Linux only)")
        if node.attr == "RULES_PATH":
            self.add("rules-file", node, "RULES_PATH used outside the rules owners")
        if node.attr in OS_NAMES:
            self.add("os-branch", node, f"{node.attr} (Linux only)")
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if node.id == "RULES_PATH":
            self.add("rules-file", node, "RULES_PATH used outside the rules owners")
        if node.id in {"CREATE_NO_WINDOW", "winreg"}:
            self.add("os-branch", node, f"{node.id} (Linux only)")
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        s = node.value
        if not isinstance(s, str) or id(node) in self.doc_ids:
            return
        if "hyprctl" in s:
            self.add("hyprctl", node, "hyprctl outside actions/_hypr.py")
        if TERMINAL_RE.search(s) and len(s) <= 200:
            self.add("terminal", node, f"hardcoded terminal name in {s[:40]!r}")
        if RULES_FILE_STR_RE.search(s) and len(s) <= 200:
            self.add("rules-file", node, "rules.toml path/env outside the rules owners")
        if OS_STRING_RE.match(s):
            self.add("os-branch", node, f"OS literal {s!r} (Linux only)")
        if "api_keys.json" in s and len(s) <= 200:
            self.add("secret-read", node, "api_keys.json outside memory/config_manager.py")


def check_source(rel: str, source: str) -> list[Violation]:
    """All violations in one file. `rel` is the repo-relative posix path (rules are path-scoped)."""
    if not is_prod(rel):
        return []
    try:
        tree = ast.parse(source, filename=rel)
    except SyntaxError:
        return []  # ruff reports syntax errors; do not double-report
    v = _Visitor(rel, tree)
    v.visit(tree)
    lines = source.splitlines()
    out = []
    for x in v.out:
        if x.rule in ALLOW and (x.path in ALLOW[x.rule]):
            continue
        if 0 < x.line <= len(lines) and f"lint-rules: allow {x.rule}" in lines[x.line - 1]:
            continue                                     # deliberate, reviewed exception on that line
        if x.rule == "ledger-write" and x.path.startswith("memory/"):
            continue
        out.append(x)
    return sorted(set(out), key=lambda x: (x.line, x.rule))


def stray_backups(root: Path) -> list[Violation]:
    r = subprocess.run(["git", "ls-files"], cwd=root, capture_output=True, text=True, timeout=30)
    out = []
    for p in r.stdout.splitlines():
        base = p.rsplit("/", 1)[-1]
        if (".bak" in base or base.endswith((".orig", ".rej"))) and not p.startswith(("android/", "dist/")):
            out.append(Violation("stray-backup", p, 0, "backup file is tracked; delete it"))
    return out


def tracked_py(root: Path) -> list[str]:
    r = subprocess.run(["git", "ls-files", "*.py"], cwd=root, capture_output=True, text=True, timeout=30)
    return [p for p in r.stdout.splitlines() if is_prod(p)]


def collect(root: Path, files: list[str] | None) -> list[Violation]:
    out: list[Violation] = []
    for rel in files if files is not None else tracked_py(root):
        p = root / rel
        if p.suffix == ".py" and p.is_file():
            out += check_source(rel, p.read_text(encoding="utf-8", errors="replace"))
    if files is None:
        out += stray_backups(root)
    return out


def counts(vs: list[Violation]) -> dict[str, dict[str, int]]:
    c: dict[str, Counter] = {}
    for v in vs:
        c.setdefault(v.rule, Counter())[v.path] += 1
    return {r: dict(sorted(files.items())) for r, files in sorted(c.items())}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="*")
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--update-baseline", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--root", default=str(ROOT))
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()
    baseline_path = root / BASELINE_REL
    files = None
    if a.files:
        files = []
        for f in a.files:
            p = Path(f).resolve()
            try:
                files.append(p.relative_to(root).as_posix())
            except ValueError:
                pass
    vs = collect(root, files)
    if a.update_baseline:
        if files is not None:
            print("--update-baseline works on the whole tree only", file=sys.stderr)
            return 2
        baseline_path.write_text(json.dumps(counts(vs), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"baseline written: {len(vs)} violations in {BASELINE_REL}")
        return 0
    if a.list:
        for v in vs:
            print(f"{v.path}:{v.line}: {v.rule} {v.msg}")
        return 0
    base = json.loads(baseline_path.read_text(encoding="utf-8")) if baseline_path.exists() else {}
    now = counts(vs)
    bad = False
    for rule, per_file in now.items():
        for path, n in per_file.items():
            allowed = base.get(rule, {}).get(path, 0)
            if n > allowed:
                bad = True
                print(f"NEW {rule}: {path} has {n}, baseline allows {allowed}", file=sys.stderr)
                for v in vs:
                    if v.rule == rule and v.path == path:
                        print(f"  {v.path}:{v.line}: {v.rule} {v.msg}", file=sys.stderr)
    if a.strict and files is None:
        for rule, per_file in base.items():
            for path, allowed in per_file.items():
                n = now.get(rule, {}).get(path, 0)
                if n < allowed:
                    bad = True
                    print(f"STALE {rule}: {path} has {n}, baseline says {allowed}; "
                          f"run: python scripts/lint_rules.py --update-baseline", file=sys.stderr)
    if not bad:
        print(f"lint_rules OK ({len(vs)} baselined violations)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
