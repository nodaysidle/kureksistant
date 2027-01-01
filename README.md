<div align="center">
  <img src="desktop/kurek.png" width="88" alt="">
  <h1>Kureksistant</h1>
  <p><strong>A voice assistant for Arch Linux and Hyprland that remembers where you left off.</strong></p>
  <p>Middle-click to talk · <kbd>Super</kbd> + <kbd>Shift</kbd> + <kbd>K</kbd> to type · <a href="docs/REMOTE.md">Android over Tailscale</a></p>
  <p><a href="#install">Install</a> · <a href="https://github.com/nodaysidle/kureksistant/releases/latest">Downloads</a> · <a href="CHANGELOG.md">Release notes</a> · <a href="https://kureksistant.vercel.app/#film">Watch the 33-second film</a></p>
</div>

<p align="center"><img src="docs/assets/demo.gif" width="800" alt="Kurek takes a typed reminder, then makes a window fullscreen by voice."></p>

## Try it

> “Where did we leave off in Atlas?”

Kurek brings together the last local commit, changes in your working tree, decisions you confirmed and next steps you left open. Ask **“Why did we choose SQLite?”** to hear the reason behind a decision.

| Say or type | What happens |
|---|---|
| “Make this window fullscreen.” | Kurek acts on the focused Hyprland window. |
| “When I return to Atlas, remind me to test Bluetooth.” | A one-time reminder survives restarts. |
| “Focus mode.” | Routine notifications wait until you say “Resume notifications.” |
| “What did the nightly check find?” | With the check enabled, Kurek reads the saved Git and system health report. |

Use your own repo name in place of Atlas. [Project memory](docs/PROACTIVE.md#project-memory-and-return-reminders) recognizes Git repos directly under `~/dev/nodaysidle`.

## Install

Kurek runs as a headless systemd user service. The installer targets Arch with Hyprland, including Omarchy.

```bash
git clone https://github.com/nodaysidle/kureksistant.git
cd kureksistant
./install_linux.sh
```

1. Add `DEEPSEEK_API_KEY` and `OPENROUTER_API_KEY` to the generated `.env`.
2. Run `systemctl --user restart kurek.service`, then `kurek doctor`.
3. Add the [Hyprland bindings](docs/INSTALL.md#hyprland-bindings) and reload Hyprland. Middle-click once to listen and again to send.

**Upgrading?** Local reminders are on by default. Spoken project returns, the silent 04:00 report and phone notifications are [separate opt-ins](docs/PROACTIVE.md#settings).

## What stays on your machine?

You control the rules and local memory ledger. Corrections preserve history. Forgetting hides entries from ordinary recall and keeps the audit record. DeepSeek receives prompts and selected context. Cloud speech providers process audio when configured. Remote access starts disabled.

[29 tools](docs/FEATURES.md) · [Voice and keyboard](docs/SUMMON.md) · [Memory and rules](docs/ANTI-DRIFT.md) · [Camera](docs/CAMERA.md) · [Settings and security](docs/REFERENCE.md) · [Troubleshooting](docs/INSTALL.md#troubleshooting)

---

Source available, [CC BY-NC 4.0](LICENSE) · Derived from FatihMakes’ JARVIS (“MARK 53”) · Kureksistant by [NODAYSIDLE](https://github.com/nodaysidle) · [Attribution](NOTICE)
