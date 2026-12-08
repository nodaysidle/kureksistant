"""Owner, 2026-12-08: Kurek's answer has no length rule. No prompt text this repo owns may ask for a
short, brief, terse or N-sentence answer. Length, if ever, is the owner's to write in rules.toml."""
from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FILES = [ROOT / "kurek_daemon.py", ROOT / "core/context.py", ROOT / "core/live_voice.py", ROOT / "core/confirm.py",
         *sorted((ROOT / "actions").glob("*.py"))]
_N = r"(?:one|two|three|four|five|\d+)"
LENGTH_RULE = re.compile(
    rf"\b(?:terse(?:ly)?|punchy|brief(?:ly)?|brevity|concise(?:ly)?|succinct(?:ly)?"
    rf"|{_N}(?:\s*(?:-|–|to)\s*{_N})?\s+(?:\w+\s+)?(?:sentences?|words?)"
    rf"|{_N}-sentence"
    rf"|keep (?:it|answers?|replies|spoken answers) short"
    rf"|short,?\s+(?:natural\s+)?(?:spoken\s+)?sentences?)\b",
    re.I,
)


def _docstring_ids(tree: ast.AST) -> set[int]:
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                ids.add(id(first.value))
    return ids


def _prompt_strings(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    skip = _docstring_ids(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            yield node.lineno, node.value


def test_no_prompt_sets_a_reply_length():
    hits = [f"{p.relative_to(ROOT)}:{line}: {m.group(0)!r}"
            for p in FILES for line, text in _prompt_strings(p) for m in LENGTH_RULE.finditer(text)]
    assert not hits, "length rules in prompt text:\n" + "\n".join(hits)


def test_the_detector_catches_the_known_shapes():
    for bad in ("a punchy 1-2 sentence summary", "Answer in 1 to 3 punchy sentences", "stay terse",
                "keep spoken answers short", "in one sentence", "Answer in short, natural spoken sentences",
                "Structure: 1-sentence overview", "Briefly inform the user", "under 300 words"):
        assert LENGTH_RULE.search(bad), bad
    for ok in ("ask exactly one direct question", "a short lead-in", "short-term task", "Answer in natural spoken sentences"):
        assert not LENGTH_RULE.search(ok), ok
