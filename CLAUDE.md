# quietdesk

Unified inbox and task daemon. Collectors pull messages from Slack, Telegram,
Microsoft Graph mail, Gmail (and later Teams) into SQLite; a local LLM
(Gemma, via LocalAI's OpenAI-compatible endpoint) classifies threads into
prioritized tasks; a FastAPI + HTMX web UI runs one Claude Agent SDK session
per task. Full design: [SPEC.md](SPEC.md).

Single user, local-first, macOS primary target but written cross-platform
(Windows/Linux) from day one. No auth on the UI — localhost only; remote
access is via Tailscale, not application-level auth.

## Ground rules

- **Read never has side effects.** Collecting a message must never mark it
  read at the source. Read-state at the source is only changed by an
  explicit user action (a mark-read cursor call), never implicitly.
- **Outbound messages never leave silently.** Every reply, reaction removal,
  or voice message sent to an external channel goes through an explicit
  preview → Send/Cancel step. There is no path from a chat input directly to
  an external channel.
- **The daemon is the only writer into Claude sessions.** My interactive
  turns and the daemon's batch updates both go through one per-session FIFO
  queue (persisted in SQLite, not just in memory) — no "is it busy" heuristic.
- **All runtime state lives in `~/.quietdesk/`** (config, SQLite DB, plugin
  code, media, Telegram/Graph session tokens). The repo itself is stateless;
  reinstalling/rebuilding it must not lose anything.
- **Collectors and outbound senders are plugins** implementing the
  `Collector` / `Sender` protocols in `src/quietdesk/models.py`, loaded
  dynamically with a manifest declaring capabilities (e.g. reaction support:
  `any` / `fixed_set` / `none`). Built-in collectors load through the same
  mechanism as user-added ones.
- **Public repo: English only** in code, comments, docs, UI strings, commit
  messages. Never commit secrets — real config/tokens live in
  `~/.quietdesk/`, only `config.example.yaml` (placeholders) is tracked.

## Delegation

The main session is the orchestrator: it plans, reviews, and answers questions.
Delegate implementation to the `worker` agent using these rules:

- **Do it yourself (no delegation):** editing 1–2 files in a precisely known
  location, answering a question, reading a single file. Spawning an agent
  here is pure overhead.
- **Send a follow-up task to a live worker (SendMessage):** the next task
  touches the same code the worker just worked on, and no more than a couple
  of minutes have passed.
- **Spawn a new worker:** the topic/subsystem changed, the previous agent
  already completed a large task (its context is bloated), or the tasks are
  independent — in that case spawn several new workers in parallel.

After delegating, always review the resulting diff yourself.

## Verifying changes

- Python: `uv run pytest`, `uv run ruff check .`
- Local LLM must be reachable at the configured endpoint (default
  `http://127.0.0.1:1240/v1`, model `gemma-4-e4b-it-qat-q4_0`) before running
  anything that touches `classify/`.
