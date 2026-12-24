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

## Settings

Copy `config/proactive.toml.example` to `~/.config/kurek/proactive.toml` and restart the service after changes. Without this file, local reminders are on, phone event delivery is off and semantic recall is available if a model is installed. Environment overrides are `KUREK_PROACTIVE`, `KUREK_PHONE_EVENTS` and `KUREK_SEMANTIC` with values 1 or 0. Additional denials in `remote_deny` combine with `KUREK_REMOTE_DENY`. They can restrict a tool or a named action. Existing remote execution and confirmation checks still apply.

Kurek Remote 0.3.2 uses the existing Android alert service and the authenticated Tailscale connection. Set `phone_events = true` to deliver queued reminders, deferred results and resource alerts. Phone delivery can include earlier queued events. A phone delivery receipt is independent of speech. An explicit acknowledgement dismisses the event across channels. The phone must allow notifications.

The SQLite file `$XDG_STATE_HOME/kurek/commitments.db` holds pending watches, notification text, focus state and a 90-day activity journal. Delivered events expire after 30 days. Pending watches survive restarts and fresh starts. The journal stores operation names and statuses without commands, tool payloads or file contents. A repeated failure alert counts failures of the same tool and operation in the same project within one hour. It does not diagnose the cause.

## Recall and reflection

The optional local encoder expects a BGE-small-en-v1.5 ONNX model and its tokenizer in `$XDG_DATA_HOME/kurek/models/bge-small-en-v1.5/{model.onnx,tokenizer.json}` or `KUREK_EMBED_DIR`. The tested source is BAAI/bge-small-en-v1.5 revision `5c38ec7c405ec4b44b94cc5a9bb96e735b38267a`, with ONNX Runtime dynamic QInt8 quantization. No downloads occur at startup. FTS remains available without the model. The background indexer uses local CPU only and stores derived vectors alongside the existing daily text index. The first 256 tokens of each turn drive similarity. As before, selected recall excerpts enter the assistant's cloud reasoning prompt.

Learned facts can carry a project, expiry and importance. A correction supersedes the older row. Forgetting keeps the append-only audit and source Markdown. A normalized text filter suppresses matching retired values in ordinary recall, history, reference context and proposals. It can miss paraphrases or hide unrelated mentions of the same phrase. It does not erase source files, other tools' data or earlier proposals. Fresh start only clears the rolling chat.

Daily reflection now sends the whole eligible daily log to the configured model in batches of up to 12,000 characters, increasing provider usage on long days. Private progress files in the dreams directory allow a failed extraction to resume. Proposals still require supporting user quotes and manual approval. Existing completed journals remain unchanged.

## Execution evidence

The default claim guard checks explicit English action claims before playback. It is intentionally narrow. Set `KUREK_CLAIM_GATE=observe` to record without correcting, or `off` to disable. Tools that still return plain text use compatibility classification. Only explicit machine evidence sets the verified flag. A successful command exit alone does not establish an external effect such as message delivery.
