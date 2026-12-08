---
name: kurek-memory-antidrift
description: Load before changing anything in Kurek that reads or writes memory, user rules or the system prompt (memory/, core/rules.py, core/proposals.py, the dream cycle, Jev triage, the prompt builder).
---

# Memory, rules and prompt changes

1. Read `docs/ANTI-DRIFT.md` first. Its invariant: what the user wrote must reach the model exactly as written, and nothing that came from a model, the web, a log or a tool may change it.
2. Run `scripts/rules_eval.py` before and after your change and compare.
