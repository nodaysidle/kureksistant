---
title: Classify report reads separately from the failures they describe
author: Nodaysidle
date: 2026-12-24
branch: main
id: l-77a6a2dc
scope: repo
status: active
src: agent
touches:
  - core/claim_gate.py
  - core/nightly.py
  - actions/_project_memory.py
---

## Decided
Return ToolResult at the reader because the legacy text classifier interprets a report containing “failed” as a failure of the lookup itself.

## Tried and ruled out
Checking only the numbers in replies missed incorrect outcomes in the event stream. Even a healthy report includes the label “Failed units”. A second false alarm came from interpreting “Saved nightly brief” as a new write.

## Watch out
Test both the reported tool outcome and the final reply. A read must never count as evidence for saving or deleting a file.
