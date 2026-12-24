# Commitments, attention and recall

Use the microphone, Super (Cmd) + Shift + K or Kurek Remote. All three send prompts to the same daemon.

| Try saying | What to expect |
|---|---|
| “When I return to kurekizmo, remind me to test Bluetooth.” | A one-time reminder when the repository name appears in the active Hyprland window title. If already there, leave and return. |
| “When process 1234 ends, remind me to check the APK.” | A watch tied to the PID and its start time. A process disappearing proves only that it ended. |
| “What commitments are pending?” | A list of pending watches and their IDs. |
| “Cancel commitment 3.” | Cancels that pending watch. |
| “Focus mode.” / “Resume notifications.” | Pause or resume normal queue delivery. Resource alerts and separate camera and OS notifications can still arrive. |
| “What did Kurek run yesterday?” | Ask for the commitments journal for that date. It groups operations by project, tool, outcome and verification status. |
| “Why did you notify me?” | Ask for recent events and their sources. |
| “Snooze event 6 for 15 minutes.” | Reschedule that event on the speech and phone queues. |

The commitments tool accepts a local ISO time, a known repository name or a PID. A watch can issue a notification only. It cannot run commands. The existing OS reminder tool remains available. The project hint comes from title matching and can be missing or wrong. Window titles are never written to the journal. Ordinary speech waits while Kurek is busy, while focus mode is on and during recognized fullscreen or media use. Use focus mode for calls and quiet periods.

## Project memory and return reminders

Ask by voice or Super+Shift+K. Project names refer to Git repositories directly under `~/dev/nodaysidle`. A named project takes precedence over a foreground window. Ambiguous window titles do not select a project.

| Example | What Kurek can do |
|---|---|
| “Remember the storage decision for kurekizmo. We chose SQLite because the assistant must work offline.” | Ask for confirmation and store the choice and its rationale under one topic. |
| “Why did we choose SQLite for kurekizmo?” | Retrieve the rationale and identify later corrections. |
| “What changed in kurekizmo last month?” | Review dated project records. This timeline covers memory revisions, not the full Git log. |
| “Remember my next step for kurekizmo is to test headset switching.” | Ask before recording an open step. |
| “Pause the headset step in kurekizmo.” / “Mark it done.” | Confirm a revision under the same topic. Paused and completed steps stay silent. |
| “Where did we leave off in kurekizmo?” | Combine current records, local Git status and last commit, pending project reminders and recent tool outcomes while the project was in focus. |

Use `manage_memory(action=remember, project=..., category=decision|next_step, key=..., value=..., reason=...)`. Decisions require a reason. The key identifies a topic within one project. Use the same key for corrections. A next step has `state=open|paused|done` and can change state without repeating the value. Expiry is optional. Writes with a project go through the existing yes/no gate. A stale confirmation fails if the entry changed before acceptance. Kurek does not infer a task from a dirty tree, a commit, or an idle period.

Use `manage_memory(action=recall, project=..., view=project|timeline)`. Filter by key, keywords or inclusive local dates `since` and `until`. Up to 12 records are returned, with a count of additional matches. Active steps come first in the current view. Timeline results link earlier and later versions. Withdrawing or expiring the current entry hides its chain from recall. The underlying ledger is append-only. Existing flat entries stay readable. The project view checks local Git refs without fetching. Activity is attributed by window focus and may be unrelated to the repository.

To opt in to speech, enable `project_returns = true` in the same settings file or set `KUREK_PROJECT_RETURNS=1`. The default is off. On first sustained focus or after about 30 minutes away, Kurek waits at least 20 seconds and checks for a confirmed open step. He can speak the newest one and a local ahead count once per project per day from 08:00 to 21:00 local time. Busy, focus, live-call, pending-confirmation, fullscreen and recognized media sessions skip the opportunity. No speech is queued for later or sent to the phone. The visits table stores project names and times, never raw window titles.

## Silent nightly brief

Set `nightly_brief = true` in `proactive.toml` with reminders enabled, or set `KUREK_NIGHTLY_BRIEF=1`. The default is off. Ask “What was in the last nightly brief?” by voice or Super+Shift+K. The `nightly` filter of `workstation_radar` reads the saved report with its check time. Asking for a fresh scan uses the ordinary radar.

Kurek checks once a minute for a 04:00 local slot. It defers starting while in focus mode, recording, handling a turn, speaking or connected to a live voice call. After a restart it catches up on the latest due slot and counts intervening missed days after the first report. It stores one summary of up to 600 characters per slot in the `briefs` table in `commitments.db` and keeps the last 30 calendar days. There is no automatic speech, phone alert or model call.

The job checks direct Git repos in `~/dev` and `~/dev/nodaysidle`, skipping symlinks. Ahead and behind refer to locally stored upstream refs, which can be stale. Missing upstream comparisons are unknown. Failed Git checks and repos with local clean or process filters count as unavailable. Git status ignores changes inside submodule worktrees. It never fetches, commits or pushes.

The report includes CPU usage and temperature when available, RAM usage, free root disk space, failed system and user units, and a count of visible journal errors over 24 hours capped at 100+. It requests only the priority field from the journal. Missing checks are reported as unknown. The job cannot execute user-supplied commands, start builds or perform cleanup.

## Settings

Create `~/.config/kurek/proactive.toml` from the [example](../config/proactive.toml.example) or edit your existing file. Set the options you want to `true`, then run `systemctl --user restart kurek.service`. Environment values of `1` or `0` override the file.

| Setting | Default | Environment override |
|---|---|---|
| `enabled` | On, starts the reminder dispatcher | `KUREK_PROACTIVE` |
| `project_returns` | Off, requires the dispatcher | `KUREK_PROJECT_RETURNS` |
| `nightly_brief` | Off, requires the dispatcher | `KUREK_NIGHTLY_BRIEF` |
| `phone_events` | Off, requires remote pairing and the dispatcher | `KUREK_PHONE_EVENTS` |
| `semantic` | On when the local model is installed | `KUREK_SEMANTIC` |

Use `remote_deny` to restrict a tool or named action. These restrictions combine with `KUREK_REMOTE_DENY`. Existing remote execution and confirmation checks still apply.

Kurek Remote 0.3.2 uses the existing Android alert service and the authenticated Tailscale connection. Set `phone_events = true` to deliver queued reminders, deferred results and resource alerts. Phone delivery can include earlier queued events. A phone delivery receipt is independent of speech. An explicit acknowledgement dismisses the event across channels. The phone must allow notifications.

The SQLite file `$XDG_STATE_HOME/kurek/commitments.db` holds pending watches, notification text, focus state and a 90-day activity journal. Delivered events expire after 30 days. Pending watches survive restarts and fresh starts. The journal stores operation names and statuses without commands, tool payloads or file contents. A repeated failure alert counts failures of the same tool and operation in the same project within one hour. It does not diagnose the cause.

## Recall and reflection

The optional local encoder expects a BGE-small-en-v1.5 ONNX model and its tokenizer in `$XDG_DATA_HOME/kurek/models/bge-small-en-v1.5/{model.onnx,tokenizer.json}` or `KUREK_EMBED_DIR`. The tested source is BAAI/bge-small-en-v1.5 revision `5c38ec7c405ec4b44b94cc5a9bb96e735b38267a`, with ONNX Runtime dynamic QInt8 quantization. No downloads occur at startup. FTS remains available without the model. The background indexer uses local CPU only and stores derived vectors alongside the existing daily text index. The first 256 tokens of each turn drive similarity. As before, selected recall excerpts enter the assistant's cloud reasoning prompt.

Learned facts can carry a project, expiry and importance. A correction supersedes the older row. Forgetting keeps the append-only audit and source Markdown. A normalized text filter suppresses matching retired values in ordinary recall, history, reference context and proposals. It can miss paraphrases or hide unrelated mentions of the same phrase. It does not erase source files, other tools' data or earlier proposals. Fresh start only clears the rolling chat.

Daily reflection now sends the whole eligible daily log to the configured model in batches of up to 12,000 characters, increasing provider usage on long days. Private progress files in the dreams directory allow a failed extraction to resume. Proposals still require supporting user quotes and manual approval. Existing completed journals remain unchanged.

## Execution evidence

The default claim guard checks explicit English action claims before playback. It is intentionally narrow. Set `KUREK_CLAIM_GATE=observe` to record without correcting, or `off` to disable. Tools that still return plain text use compatibility classification. Only explicit machine evidence sets the verified flag. A successful command exit alone does not establish an external effect such as message delivery.
