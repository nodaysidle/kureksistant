---
title: "Kurek speaks with an x.ai voice served by OpenRouter, and has no x.ai account"
author: Nodaysidle
date: 2026-12-08
branch: chore/remove-xai-account
id: l-739ea010
scope: repo
status: active
replaces: l-ac3ae6b7
src: agent
touches:
  - core/tts.py
  - kurek_daemon.py
  - ".env.example"
---

## Decided
2026-12-08, owner: the owner's own x.ai account is removed from Kurek. Speech is still x.ai's Grok voice, but only through OpenRouter: model x-ai/grok-voice-tts-1.0 on openrouter.ai/api/v1/audio/speech, voice Altair (changed from Leo; the code default is altair when KUREK_TTS_VOICE is unset), then the Gemini fallback, then spd-say. The opt-in live voice mode (core/live_voice.py, the x.ai realtime websocket, KUREK_LIVE_VOICE) was removed with the account, on purpose. Nothing in Kurek calls x.ai or reads XAI_API_KEY; the name stays only in the secret-redaction lists.

## Watch out
Speech must not be shortened, cut or reordered by this change: the OpenRouter, Gemini, spd-say order and the sentence queue are unchanged. kurek doctor now requires OPENROUTER_API_KEY (the voice) and no longer checks XAI_API_KEY. Do not add an x.ai route back without the owner's word.

In the code: core/tts.py CloudTTSEngine.synthesize / _synthesize_openrouter / _VOICE_ALIASES (sol maps to sal); env KUREK_TTS_VOICE (voice) and KUREK_TTS_MODEL (OpenRouter speech model); tests/test_tts_no_xai.py.
