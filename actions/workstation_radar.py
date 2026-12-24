"""Read-only workspace snapshot for interactive queries and the nightly brief."""
from __future__ import annotations

import concurrent.futures
import os
from pathlib import Path
import re
import subprocess

from core.tool_result import ToolResult

WORKSPACE_ROOTS = [Path.home() / "dev", Path.home() / "dev/nodaysidle"]


def _check_single_repo(repo_path: Path) -> dict | None:
    # Avoid optional index writes, lazy fetches and repo-supplied executable helpers.
    git = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
           "-c", "core.hooksPath=/dev/null", "-C", str(repo_path)]
    env = dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    try:
        # Check both local and worktree configuration, excluding trusted user/system config.
        filters = subprocess.run(
            [*git, "config", "--includes", "--name-only", "--get-regexp", r"^filter\..*\.(clean|process)$"],
            env=dict(env, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1"),
            capture_output=True, timeout=2,
        )
        if filters.returncode != 1 or filters.stderr:
            return None
        status = subprocess.run(
            [*git, "status", "--porcelain=v2", "--branch", "--show-stash",
             "--untracked-files=normal", "--ignore-submodules=dirty"],
            capture_output=True, text=True, errors="replace", timeout=4, env=env, check=True,
        )
        if status.stderr:
            return None
    except (OSError, subprocess.SubprocessError):
        return None

    lines = status.stdout.splitlines()
    headers = {key: value for line in lines if line.startswith("# ")
               for key, _, value in [line[2:].partition(" ")]}
    counts = re.fullmatch(r"\+(\d+) -(\d+)", headers.get("branch.ab", ""))
    return {
        "name": repo_path.name,
        "branch": headers.get("branch.head", "unknown"),
        "head": headers.get("branch.oid"),
        "modified": sum(line.startswith(("1 ", "2 ", "u ")) for line in lines),
        "untracked": sum(line.startswith("? ") for line in lines),
        "ahead": int(counts[1]) if counts else None,
        "behind": int(counts[2]) if counts else None,
        "stashes": int(headers.get("stash", "0")),
    }


def recent_commit(repo: Path, head: str | None):
    """Read the specific commit observed by status, even if HEAD moves during the query."""
    if not head or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", head):
        return None
    from actions.run import _redact_secrets
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "--no-replace-objects", "-C", str(repo), "log",
             "-1", "--no-show-signature", "--format=%cI%x00%s", head, "--"],
            env=dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0"),
            capture_output=True, timeout=2, check=True, text=True, errors="replace",
        )
    except (OSError, subprocess.SubprocessError):
        return None
    timestamp, _, subject = result.stdout.strip().partition("\0")
    return {"at": timestamp, "subject": _redact_secrets(subject[:512])[:180]}


def scan():
    repos = []
    unavailable = 0
    for root in WORKSPACE_ROOTS:
        if root.is_symlink():
            continue
        try:
            for path in root.iterdir():
                if not path.is_symlink() and (path / ".git").exists():
                    repos.append(path)
        except FileNotFoundError:
            continue
        except OSError:
            unavailable += 1
    repos.sort(key=lambda path: path.name.casefold())
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = [r for r in pool.map(_check_single_repo, repos) if r is not None]
    return results, unavailable + len(repos) - len(results)


def summary(results, unavailable):
    dirty = [r for r in results if r["modified"] or r["untracked"]]
    ahead = [r for r in results if r["ahead"]]
    unknown = sum(r["ahead"] is None for r in results)
    untracked = sum(bool(r["untracked"]) for r in results)

    def names(group):
        labels = [re.sub(r"[^\w.-]", "_", r["name"])[:32] for r in group[:3]]
        return " (" + ", ".join(labels) + ")" if labels else ""

    return (f"{len(results)} repos checked, {unavailable} unavailable. "
            f"{len(dirty)} dirty{names(dirty)}, {untracked} with untracked files. "
            f"{len(ahead)} ahead{names(ahead)}, {unknown} unknown vs local upstream refs.")


def workstation_radar(parameters: dict | None = None, **kwargs) -> str:
    mode = (parameters or {}).get("filter", "actionable")
    if mode == "nightly":
        from core import nightly, proactive
        return nightly.latest(proactive.current())

    results, unavailable = scan()
    lines = [summary(results, unavailable)]
    for repo in results:
        details = [f"{repo[key]} {key}" for key in ("modified", "untracked", "ahead", "behind", "stashes")
                   if repo[key]]
        if repo["ahead"] is None:
            details.append("upstream comparison unknown")
        if details or mode == "all":
            lines.append(f"- {repo['name']} ({repo['branch']}): {', '.join(details) or 'clean and even with local upstream ref'}")
    return ToolResult("\n".join(lines), "ok", checked=len(results), unavailable=unavailable)


TOOL = {
    "name": "workstation_radar",
    "description": "Check repos under ~/dev and ~/dev/nodaysidle for dirty files, stashes and commits ahead of local upstream refs. Use nightly for the last saved workstation and system health report.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "filter": {
                "type": "STRING",
                "description": "actionable (default), all, or nightly (saved report only)",
                "enum": ["actionable", "all", "nightly"]
            }
        }
    },
    "handler": workstation_radar,
}
