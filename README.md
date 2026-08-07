# quietdesk

A quiet desk in a loud inbox: one prioritized, triaged workspace for Slack,
Telegram, and email, with a local model doing the sorting and Claude doing
the work you actually hand it — nothing more, nothing less.

> Single-user, local-first, cross-platform. No accounts, no cloud database,
> no auth screen — it runs on your machine and talks to the services you
> already use.

## Why

Work communication is scattered across Slack, Telegram, and two mailboxes,
and most of it doesn't need a person's full attention right away. quietdesk
collects everything into one place, uses a small local model, via
[LocalAI](https://localai.io), to triage and prioritize it for free, and
only calls in Claude — the expensive, cloud, actually-capable model — for
the messages that need real thought or drafted replies. You decide, per
task, whether Claude gets to see it at all.

## Core principles

- **Read has no side effects.** Collecting a message never marks it read at
  the source. Read state changes only on your explicit action.
- **Nothing leaves silently.** Every reply, reaction, or voice message sent
  outward goes through an explicit preview → Send step. There is no path
  from typing a message to it landing in Slack/Telegram/email without you
  clicking Send.
- **Privacy is a first-class setting, not an afterthought.** Every task has
  a `claude_mode`: `auto` (Claude gets batch updates automatically),
  `on_demand` (Claude sees it only once you write to it — the default), or
  `private` (Claude never sees it — classification, triage, and drafting
  all still work via the local model only). A private task sending
  anything to Claude requires an explicit, one-time confirmation.
- **The local model classifies; Claude works.** Priority, category,
  cross-channel correlation, routing your message to a reply/question/task,
  even a first-pass project match — all local, all free, all instant.
  Claude is reserved for sessions where its judgment is actually worth the
  cost.
- **One conversation, not two windows.** A task's view is a single merged
  timeline: the real messages from Slack/Telegram/email sit as plain rows;
  anything involving Claude is visually indented with a left rule. You
  always know, at a glance, what actually left the machine.

## What it looks like

Two screens, not a dashboard: a full-width triage list (Urgent / Today /
Later, colour-coded, one line per task) and — once you open something — a
single scrolling timeline that reads like a conversation, with Claude's
involvement clearly set apart from the real thread. See [`SPEC.md`](SPEC.md)
for the full design rationale.

<p>
  <img src="docs/screenshots/inbox.jpg" width="49%" alt="Inbox: an urgent/today/later triage list">
  <img src="docs/screenshots/task-view.jpg" width="49%" alt="Task view: a merged timeline with Claude's turns set apart">
</p>

<p>
  <img src="docs/screenshots/settings-add-source.jpg" width="49%" alt="Settings: adding a source by pasting a token">
</p>

## Status

Early and under active development — see [`SPEC.md`](SPEC.md) §13 for the
milestone breakdown. Working end-to-end today: local classification and
priority scoring, cross-channel correlation, the Claude session layer
(privacy-gated, project-aware working directories), the web UI, and an MCP
server so any MCP-capable client (Claude Code, Claude Desktop, or another
vendor's agent) can drive the same tasks. Collectors for Slack, Telegram,
Gmail, Microsoft 365 mail, and Teams are implemented and unit-tested, and the
Settings UI now supports adding sources yourself — paste-token for Slack/
Telegram, Microsoft device-code sign-in for mail/Teams — without editing any
config file by hand.

## Requirements

- macOS, Windows, or Linux; Python ≥ 3.12; [uv](https://docs.astral.sh/uv/)
- A local OpenAI-compatible LLM server for classification/routing — this
  project defaults to [LocalAI](https://localai.io) serving `qwen3-vl-8b-instruct` at
  `http://127.0.0.1:1240/v1`, but anything OpenAI-API-compatible works
- Claude Code / the Claude Agent SDK authenticated on the machine, for the
  per-task Claude sessions
- Per-source credentials for whichever of Slack / Telegram / Gmail /
  Microsoft 365 mail / Teams you want to connect — added from the Settings UI
  itself (see [Adding an integration](#adding-an-integration) below), no
  manual config-file editing required

## Getting started

```sh
git clone git@github.com:melnikaite/quietdesk.git
cd quietdesk
uv sync

cp config.example.yaml ~/.quietdesk/config.yaml   # edit host/port/model as needed
uv run quietdesk                                   # starts the web UI at :8400
```

Everything quietdesk writes at runtime — the SQLite database, session
tokens, downloaded media, per-task Claude session folders — lives under
`~/.quietdesk/`, never inside the repo. Reinstalling or rebuilding the repo
never loses your data.

## Adding an integration

Open the Settings page (the gear icon in the top-right of the Inbox) → **Sources**
→ **Add integration**, pick a kind, and:

- **Slack / Telegram** — paste credentials directly (a bot token, or an API
  id/hash + session path); quietdesk stores them in your local database, never
  in the repo.
- **Microsoft mail / Teams** — connect via Microsoft's device-code sign-in: you
  get a short code and a link, approve it in your browser, quietdesk polls
  until it's authorized and finishes wiring the source up — no client secret
  ever touches the UI.

Don't see the source you need? Type what you want under **Request new
integration** (e.g. "a collector for Discord DMs using discord.py") and a real
Claude Code session writes a new collector plugin for it, live, from inside
the app — watch it work from the Inbox, under the task it creates for itself.
See [`SPEC.md`](SPEC.md) §12 for how the plugin loader and this flow fit
together.

## Adding a UI locale

The web UI's chrome (buttons, labels, toasts, tab names — never the messages,
tasks, or replies it displays, which always stay in whatever language they
were collected/drafted in) is localizable. English (`en`) is the only locale
shipped today; adding another one is a catalogue drop + a registry entry:

1. Copy `static/locales/en.json` to `static/locales/xx.json` and translate
   every value, keeping the exact same nested key structure.
2. Add `{"code": "xx", "name": "Native name"}` to `static/locales/registry.json`
   — this is the single source of truth for both the Settings page's locale
   picker and the backend's `PATCH /api/config` validation.
3. Run `uv run pytest tests/test_locales.py` — it fails loudly on any missing
   or stray key, so a half-translated locale can't ship silently.

## Development

```sh
uv run pytest        # test suite
uv run ruff check .  # lint
```

See [`CLAUDE.md`](CLAUDE.md) for the ground rules this codebase is built
around, and [`CONTRIBUTING.md`](CONTRIBUTING.md) before opening a PR.

## Privacy & security

quietdesk never sends anything to a third-party service unless you've
configured that source (your Slack, your Telegram account, your mail) and
explicitly triggered the send. Credentials live only in your local database
under `~/.quietdesk/`, never in the repo or in version control. See
[`SECURITY.md`](SECURITY.md) to report a vulnerability.

## License

[MIT](LICENSE)
