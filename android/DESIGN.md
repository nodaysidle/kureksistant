# Kurek Remote — Design Direction

Source: the owner's own words plus their active Omarchy theme, **Nodaysidle Miasma**
(`~/.local/state/omarchy/current/theme/colors.toml`). The app feels like the phone end of the
desktop, not a separate product.

## Identity
- A calm, minimal **terminal companion** and hands-free speaker voice assistant for an Omarchy / Hyprland desktop.
- Quiet by default: one focal point per screen (the conversation), everything else defers.
- **No emoji anywhere** in the UI (owner's rule). Use plain text labels and clean vector icons only
  where an icon is clearer than a word (send, mic, mute, speaker, bluetooth, interrupt, settings).
- Live voice is styled and worded as a **hands-free speaker / car voice assistant** ("Voice mode",
  "End voice", "Kurek voice active"), never a phone call.

Dial: ENERGY 1 / RHYTHM 1 / MOTION 1

## Material 3 Dark Tonal Surface System (Nodaysidle Miasma Dark, 0.3.0)
Theme parent: `Theme.Material3.Dark.NoActionBar`. Never use pure `#000000` for primary surfaces;
depth comes from sage-tinted tonal elevation steps and hairline `outlineVariant` borders.

| Role | Hex | Use |
|---|---|---|
| `surface` / `background` | `#111411` | window canvas |
| `surfaceContainerLowest` | `#0C0F0C` | recessed voice meter track |
| `surfaceContainerLow` | `#181C18` | quick preset chips |
| `surfaceContainer` | `#1D221D` | top bar, bottom input bar, Kurek bubbles, home widget |
| `surfaceContainerHigh` | `#252B25` | prompt input field, settings dialog, live voice panel |
| `surfaceContainerHighest` | `#2F362F` | tool call pills, pressed chips, live voice controls |
| `outline` | `#424B42` | focused/elevated borders |
| `outlineVariant` | `#2E352E` | 1dp hairlines and subtle container strokes |
| `onSurface` | `#E3E7E1` | primary text (>12:1 on `#111411`) |
| `onSurfaceVariant` | `#A7B0A5` | secondary text, metadata (>6.5:1 on `#111411`) |
| `primary` | `#88D096` | M3 dark desaturated sage green (online dot, send, active accents) |
| `onPrimary` | `#0B3516` | icon/text on `primary` |
| `primaryContainer` | `#1F4E29` | user message bubbles, active chips, tonal speaker-on state |
| `onPrimaryContainer` | `#C9F0CE` | text/icon on `primaryContainer` |
| `warn` / `warnContainer` | `#E6B86A` / `#3B2D12` | Thinking, Connecting, Busy, Muted, Interrupt control |
| `error` / `errorContainer` / `onErrorContainer` | `#F2B8B5` / `#601410` / `#F9DEDC` | errors, error bubbles, End voice, active dictation |
| `offline` | `#889087` | offline status dot |

Edge-to-edge dark bars use `SystemBarStyle.dark(Color.TRANSPARENT)` for both status and navigation
bars (`windowLightStatusBar=false`, `windowLightNavigationBar=false`, `forceDarkAllowed=false`) so
system icons stay light on dark surfaces. Insets apply `systemBars | displayCutout` to the top bar
and `max(systemBars.bottom, ime.bottom)` to the bottom input bar with zero overlap.

## Typography
- System sans for prose and controls:
  - `TitleMedium`: 20sp medium (`Kurek` header title)
  - `BodyLarge`: 16sp on a ~22sp line (message body, prompt input)
  - `LabelLarge`: 14sp medium (chips, live voice controls, dialog labels)
  - `LabelSmall`: 12sp (status text, compact captions)
- **JetBrains Mono** strictly for technical metadata: workstation host, port/token fields, tool
  names and arguments, message timestamps, and live voice chronometer.
- Sentence case, no all-caps, no emoji anywhere.

## Layout
- **Top bar**: `surfaceContainer` with `Kurek` title, connection status (dot + word + mono host) on
  the left; tonal speaker toggle (`btnSpeaker`) and settings button (`btnSettings`) on the right
  (all `>=48dp`).
- **Preset chip row**: outlined M3 pill chips (`Terminal`, `Check camera`, `System activity`,
  `Projects`, `Screen`, `Voice mode`). `Voice mode` highlights with `warnContainer` while connecting
  and `primaryContainer` while live.
- **Conversation list**: M3 rounded bubbles (20dp corners, 6dp corner on speaker side: bottom-left
  for Kurek, bottom-right for user). Tool calls render inline above replies as `surfaceContainerHighest`
  monospace pills. Stays visible during hands-free voice mode so live transcripts and tool calls
  stream in real time.
- **Live Voice Assistant Panel** (docked above the bottom input bar while `LiveCallService` is
  `CONNECTING` or `LIVE`):
  - `surfaceContainerHigh` 20dp rounded card with phase badge + colored dot (`Connecting`, `Listening`,
    `Thinking`, `Speaking`), mono chronometer, and subtle horizontal voice level bar (`onAudioLevel`).
  - Large hands-free controls sized `>=56dp` (60dp primary row, 56dp full-width Interrupt bar) for
    car-mount glancing and tapping: **Mute / Muted**, **Speaker / Bluetooth / Earpiece** route cycle,
    **End voice** (`errorContainer`), and **Interrupt** (shown during `Thinking` / `Speaking` for
    instant tap barge-in).
- **Bottom input bar**: `surfaceContainer` with `surfaceContainerHigh` pill input field, 48dp Send
  button (`primary`), and 48dp dictation Mic button.
- **Settings dialog**: `MaterialAlertDialogBuilder` with outlined M3 `TextInputLayout` fields for
  Host, Port, Token (password toggle), and `MaterialSwitch` for Speak out loud.
- **Home widget**: 2x1 dark M3 `surfaceContainer` card matching the app palette and voice mode copy.

## Motion
Calm state transitions, ripple feedback, and live level metering only. No bounces, glows, or
decorative animations.
