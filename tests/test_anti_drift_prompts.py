"""Anti-drift guard (docs/ANTI-DRIFT.md): reply length and language live only in the
user's rules.toml, and no code writes that file."""
from __future__ import annotations

import re
from pathlib import Path

import kurek_daemon as daemon
from core import rules
from tests.test_no_length_rule import LENGTH_RULE
from tests.test_stream_errors import _make_lite_engine

ROOT = Path(__file__).resolve().parents[1]

# A number of sentences or words, singular or plural, with at most one word between:
# "1 to 15 sentences", "under 300 words", "4 sentences maximum", "1-2 sentence summary", "1 punchy sentence".
LENGTH_LIMIT = re.compile(r"\b\d+\s*(?:to|-|–)?\s*\d*\s+(?:\w+\s+)?(?:sentences?|words?)\b", re.I)
LANGUAGE_POLICY = re.compile(r"reply in (?:english|slovenian|italian)\b|\b(?:english|language)[- ]only\b", re.I)


def _system_prompt(monkeypatch, tmp_path, rules_file: Path | None = None) -> str:
    """The first system message of a turn. Without rules_file the rules blocks are stubbed to empty,
    so the text is the daemon's own; with it, the real rules code renders that file."""
    engine = _make_lite_engine(monkeypatch)
    engine.history_file = tmp_path / "hist.json"
    if rules_file is None:
        monkeypatch.setattr(rules, "prompt_block", lambda: "")
        monkeypatch.setattr(rules, "pinned_block", lambda: "")
    else:
        monkeypatch.setattr(rules, "RULES_PATH", rules_file)
    seen: list[list[dict]] = []

    def fake_stream(**kwargs):
        seen.append(kwargs["messages"])
        yield {"type": "done", "full_content": "ok"}

    monkeypatch.setattr(daemon, "stream_deepseek_sentences", fake_stream)
    engine.handle_text_query("hello")
    return seen[0][0]["content"]


def _length_phrases(prompt: str) -> set[str]:
    return {m.group(0) for m in LENGTH_LIMIT.finditer(prompt)}


def test_system_prompt_defers_length_and_language_to_user_rules(monkeypatch, tmp_path):
    prompt = _system_prompt(monkeypatch, tmp_path)
    assert not _length_phrases(prompt), _length_phrases(prompt)  # owner, 2026-12-08: no length rule at all
    assert not LENGTH_RULE.search(prompt), LENGTH_RULE.search(prompt).group(0)  # also terse/brief/punchy/short wording
    assert not LANGUAGE_POLICY.search(prompt), LANGUAGE_POLICY.search(prompt).group(0)


def test_user_rules_are_rendered_into_the_system_prompt(monkeypatch, tmp_path):
    # "[USER RULES]" is already named in the persona and in WHO_WINS, so the label proves nothing:
    # the rule's own text must arrive, under the rules header, ahead of the memory blocks.
    rules_file = tmp_path / "rules.toml"
    rules_file.write_text('[[rule]]\nid = "zz-sentinel"\ntext = "ZZ SENTINEL RULE TEXT"\n', encoding="utf-8")
    prompt = _system_prompt(monkeypatch, tmp_path, rules_file)
    assert "- [zz-sentinel] ZZ SENTINEL RULE TEXT" in prompt
    assert prompt.count(rules.RULES_HEADER) == 1
    assert prompt.index(rules.RULES_HEADER) < prompt.index("[NODAYSIDLE PORTFOLIO")


def test_no_second_copy_of_the_prompt():
    # core/prompt.txt was a copy nothing loaded; it drifted from the real prompt.
    assert not (ROOT / "core" / "prompt.txt").exists()


def test_only_core_rules_touches_the_rules_file_and_it_never_writes():
    for py in [ROOT / "kurek_daemon.py", *ROOT.glob("core/*.py"), *ROOT.glob("actions/*.py"), *ROOT.glob("memory/*.py")]:
        if py.name == "rules.py":
            continue
        assert "RULES_PATH" not in py.read_text(encoding="utf-8"), py
    src = (ROOT / "core" / "rules.py").read_text(encoding="utf-8")
    for call in ("write_text", "write_bytes", "open(", ".unlink", "os.replace", "shutil."):
        assert call not in src, call
