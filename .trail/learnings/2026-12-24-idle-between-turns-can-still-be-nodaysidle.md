---
title: Idle between turns can still be an active live call
author: Nodaysidle
date: 2026-12-24
branch: main
id: l-c3b5d6fe
scope: repo
status: active
src: agent
touches:
  - core/live_voice.py
---

## Decided
An authenticated voice connection counts as a call until its session exits because the engine can be idle even with the microphone open on the phone. The nightly worker checks that count before collecting a report.

## Tried and ruled out
Checking the engine lock and speaker alone misses pauses while the phone WebSocket remains open. A per-turn flag would allow the worker to start between sentences.

## Watch out
Multiple sessions can overlap. Release the count in finally even if a session exits with an error. Store the report separately from events so a silent check cannot become a notification.
