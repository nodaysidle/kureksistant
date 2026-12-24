---
title: Keep decision reasons out of ordinary recall after correction
author: Nodaysidle
date: 2026-12-24
branch: main
id: l-cb1d886a
scope: repo
status: active
src: agent
touches:
  - memory/ledger.py
  - memory/forgetting.py
---

## Decided
Track the plain choice and reason separately when filtering old conversation turns because either can recur without the rest of the formatted entry. Explicit timeline requests follow live tips back through their revisions.

## Tried and ruled out
Filtering just the composite ledger text left the old reason searchable on its own. Filtering every superseded field also hid a current task whenever only its state changed.

## Watch out
A retracted or expired tip must hide the whole chain. Preserve active values and reasons across state transitions. Test both outcomes with an isolated ledger.
