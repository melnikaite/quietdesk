# quietdesk

Unified inbox and task daemon. Collectors pull messages from Slack, Telegram,
Microsoft Graph mail, Gmail (and later Teams) into SQLite; a local LLM
(Qwen, via LocalAI's OpenAI-compatible endpoint) classifies threads into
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
- **English for the code, any language for the content.** Code, comments,
  tests, docs, commit messages and prompt instructions are English. Content
  is not: messages collected from integrations, drafted replies, thread
  titles and summaries stay in whatever language the conversation is in —
  the app is meant to be usable in any language, so nothing in the pipeline
  may translate a user's content into English (see
  `classify/prompts.py`'s language rules). Sample non-English strings inside
  a prompt are content, not instructions: the examples that teach the model
  to preserve a thread's language cannot themselves be English, and are
  deliberately not. UI strings may be localized. Never commit secrets —
  real config/tokens live in `~/.quietdesk/`, only `config.example.yaml`
  (placeholders) is tracked.

## Delegation

The main session is the orchestrator: it plans, reviews, and answers questions.
Delegate implementation to the `worker` agent using these rules:

- **Confirm scope before implementing anything.** If it's ambiguous whether
  the user wants analysis/a plan or actual code changes — or they explicitly
  asked to "look into," "analyze," "think about," or "plan" something —
  default to analysis-only: present findings/a plan and stop. Never let "this
  looks easy" justify skipping that check; easy-looking tasks are exactly the
  ones that slip through unnoticed and burn tokens on unrequested work.
- **Do it yourself (no delegation) only if BOTH hold:** the edit touches 1–2
  files in a precisely known location, AND the current session is not
  pricier to run than the worker. "Pricier" is model tier *and* effort: the
  worker's are pinned in `.claude/agents/worker.md` (full model ID + an
  `effort:` field), the session's model is stated in the system prompt but
  its effort is not. Typical setup: session on Opus 5.5 at `high`, worker
  on Opus 5.5 at `low` — same model, but the session spends more thinking
  per turn over a much larger context, so it is the pricier side and
  anything beyond a precisely-located 1–2 file edit goes to the worker.
  When the comparison is uncertain (pricing and model lineups change),
  delegate rather than guess. The reverse also holds: if the user has
  deliberately switched the main session to a cheaper model than the
  worker's for cost control, don't hand bulk work to the pricier worker
  without saying so — that silently defeats their choice.
- **Send a follow-up task to a live worker (SendMessage):** the next task
  touches the same code the worker just worked on, and no more than a couple
  of minutes have passed.
- **Spawn a new worker:** the topic/subsystem changed, the previous agent
  already completed a large task (its context is bloated), or the tasks are
  independent — in that case spawn several new workers in parallel.
- **Dispatch independent workers in one message, not one at a time.** When a
  batch's Agent calls have no data dependency between them, send them
  together (multiple tool uses in a single message) even if you plan to
  review each one's diff before deciding the next step — reviewing
  sequentially doesn't require launching sequentially. Conflating "I'll
  check this before moving on" with "so I'll launch them one at a time"
  silently serializes work that could run concurrently.

After delegating, always review the resulting diff yourself.

## Verifying changes

- Python: `uv run pytest`, `uv run ruff check .`
- Local LLM must be reachable at the configured endpoint (default
  `http://127.0.0.1:1240/v1`, model `qwen3-vl-8b-instruct`) before running
  anything that touches `classify/`.
