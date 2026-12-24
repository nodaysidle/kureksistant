"""Paths named in the agent instruction files must exist, so agents aren't sent to dead ends."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Backticked repo paths: contain a slash or end in a known file suffix; skip ~, $VARS, globs and placeholders.
_PATH = re.compile(r"`([A-Za-z0-9_.][\w./-]*(?:/|\.(?:md|py|sh|toml|json|yml|yaml)))`")
LAZY = {"docs/adr/", ".trail/cache/", ".trail/cache/INDEX.md"}  # documented as created lazily


def _named_paths(doc: Path) -> set[str]:
    text = doc.read_text(encoding="utf-8")
    text = re.sub(r"```.*?```", "", text, flags=re.DOTALL)  # layout trees and examples
    return {p for p in _PATH.findall(text) if "<" not in p and "*" not in p}


def test_agents_md_paths_exist() -> None:
    missing = sorted(p for p in _named_paths(ROOT / "AGENTS.md") if p not in LAZY and not (ROOT / p).exists())
    assert not missing, f"AGENTS.md names paths that don't exist: {missing}"


def test_agent_docs_read_first_paths_exist() -> None:
    doc = ROOT / "docs" / "agents" / "domain.md"
    named = _named_paths(doc)
    assert "docs/GLOSSARY.md" in named
    assert (ROOT / "docs" / "GLOSSARY.md").exists()
