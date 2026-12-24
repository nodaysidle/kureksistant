<div align="center">
  <img src="desktop/kurek.png" width="128" alt="Kureksistant icon">
  <h1>Kureksistant</h1>
  <p><strong>Voice control for Arch Linux and Hyprland. No GUI. No account. Your keys.</strong></p>
  <p>Middle-click, say what you want, and Kurek acts on your desktop — windows, files, reminders, web search, cameras and small chores.</p>

  <p>
    <a href="https://github.com/nodaysidle/kureksistant/releases/tag/v0.3.1"><img src="https://img.shields.io/badge/release-v0.3.1-4c8c6b?style=flat-square" alt="Release v0.3.1"></a>
    <img src="https://img.shields.io/badge/Linux-Arch%20%2F%20Omarchy%20%2F%20Hyprland-1793D1?style=flat-square&logo=arch-linux&logoColor=white" alt="Arch / Omarchy / Hyprland">
    <img src="https://img.shields.io/badge/telemetry-none-4c8c6b?style=flat-square" alt="No telemetry">
    <img src="https://img.shields.io/badge/license-CC%20BY--NC%204.0-lightgrey?style=flat-square" alt="CC BY-NC 4.0">
  </p>
</div>

<p align="center"><img src="docs/assets/demo.gif" width="900" alt="Kureksistant demo: typed reminder via Super+Shift+K, then voice fullscreen command"></p>

## The film

Kurek introducing himself, in his own words. 33 seconds: one eye, no smile, no captions, no music.

<p align="center"><a href="https://kureksistant.vercel.app/#film"><img src="docs/assets/showcase-poster.png" width="900" alt="Kurek showcase film: the lime AV monogram on a dark ground. Click to watch."></a></p>

> I am Kurek. I run on this machine, not in a cloud. I open your apps. I read your files. I run your shell. I search, when a search will answer, instead of guessing. I do not invent a file path, a source, or a result. I do not say a thing is done when it is only planned. I do not apologize in place of doing it. **Proof. Not promises.**

Watch it on the [showcase site](https://kureksistant.vercel.app/#film), or [download the MP4](docs/assets/kurek_showcase_v2.mp4).

## Try it

- "Make this window fullscreen."
- "Remind me in twenty minutes to stretch."
- "What is the weather tomorrow?"
- "Check the entrance camera." (needs the camera watcher)

Or type instead of speaking: `SUPER + SHIFT + K`, type the command, press Enter.

## Install

Arch-family systems with Hyprland on Wayland. Omarchy is the setup the installer targets.

First install downloads about 150 MB (Playwright's Chromium plus Python wheels). In the fresh-install test on 2026-12-15 that took under a minute on a fast connection; slower networks will take minutes.

```bash
git clone https://github.com/nodaysidle/kureksistant.git
cd kureksistant
./install_linux.sh
# add your keys to .env (created from .env.example)
systemctl --user restart kurek.service   # the installer started it before your keys existed
kurek doctor
```

Then add the Hyprland bindings from [docs/INSTALL.md](docs/INSTALL.md) and reload Hyprland. Middle-click starts listening; a second middle-click stops and sends.

Keys for the default setup: `DEEPSEEK_API_KEY` and `OPENROUTER_API_KEY`. Recommended: `GEMINI_API_KEY` for screen and camera vision. Optional: `DEEPGRAM_API_KEY` for cloud speech-to-text. Kurek holds no x.ai account and there is no `XAI_API_KEY`: the voice is x.ai's Grok voice Altair, served by OpenRouter. Speech recognition and speech output have local fallbacks (faster-whisper, `spd-say`); reasoning always needs your DeepSeek key.

Requirements: PipeWire, `mpv`, `grim`, `wl-clipboard`, `libnotify`, `gcc`, Python 3.10+, a microphone. The installer checks for these.

Verify it works:

```bash
kurek doctor
kurek status
```

## How it works

```text
Middle-click / SUPER+SHIFT+K / kurek CLI / Kurek Remote
  -> listen       voice activity detection with room calibration, or plain text
  -> transcribe   OpenRouter Whisper or Deepgram Nova-2 when a key is set, else local faster-whisper
  -> think        DeepSeek-Flash, with your rules, memory ledger and recent chat
  -> act          29 tool modules in actions/
  -> speak        Grok voice Altair via OpenRouter, then Gemini, then spd-say
```

Kurek runs as a systemd user service. It has no GUI on purpose, and it is built not to cut you off while you are speaking or while a reply plays.

## Kurek Remote: Voice-to-Voice & Dark UI (Android)

Kurek Remote turns your phone into a hands-free voice companion for your Arch workstation over Tailscale — no extra cloud account required.

- **Full-duplex voice-to-voice (`ws://<host>:8791/live`):** tap **Voice mode** (or the home-screen widget) and talk naturally. The daemon runs adaptive VAD with instant barge-in, transcribes through your configured STT (OpenRouter `openai/whisper-large-v3-turbo` by default, with local `faster-whisper` fallback), thinks with DeepSeek-Flash using your full rules, memory ledger, and 28 workstation tools, and streams 24 kHz PCM speech back in Kurek's Grok Altair voice via concurrent TTS prefetch and first-clause flushing.
- **Built for speakers and cars:** playback uses standard assistant/media audio routing (`MODE_NORMAL` + `USAGE_ASSISTANT`) so replies play loud on phone stereo speakers and over car Bluetooth media without triggering a phone-call screen, paired with hardware echo cancellation, noise suppression, AGC, and speaker-echo-resilient barge-in.
- **Material 3 Dark Mode redesign (v0.3.1):** elevated Nodaysidle Miasma dark tonal surfaces, dark edge-to-edge system bars, a docked live voice panel with Connecting/Listening/Thinking/Speaking status, live voice meter, 60dp car-friendly Mute, Route, Interrupt, and End controls, and a matching dark home-screen widget.
- **Hardened & compact APK:** R8-minified 3.3 MB release APK (down 57% from 7.7 MB), Android Keystore AES-256/GCM token encryption, `allowBackup=false`, shared OkHttp connection pool, and off-main-thread audio playback with zero temp files. Setup: [docs/REMOTE.md](docs/REMOTE.md).

## Privacy

| | |
| --- | --- |
| Storage | Local files you control: rules, memory ledger, notes |
| Account | None |
| Telemetry | None |
| Network | Only to providers you choose, with your own keys: DeepSeek, OpenRouter, optionally Deepgram and Gemini; web search falls back to DuckDuckGo / Google News RSS, and intent routing uses OpenRouter decision models unless disabled |
| Keys | Yours, stored in `.env` (mode 600) and `config/api_keys.json`, never sent to us |
| Audio | Only to your chosen speech-to-text provider — or nowhere with local faster-whisper |
| Camera frames | The RTSP watcher detects vehicles locally with onnxruntime on CPU and its frames never leave the machine; an on-demand camera check describes the frame with Gemini Vision if you set a Gemini key, otherwise local YOLO |
| Phone remote | Off by default; loopback only until you set a token and bind mode, then over your Tailscale |

## Memory you control

See [commitments, focus mode and recall](docs/PROACTIVE.md) for the new voice commands and local settings.

Your rules live in a file you write by hand, and Kurek never edits it. What Kurek learns goes to an append-only ledger; a correction supersedes an old entry without deleting it. Kurek proposes rules but never applies one until you copy it in. See [docs/ANTI-DRIFT.md](docs/ANTI-DRIFT.md).

## Known limits

- Arch-family installer only; other distributions are untested.
- Best voice quality needs your own cloud keys. Speech in/out have local fallbacks (faster-whisper, `spd-say`), but reasoning always needs your DeepSeek key — there is no offline brain.
- Camera watcher detects vehicles in a fixed region; it is not a general vision system.
- The Android remote (Kurek Remote 0.3.2) pairs over Tailscale; remote access is off by default. Setup: [docs/REMOTE.md](docs/REMOTE.md).

## Documentation

- [docs/INSTALL.md](docs/INSTALL.md) — installer steps, flags, service unit, troubleshooting
- [docs/SUMMON.md](docs/SUMMON.md) — every way to start Kurek, and the `kurek` CLI
- [docs/FEATURES.md](docs/FEATURES.md) — tool modules, speech timing, memory priority
- [docs/REFERENCE.md](docs/REFERENCE.md) — full `.env` configuration, file paths, security model, stack
- [docs/ANTI-DRIFT.md](docs/ANTI-DRIFT.md) — memory invariants and rule-following evaluation
- [docs/REMOTE.md](docs/REMOTE.md) — Kurek Remote pairing and phone settings
- [docs/CAMERA.md](docs/CAMERA.md) — RTSP camera watcher configuration and behaviour
- [CHANGELOG.md](CHANGELOG.md) — release history

## License

[CC BY-NC 4.0](LICENSE), derived from FatihMakes' JARVIS ("MARK 53"). Kureksistant changes by [NODAYSIDLE](https://github.com/nodaysidle). See [NOTICE](NOTICE).
