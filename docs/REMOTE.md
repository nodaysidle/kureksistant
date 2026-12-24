# Phone remote (Kurek Remote)

Kurek Remote is an Android app that sends prompts to the daemon. Remote access is off by default. Without a token and a bind mode, the daemon listens on `127.0.0.1:8790` only.

## Pairing over Tailscale

1. In `.env`, set a token of 32 characters or more. Generate one with `openssl rand -hex 32`.

   ```bash
   KUREK_REMOTE_TOKEN=<the 64-character hex string>
   KUREK_REMOTE_BIND=tailscale
   ```

2. Restart the daemon with `systemctl --user restart kurek.service`.
3. Install the Kurek Remote release APK from the release page, or build it from [`android/`](../android/) with `./gradlew :app:assembleRelease`.
4. In the app settings, enter the PC's Tailscale IPv4 address or MagicDNS name, port `8790`, and the same token.

If Tailscale has no IPv4 address yet, the daemon listens on loopback and retries when Tailscale comes up.

## Voice-to-Voice (Live Mode)

When `KUREK_REMOTE_TOKEN` is configured, the daemon automatically starts a native full-duplex WebSocket voice server on port `8791` (`ws://<host>:8791/live`, bound to the same hosts as HTTP including Tailscale rebind).

- Tap **Voice mode** in the Material 3 dark app (or use the home-screen widget) to converse hands-free.
- Streams 16 kHz PCM16 up with hardware echo cancellation, noise suppression, and AGC; streams 24 kHz PCM16 back over loudspeaker or car Bluetooth media audio (`MODE_NORMAL` + `USAGE_ASSISTANT`, never hijacking car head units as a phone call).
- Uses Kurek's exact DeepSeek-Flash brain, rules, memory ledger, vocabulary replacements, Grok Altair voice via OpenRouter, and workstation tools (gated by `KUREK_REMOTE_ALLOW_EXEC`).
- Supports instant barge-in by voice or by tapping **Interrupt**, while live transcripts and tool-call pills stream into the chat view.
- On Xiaomi MIUI/HyperOS devices, set Kurek's Battery saver mode to **No restrictions** so live voice stays alive when the screen locks.

## Settings

| Variable | Default | Effect |
|---|---|---|
| `KUREK_REMOTE_TOKEN` | empty | Required for any remote bind. 32 characters or more. |
| `KUREK_REMOTE_BIND` | empty | `tailscale` binds to the Tailscale address. An explicit host address is also accepted. |
| `KUREK_BIND` | empty | Explicit bind host, for example `127.0.0.1`. `0.0.0.0` exposes every interface, so only use it if you understand the risk. |
| `KUREK_REMOTE_ALLOW_EXEC` | off | Lets remote prompts run `desktop_control`, `code_helper`, `dev_agent`, `run` and `codebase`. It also enables the unrestricted shell in `run`, locally and remotely. |
| `KUREK_REMOTE_LOCAL_TTS` | off | Set to `1` so remote prompts also speak on the PC. By default they are silent on the PC. |
| `KUREK_LIVE_VOICE` | `1` (when token is set) | Native full-duplex `/live` WebSocket voice server. Set to `0`/`off` to disable. |
| `KUREK_LIVE_PORT` | HTTP port + 1 (`8791`) | WebSocket port for live voice-to-voice. |
| `KUREK_LIVE_SILENCE_MS` | `550` | End-of-speech pause (ms) before submitting an utterance in live voice mode. |
| `KUREK_LIVE_LOCAL_STT` | `0` | By default live voice uses `engine.stt` (OpenRouter Whisper Large v3 Turbo, with local fallback). Set to `1` to force cached local `faster-whisper` first. |

## Alerts

The app polls for camera alerts over the same connection. See [camera setup](CAMERA.md). Kurek Remote 0.3.2 also supports [optional reminders and events](PROACTIVE.md) with separate authenticated delivery receipts.
