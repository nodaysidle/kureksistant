"""Filter retired facts at retrieval time. Original logs and the audit ledger stay intact."""
import re
from typing import Any

from memory import ledger


def _normal(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", text.casefold()))


class RetiredFacts:
    def __init__(self) -> None:
        self.patterns = []
        for row in ledger.retired():
            key = _normal((row["key"] or "").split("/")[-1])
            text = re.sub(r"^\[[^\]]+\] ", "", row["text"])
            value = text.partition(":")[2] if key and _normal(text.partition(":")[0]) == key else text
            for raw in (value, row["heard"] or "", row["reason"] or ""):
                phrase = _normal(raw)
                if not phrase:
                    continue
                # Short/common values must be paired with the subject.
                self.patterns.append((f" {phrase} ", set(key.split()) if len(phrase) < 5 else set()))

    def matches(self, text: str) -> bool:
        if not self.patterns:
            return False
        normalized = f" {_normal(text)} "
        return any(phrase in normalized and all(f" {w} " in normalized for w in subject)
                   for phrase, subject in self.patterns)

    def filter_log(self, text: str) -> str:
        if not self.patterns:
            return text
        turns = re.split(r"(?m)(?=^### \[[^\n]+\] turn$)", text)
        return "".join(t for t in turns if not self.matches(t))

    def filter_lines(self, text: str) -> str:
        if not self.patterns:
            return text
        return "".join(line for line in text.splitlines(keepends=True) if not self.matches(line))

    def filter_history(self, history: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not self.patterns:
            return history
        groups: list[list[dict[str, Any]]] = []
        for item in history:
            if not groups or item.get("role") == "user":
                groups.append([])
            groups[-1].append(item)
        return [item for group in groups if not self.matches(str(group)) for item in group]
