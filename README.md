<div align="center">
  <img src="desktop/kurek.png" width="128" alt="Kureksistant icon">
  <h1>Kureksistant</h1>
  <p><strong>Voice control for Arch Linux and Hyprland. No GUI. No account. Your keys.</strong></p>
  <p>Middle-click, say what you want, and Kurek acts on your desktop — windows, files, reminders, web search, cameras and small chores.</p>

  <p>
    <a href="https://github.com/nodaysidle/kureksistant/releases/tag/v0.2.6"><img src="https://img.shields.io/badge/release-v0.2.6-4c8c6b?style=flat-square" alt="Release v0.2.6"></a>
    <img src="https://img.shields.io/badge/Linux-Arch%20%2F%20Omarchy%20%2F%20Hyprland-1793D1?style=flat-square&logo=arch-linux&logoColor=white" alt="Arch / Omarchy / Hyprland">
    <img src="https://img.shields.io/badge/Android-Kurek%20Remote%200.2.6-3DDC84?style=flat-square&logo=android&logoColor=white" alt="Kurek Remote 0.2.6">
    <img src="https://img.shields.io/badge/telemetry-none-4c8c6b?style=flat-square" alt="No telemetry">
    <img src="https://img.shields.io/badge/license-CC%20BY--NC%204.0-lightgrey?style=flat-square" alt="CC BY-NC 4.0">
  </p>
</div>

<!-- DEMO REQUIRED BEFORE PUBLISHING: replace this comment with a 12–30 second GIF/video.
     Shot list: middle-click -> "Make this window fullscreen" -> window obeys;
     "Check the entrance camera" -> spoken answer; "Remind me in twenty minutes to stretch" -> confirmation.
     No narration, no cuts that hide latency. -->

## Try saying

- "Make this window fullscreen."
- "Turn the volume up."
- "What is the weather tomorrow?"
- "Remind me in twenty minutes to stretch."
- "Search the web for the latest Python release."
- "Find the budget spreadsheet in my Documents folder."
- "Show the git status of my projects."
- "Check the entrance camera." (needs the camera watcher)

## Install

Arch-family systems with Hyprland on Wayland. Omarchy is the setup the installer targets.

```bash
git clone https://github.com/nodaysidle/kureksistant.git
cd kureksistant
./install_linux.sh
# add your keys to .env (created from .env.example)
kurek doctor
```

Then add the Hyprland bindings from [docs/INSTALL.md](docs/INSTALL.md) and reload Hyprland. Middle-click starts listening; a second middle-click stops and sends. `SUPER + SHIFT + K` opens a typed prompt for names the microphone gets wrong.

Requirements: PipeWire, `mpv`, `grim`, `wl-clipboard`, `libnotify`, `gcc`, Python 3.10+, a microphone. The installer checks for these.

Keys for the default setup: `DEEPSEEK_API_KEY` and `XAI_API_KEY`. Recommended: `GEMINI_API_KEY` for screen and camera vision. Optional: `DEEPGRAM_API_KEY`, `OPENROUTER_API_KEY`. Without cloud keys, speech recognition runs locally and speech output falls back to `spd-say`.

## How it works

```text
Middle-click / SUPER+SHIFT+K / kurek CLI / Kurek Remote
  -> listen       voice activity detection with room calibration, or plain text
  -> transcribe   OpenRouter Whisper or Deepgram Nova-2 when a key is set, else local faster-whisper
  -> think        DeepSeek-Flash, with your rules, memory ledger and recent chat
  -> act          28 tool modules in actions/
  -> speak        xAI Grok voice Sol, then OpenRouter, then Gemini, then spd-say
```

Kurek runs as a systemd user service. It has no GUI on purpose, and it is built not to cut you off while you are speaking or while a reply plays.

## Privacy

No account. No telemetry. Your keys, your providers.

| Data | Leaves your machine? |
|---|---|
| Audio | Only to your chosen speech-to-text provider — or nowhere with local faster-whisper |
| Prompts and context | To DeepSeek, using your own key |
| Spoken replies | Text goes to your chosen voice provider; `spd-say` stays local |
| Rules, memory ledger, notes | No — local files you control |
| Camera frames | No — RTSP watcher detects vehicles locally with onnxruntime on CPU |
| Phone remote | Off by default; loopback only until you set a token and bind mode, then over your Tailscale |

## Memory you control

Your rules live in a file you write by hand, and Kurek never edits it. What Kurek learns goes to an append-only ledger; a correction supersedes an old entry without deleting it. Kurek proposes rules but never applies one until you copy it in. See [docs/ANTI-DRIFT.md](docs/ANTI-DRIFT.md).

## Phone remote and camera watcher

Kurek Remote (Android) sends prompts to the daemon over Tailscale. Remote access is off by default. Setup: [docs/REMOTE.md](docs/REMOTE.md).

The opt-in camera watcher reads a local RTSP camera, detects vehicles in a region you set, and alerts once when one arrives. Setup: [docs/CAMERA.md](docs/CAMERA.md).

## Documentation

- [docs/INSTALL.md](docs/INSTALL.md) — installer steps, flags, service unit, troubleshooting
- [docs/SUMMON.md](docs/SUMMON.md) — every way to start Kurek, and the `kurek` CLI
- [docs/FEATURES.md](docs/FEATURES.md) — tool modules, speech timing, memory priority
- [docs/REFERENCE.md](docs/REFERENCE.md) — full `.env` configuration, file paths, security model, stack
- [docs/ANTI-DRIFT.md](docs/ANTI-DRIFT.md) — memory invariants and rule-following evaluation
- [docs/GLOSSARY.md](docs/GLOSSARY.md) — canonical names for every memory store
- [docs/REMOTE.md](docs/REMOTE.md) — Kurek Remote pairing, phone settings, live voice
- [docs/CAMERA.md](docs/CAMERA.md) — RTSP camera watcher configuration and behaviour
- [.github/SECURITY.md](.github/SECURITY.md) — security policy and vulnerability reporting
- [CHANGELOG.md](CHANGELOG.md) — release history

## Known limits

- Arch-family installer only; other distributions are untested.
- Best voice quality needs your own cloud keys; fully local mode is functional, not pretty.
- Camera watcher detects vehicles in a fixed region; it is not a general vision system.

## License

[CC BY-NC 4.0](LICENSE) (`SPDX-License-Identifier: CC-BY-NC-4.0`), derived from FatihMakes' JARVIS ("MARK 53"). Kureksistant changes by [NODAYSIDLE](https://github.com/nodaysidle). See [NOTICE](NOTICE).
