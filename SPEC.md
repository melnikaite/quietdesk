# SPEC.md — quietdesk (unified inbox / task daemon)

Version 2.0 (superseding v1.0; incorporates the design review and follow-up
decisions from July 2026). Target platform: cross-platform (macOS primary
dev/runtime, Windows/Linux supported), single user, local-first.

## 1. Goal

A single entry point for work communications: a daemon collects messages
from Slack, Telegram, Microsoft Graph mail, Gmail (Teams later), a local LLM
(via an OpenAI-compatible endpoint) classifies and groups them into
prioritized tasks, and a custom web UI on top of the Claude Agent SDK runs a
dedicated Claude session per task with full thread context.

Core principles:
- **Read has no side effects.** Collecting messages never marks them read at
  the source.
- **The daemon is the only writer into Claude sessions.** Every turn — mine
  or the daemon's batch update — goes through one persisted per-session FIFO
  queue. No "is it busy" heuristic, ever.
- **Outbound only on explicit command**, always through a preview step.
  Nothing is ever sent to an external channel directly from a chat input.
- **Classification is local and cheap**; Claude is reserved for actually
  working the task.
- **All runtime state lives outside the repo**, in `~/.quietdesk/`. The
  packaged app is stateless; reinstalling it loses nothing.

## 2. Components

```
┌─────────────┐   ┌──────────────┐   ┌───────────────────┐
│ Collectors  │──▶│ SQLite       │──▶│ Classifier +       │
│ (plugins)   │   │ threads,     │   │ Router (local model│
│ Slack/TG/   │   │ messages,    │   │ via LocalAI,       │
│ Mail(x2)/   │   │ tasks,       │   │ OpenAI-compatible) │
│ Teams (v2)  │   │ reactions    │   └───────────────────┘
└─────────────┘   └──────┬───────┘
                         │
              ┌──────────▼──────────┐      ┌──────────────────┐
              │ Daemon (FastAPI)    │◀────▶│ AgentBridge       │
              │ + MCP server        │      │ (claude-agent-sdk)│
              │ + per-session queue │      │ own `turns` table  │
              └──────────┬──────────┘      └──────────────────┘
                         │ SSE/HTMX
              ┌──────────▼──────────┐
              │ Web UI              │
              │ sidebar + mirror +  │
              │ chat + voice + prefs│
              └─────────────────────┘
```

The daemon and UI are one FastAPI application. The MCP server is a separate
interface so any MCP-capable client (Claude Desktop, Claude Code, or a
different vendor's assistant entirely) can use the same tools as an escape
hatch — see §12.

## 3. Collectors

All collectors implement the `Collector` protocol (`src/quietdesk/models.py`)
and ship as **plugins** loaded dynamically from `~/.quietdesk/plugins/` with
a manifest declaring a protocol version and capabilities (reaction support,
voice attachments, read-cursor support, etc). Built-in collectors load
through the exact same mechanism as user-added ones, so the loader path is
always exercised by tests.

| Source | Mechanism | Read-state | Deep link | Reactions |
|---|---|---|---|---|
| Slack | own Slack app, user token scopes, `conversations.history` polling | API reads don't mark read | `chat.getPermalink` | any + custom `:name:` |
| Telegram | Telethon (userbot) | receiving doesn't ack read | `t.me/c/…` | fixed set (chat-dependent) |
| Mail (Gmail) | IMAP, `BODY.PEEK[]` | `\Seen` untouched | `message://<Message-ID>` (macOS) or in-app viewer | none |
| Mail (Microsoft) | Graph API (`Mail.Read`, device code flow) | Graph read is separate from mailbox read state | in-app viewer / OWA deep link | none |
| Teams (v2) | Graph API, `/chats/{id}/messages` | separate from read state | web deep link | fixed Graph set |

Notes:
- `[!]` Slack: use a dedicated Slack app with user scopes, not a scraped
  personal token — verify workspace policy before shipping the collector.
- `[!]` Teams: `ChannelMessage.Read.All` may need tenant admin consent;
  `Mail.Read`/`Mail.Send` on the same Azure app registration typically do
  not. Teams is v2 and non-blocking.
- Slack messages posted outside a thread (`thread_ts` absent) are segmented
  into pseudo-threads by a time gap (default: 30–60 min of channel silence
  starts a new segment). This is a heuristic — `merge_tasks`/`split_task`
  exist precisely to correct it.
- **Reaction and edit visibility**: reactions and message edits arrive as
  *changes to already-collected messages*, not new messages. Every collector
  must re-poll a rolling window (24–48h) of recent messages, not just fetch
  strictly-new ones, or reactions/edits are silently missed.
- **Voice attachments**: any collector that sees a voice/audio attachment
  downloads it to `~/.quietdesk/media/` and registers it; transcription
  happens centrally (§9), not per-collector.
- **Per-source identity** (`manifest.identity`, an optional capability like
  `read_cursor`): Slack/Telegram/Graph mail/Teams implement `whoami()`
  (`auth.test`/`get_me()`/`/me`) so each message can carry two
  deterministic, collector-computed signals — `mentions_me`
  (`direct`/`cc`/`none`) and `from_me` — never inferred by the LLM from raw
  mention syntax (see §7.3's addressing context). `main._poll_once` resolves
  `whoami()` once per source and persists the result to
  `sources.identity_json` (a 7-day safety-net TTL against display-name
  drift, not a sign identity is expected to change on its own) rather than
  re-resolving it on every ~60s poll iteration; `storage.invalidate_source_identity`
  clears the cache for whenever a credential-rotation flow invalidates it.
  The resolved identity surfaces in Settings as "Connected as `<name>`" —
  the only way a user can actually confirm `whoami()` resolved to the right
  account, since a wrong identity silently breaks mention detection with no
  other visible symptom.
- **Fallback ladder** when there's no usable API (or as a resilience layer):
  1. Official API (default).
  2. macOS Accessibility API (`AXUIElement`) — reads the app's text tree
     directly, no LLM needed. macOS-only; ships as a platform-specific
     plugin.
  3. The local model's vision capability on a screenshot of the relevant region, when the
     accessibility tree is opaque (common in some Electron apps).
  4. Playwright against a persisted browser profile — cross-platform,
     deterministic DOM scraping, used for Teams Web if Graph consent stalls.
  Selected per source in the Settings UI, not hardcoded.

## 4. Pipeline: classification, routing, tasks

1. Collectors write raw messages to SQLite (`messages`), linked into
   `threads` by channel/chat/mail thread headers.
2. The classifier sends new/updated threads to the local model (LocalAI, OpenAI-compatible,
   `http://127.0.0.1:1240/v1`, model `qwen3-vl-8b-instruct`) for
   **structured JSON output**. `llm.base_url` is not required to be local —
   any OpenAI-compatible endpoint works (a hosted inference provider, a
   teammate's shared LocalAI instance, etc). An authenticated remote
   endpoint needs `llm.api_key` (optional, `SecretStr`, sent as
   `Authorization: Bearer <key>` when set, omitted entirely for an
   unauthenticated local server) — set via the `QUIETDESK_LLM__API_KEY`
   environment variable, **never** written into `config.yaml`/
   `config.example.yaml`, so it can't end up committed. The same client
   (and therefore the same `base_url`/`api_key`) backs both classification/
   routing and Whisper STT (§9) — they're the same LocalAI instance by
   convention. TTS (`voice.tts_base_url`, xtts) is a separate process/port
   and gets its own optional `voice.tts_api_key` for the same reason.
   - `title` (short, human-readable; regenerated on reclassification unless
     manually renamed — manual rename is sticky)
   - `urgency` (1–3), `importance` (1–3)
   - `clients_affected: list[str]`
   - `environment: demo | prod | unknown`
   - `category`: question / incident / fyi / action_required / spam
3. Client→environment mapping is a static `clients.yaml` given to the local
   model as context.
4. **Context budget**: the model's local context window is confirmed at
   32768 tokens (`~/.localai/models/qwen3-vl-8b-instruct.yaml`) — down from
   131072 on the previous model, so the margin is tighter but still ample.
   Default classification budget is **~10–15k characters** (configurable) —
   head+tail truncation (thread subject/first messages + most recent
   messages) is a *fallback* for outsized threads, not the default path,
   because a small quantized model's attention quality degrades well before
   its context limit is hit. Measured against the live server, the realistic
   worst case (a 200-message thread truncated to the 12000-character budget,
   plus a 40-client clients.yaml and 30 few-shot examples) comes to 6433
   tokens in English / 7805 tokens in Cyrillic — ~20–24% of the 32768-token
   window — so head+tail truncation stays a fallback, not something the
   default path needs to lean on. A rolling per-thread `summary`
   (regenerated incrementally as new messages arrive) is maintained for long
   threads and fed alongside the recent tail.
   Stream B benchmarks actual classification stability at 2.5k/10k/30k
   character budgets before the default is locked in.
5. **Grouping (MVP): one thread = one task.** Automatic cross-channel thread
   deduplication is deferred — a small local model merging threads
   silently is a worse failure mode than a slightly noisier task list.
   `task_threads` (m:n) exists in the schema for manual `merge_tasks` /
   `split_task` and for future automatic grouping.
6. Priority = `f(urgency, importance, environment)`; a prod incident always
   outranks everything else. Automatic priority changes only ever raise the
   priority; once a priority is set manually (`priority_source=manual`),
   automatic reclassification never lowers or overrides it.
7. **Reclassification** re-runs on new messages in a thread. Reactions are a
   reclassification trigger too — e.g. a 👍 on my last reply is treated as a
   possible confirmation signal, surfaced as a suggestion ("mark done?") in
   the UI, never an automatic status change.
8. `[!]` The local model's JSON is sometimes invalid — mandatory repair loop (retry
   with the validation error included, up to 2 attempts), falling back to
   `category=unknown, urgency=2` (a safe middle, not a silent drop) with a
   counted failure metric.
9. **Cross-channel correlation.** The same topic often arrives through more
   than one source — an email adds me as a PR reviewer while a Slack
   message separately links the same PR; a Slack thread is ongoing and
   someone DMs a permalink to it asking for a reply. Two distinct
   mechanisms, both *suggestion-only* — this never automatically merges
   tasks, matching point 5's "1 thread = 1 task" decision:
   - **External refs** (`quietdesk.tasks.refs.extract_external_refs`): a
     deterministic regex sweep (no LLM) over message text for a GitHub/
     GitLab PR or issue URL, a Jira ticket key, or a Zoom/Meet link,
     recorded per-thread in `thread_refs`. Confidence is inherently fuzzy
     (two people could mention the same PR for unrelated reasons), so a
     match only ever produces a suggestion.
   - **Self-thread links** (`resolve_self_links`): a message contains a
     Slack/Telegram deep link that resolves — by inverting the exact
     permalink/external_id construction each collector uses — to a thread
     already ingested from the same account. This is the one
     high-confidence case: it's certainly the same conversation, not a
     maybe.
   - `quietdesk.service.list_related_tasks(task_id)` surfaces open tasks
     sharing a ref as a suggestion in the UI (a "Related tasks" banner with
     Merge/Not-related actions) and via the `list_related_tasks` MCP tool;
     `dismiss_related_suggestion` records a reviewed-and-rejected pair
     (logged like any other correction) so it stops being suggested.
     Merging is the existing manual `merge_tasks` — nothing here bypasses
     that or merges silently.

SQLite schema (see `storage.py` for the authoritative version): `sources`,
`threads`, `messages`, `reactions`, `thread_refs` (cross-channel
correlation, point 9 above), `tasks`, `task_threads` (m:n), `sessions`
(task_id ↔ Claude session_id), `turns` (canonical chat history — see §7),
`turn_queue` (persisted per-session FIFO), `outbox`, `contacts`,
`prompt_components`, `corrections`, `meta`.

## 5. Input routing (chat vs. reply vs. quick question)

One chat input per task, but three distinct destinations, decided by a
local-model-based **router**, itself just another classification call:

1. **`agent_task`** (default when the router is unsure): a turn in the
   task's Claude session. Anything requiring multi-step reasoning, tools,
   or file access always lands here.
2. **`reply`**: the local model drafts a reply in the thread's voice → an outbox
   preview card (destination, editable text, Send/Cancel). Nothing is sent
   without an explicit click — this holds even when the request came in as
   a voice message (§9) or a slash command.
3. **`local_query`**: a question about the wrapper's own data — thread
   summary, who said what, expected actions, why a priority was set,
   translation, filtered task lists, a short draft. Answered instantly by
   the local model from SQLite content, rendered visually distinct from a Claude turn,
   and never added to the Claude session's context.

Explicit override prefixes: `/g` forces `local_query`, `/r` forces `reply`.
Every response carries a small route chip and a "wrong route" control that
re-sends the same text through the correct path; each correction is logged
to `corrections` and feeds the router's few-shot examples (§6).

## 6. Self-learning

- **Corrections table**: every manual override — priority change, category
  change, merge/split, wrong-route re-send — is logged with its context.
- **Few-shot from corrections**: the classifier and router prompts pull the
  k nearest relevant corrections (by sender/channel/keywords) as examples.
  The base model is never fine-tuned; only the prompt is.
- **Sender/channel priors**: simple statistics ("messages from X in channel
  Y are always bumped to 🔴") applied as a correction on top of the LLM
  verdict.
- **Prompt transparency (required, not optional)**: a Settings → Prompt page
  shows the assembled prompt exactly as sent to the local model. Every
  automatically-added component (a few-shot example, a prior) is its own
  row, linked to the correction that produced it, with a toggle to disable
  it and a delete action. Prompt versions are stored and one-click
  revertible. Editing the prompt offers a "replay against the last 20
  threads" diff before committing. Nothing is silently folded into the live
  prompt.
- **Scheduled self-review**: `review_corrections` (the proposal engine
  behind the on-demand `run_self_review` MCP tool / `GET /api/self_review`)
  can also run on an interval from the daemon poll loop, gated by
  `daemon.self_review_interval_seconds` (unset by default — opt-in). A
  scheduled run's proposals are persisted into `self_review_proposals`
  (`list_self_review_proposals`) so "self-review found N suggestions"
  survives a daemon restart, unlike the on-demand path's plain transient
  return value; either way, approval is still the same explicit
  `POST /api/prompt_components` step — nothing is ever auto-applied.
- **Reply style corpus (v1)**: `classify/compose.py`'s `compose_reply`
  drafts a reply in the user's own voice from a short rough intent/bullet
  points, the thread's recent context, and a corpus of the user's own past
  sent `outbox` messages on the same channel. Opt-in via
  `draft_reply(..., compose=True)` — `compose=False` (default) keeps the
  exact previous behavior of writing the given text verbatim. Still
  strictly a drafting aid: the composed text is written to the outbox as a
  `status='draft'` row exactly like any other draft, and still requires an
  explicit `send_reply` — never auto-sent.
- Deferred to v1.1+: implicit signals (response latency by source).

## 7. Claude layer: Agent SDK

- Uses `claude-agent-sdk` (Python) — never shells out to `claude -p`
  manually. Gives streaming, resume by `session_id`, per-invocation model
  selection, a permission callback.
- The SDK is accessed only through an **`AgentBridge`** interface
  (`start_session` / `send_turn` / `stream` / `resume` / `permissions`) so a
  different vendor's agent SDK could be swapped in later without touching
  the rest of the app. `claude-agent-sdk` is the only implementation for
  now.
- Sessions are standard jsonl underneath (so `claude --resume` from a
  terminal keeps working as an escape hatch), **but jsonl is not the
  canonical chat history** — jsonl is a Claude Code implementation detail
  and not portable across agent vendors. The canonical, UI-rendered history
  is the `turns` table in our own SQLite, kept in sync as turns complete.
- **Per-session queue**, persisted in `turn_queue`: my interactive turns and
  the daemon's batch updates are the same queue, FIFO, one active turn per
  session at a time. A turn timeout cancels a hung SDK call; the queue
  survives a daemon restart (re-read from SQLite, not just held in memory).
- **Batch updates**: when new messages land in a task, the daemon queues a
  turn like "N new messages arrived: …". Debounced (default 5 minutes),
  except an immediate push when reclassification raises urgency to maximum.
- **Models**: sonnet for daemon-driven turns (cheap); a UI dropdown selects
  the model for interactive turns, passed per-invocation.
- **Concurrency**: running several Claude CLI processes in parallel is fine
  (isolated processes, independent jsonl) — the real limits are memory (a
  non-issue on this hardware for a handful of sessions) and API rate
  limits. A configurable cap on *concurrent daemon-driven batch turns*
  (default 2–3) protects against burst rate-limiting; interactive turns are
  never capped.
- **Permissions**:
  - Daemon headless turns: a narrow allowlist (read + the daemon's own MCP
    tools). Anything outside it is an automatic deny, never a hang waiting
    for input that will never come — this is a required test (§13.4).
  - My interactive turns: full permissions; the permission callback renders
    an allow/deny control directly in the UI.

### 7.1 Claude participation mode (privacy)

Not everything should reach the cloud. Every task has a `claude_mode`:
`auto` (daemon pushes batch updates and creates a session on its own),
`on_demand` (the global default — a session exists only once the user has
explicitly written to the task; also avoids a session per FYI thread), or
`private` (task content **never** reaches Claude; classification, the
mirror, reactions, and reply drafts still work via the local model and the
source APIs only).

- Defaults come from `sources.default_claude_mode`, overridable per contact
  (`contacts.claude_mode_override`) — e.g. a personal Telegram chat can be
  `private` regardless of the source's own default.
- The local model may only ever *suggest* a mode change (mirroring the related-tasks
  and project-suggestion patterns) — it never decides privacy on its own.
  A manual change is sticky (`claude_mode_source='manual'`) and logged as a
  correction, exactly like priority.
- Sending a chat turn on a `private` task returns
  `{"requires_confirmation": true, "reason": ...}` instead of queuing
  anything; the user must resend with an explicit `confirm_private: true`,
  which is itself the mode-change action (flips to `on_demand`, sticky, so
  later turns on that task don't re-prompt).

### 7.2 Projects (session working directory)

A Claude session needs the actual project repo as its cwd — its
`CLAUDE.md`, tests, tooling — not a sterile per-task sandbox. `projects`
(name, path, description, `hints`: optional `repos`/`channels` used for
matching) are managed from Settings. A task's `project_id` is resolved by
confidence, cheapest first:
1. **Deterministic match** — a shared `github_pr`/`gitlab_mr` ref (from
   `thread_refs`, §4 point 9) against a project's `hints.repos`, or the
   thread's source against `hints.channels`. No LLM, certain when it hits.
2. **Local-model suggestion** — only when no deterministic match exists; proposed
   as a dismissable chip, never auto-applied.
3. **Manual pick** — sticky (`project_source='manual'`), logged as a
   correction.
4. **Sandbox fallback** — `~/.quietdesk/sessions/{task_id}/` when no
   project is assigned.

Reassigning a task's project **never silently moves an in-progress
session** — a session's cwd is fixed at creation. If a task already has an
active session in a different folder, the UI offers an explicit "restart
session in the new project" action, which archives the current session
(its `turns` history stays, findable, forever) so the next turn creates a
fresh one in the new cwd. This requires `sessions` to hold more than one
row per task over time — `session_id` is the primary key, with an `active`
flag and a partial unique index enforcing at most one active session per
task.

### 7.3 Vacation mode (per-project mute + conservative auto-close)

Two independent mechanisms, both scoped to a *muted project*, never a
general-purpose behavior:

1. **Mute** — `projects.muted_until` (ISO 8601 UTC, NULL = not muted;
   migration 0013). Set from Settings → Projects: quick presets ("1
   week"/"2 weeks") or an explicit date, plus an "Unmute now" action to
   clear it early. A date rather than a bare toggle, so it expires on its
   own instead of relying on remembering to turn it back off.
   - **Notification gating**: while a task's project is muted (`muted_until`
     strictly in the future), its routine notification-worthy signal
     (§8's urgency-threshold/prod-always-notifies check) is suppressed
     regardless of urgency — *unless* `requires_user_decision` (below) is
     true on the task's latest classification, which always still
     surfaces. Muting suppresses routine noise, never "someone is asking
     you directly." `GET /events`'s per-task signature carries `muted` and
     `requires_user_decision` so this decision can be made client-side
     from live data (`app.js`'s `maybeNotify`).
2. **Conservative classifier-driven auto-close** — two new fields on the
   classifier's structured output (`models.Classification`), fed by a
   deterministic addressing/authorship context block
   (`classify/prompts.py`'s `_build_addressing_context`, built from the
   `messages.mentions_me`/`messages.from_me` columns collectors compute —
   never inferred by the LLM) so the judgment is grounded in real signals,
   not guessed from prose alone:
   - `resolved_by_other`: the thread's most recent activity indicates the
     matter was already resolved/handled by someone OTHER than the local
     user (explicit resolution language — "fixed", "done", "closing this",
     "all set" — said by someone who isn't the user).
   - `requires_user_decision`: someone explicitly asked the LOCAL USER
     PERSONALLY (by name/@mention, or in a 1:1 DM/direct email) to decide,
     confirm, approve, or verify something. **Hard override**: if both
     could apply, `requires_user_decision=true` wins and the task is held,
     visibly, for after the user returns — it is NEVER auto-closed no
     matter how "resolved" the thread otherwise looks.

   A task is auto-closed (`main._maybe_auto_close_task`, run at the end of
   every (re)classification in the daemon's ingest→classify→task pipeline)
   only when **all** of: `resolved_by_other=true`, AND
   `requires_user_decision=false`, AND the task's assigned project is
   currently muted. A task with no project, or an unmuted one, is never
   auto-closed by this path — auto-close exists only to keep vacation mode
   from letting tasks pile up untouched, it is not a general "the model
   thinks this is done" feature.

   Auto-close is a clearly separate write path from the user's own
   manual done (`service.move_to_done`): `service.auto_close_task` always
   stamps `tasks.auto_closed_reason`/`auto_closed_at` (both NULL for a
   manual close) alongside `status='done'` — a visible, reversible audit
   trail rather than a silent status flip. `service.reopen_task` moves a
   task back to `status='open'` and unconditionally clears both columns,
   regardless of how it was closed, so a manually-reopened auto-closed
   task never retains a stale trail.

   **Surfacing** (impossible to miss, per this project's "nothing changes
   silently" principle): the task view shows an "Auto-closed: `<reason>`"
   banner with a one-click Reopen whenever `auto_closed_reason` is set.
   Since the Inbox (`GET /api/tasks`) only ever lists `status='open'`
   tasks, an auto-closed task would otherwise require already knowing its
   id — Settings → Projects also lists every auto-closed task
   (`GET /api/tasks/auto_closed`) with its reason and a Reopen action, as
   the discovery surface.

## 8. Web UI (FastAPI + vanilla JS/CSS + SSE)

No frontend framework, no build step. Responsive from day one (usable on a
phone browser). **Two scenes, not panes** — an early three-column layout
(sidebar + mirror + chat side by side) was tried and rejected as visual
overload; the shipped design shows one thing at a time, closer to how
Superhuman/Missive read.

**Scene 1 — Inbox** (`static/index.html`/`app.js`, full width, nothing
else on screen):
- Tasks bucketed into **Urgent / Today / Later** sections (from the same
  urgency/environment/category rule that drives the priority dot, §4 point
  6 — no separate backend field), sorted by `priority_score` within each.
- Each row: a 3px priority-colour left border, title (a 🔒 lock prefix when
  `claude_mode == "private"`), a project-name pill if assigned, a one-line
  `snippet` (the task's most recent message, truncated server-side), source
  icon, "N new" badge (counted from the user's last open **in this UI**,
  not source-side unread), a compact relative timestamp.
- Search input filters the visible list client-side; live updates over the
  existing `/events` SSE stream re-fetch and re-render, preserving scroll
  and keyboard selection.
- Keyboard: `j`/`k` move selection, `Enter` opens a task, `e` marks it done
  inline, `/`/`Cmd|Ctrl+K` focuses search, mirroring Linear/Superhuman-style
  triage flows.

**Scene 2 — Task view** (opened from Scene 1; `Esc`/back arrow returns,
client-side, no reload):
- Header: title, priority/category chips, a **project chip** (picker over
  `GET /api/projects`; assigning triggers the restart-session confirm flow
  from §7.2 when needed), a **claude-mode chip** (auto/on_demand/🔒private
  picker, §7.1), mark-done.
- **Related tasks** (§4 point 9): a single slim row, not a boxed banner —
  matched ref chips, Merge / Not-related.
- **One unified, chronological timeline** — this is the core change from
  the rejected layout. Source messages and the Claude conversation are
  merge-sorted by timestamp into one column (Missive's strongest pattern:
  email and internal chat in one column, not two panes):
  - Source messages: plain rows, avatar, author, relative time, the three
    non-conflated states (**new-in-UI**, **seen-in-UI**, **read-in-source**
    — a subtle indicator, never a heavy label; read-in-source only changes
    via an explicit "mark read up to here" cursor action, never implicitly),
    reactions, deep link.
  - Claude turns and my messages to Claude: visually distinct — indented
    with a left rule, muted, a route chip (`→ Claude`/`→ reply
    draft`/`→ local model`, §5) and an origin tag (`daemon`/`interactive`). The
    rule is the whole point: anything indented never left the machine;
    anything as a plain row is the real conversation with the outside
    world.
  - Reply drafts render as an inline bordered card (Send/Edit/Cancel) right
    in the timeline, not a toast — sending is still not wired to a live
    `Sender` anywhere, so Send is honest about that rather than faking
    success.
  - A private task's turn attempt surfaces the `requires_confirmation`
    reason as a confirm dialog inline, per §7.1 — never a silent send.
- Single input at the bottom — the router (§5) decides where a message
  goes; there is no separate "chat with the local model" box.

**Settings** (`static/settings.html`/`settings.js`, its own page, linked
from Scene 1): **Sources** (enable/disable, per-source default claude_mode
and default project), **Projects** (CRUD — name/path/description/hints —
plus vacation-mode mute controls and the auto-closed-tasks list, §7.3),
**Notifications** (urgency threshold, prod-always-notifies), backed by
`GET/PATCH /api/sources`, `GET/POST/PATCH/DELETE /api/projects`,
`POST /api/projects/{id}/mute`/`unmute`, `GET /api/tasks/auto_closed`,
`POST /api/tasks/{id}/reopen`, `GET/PATCH /api/config`. A per-source
OAuth/device-code connect flow and a classifier/router **Prompt inspector**
(§6) are designed but not yet built.

**UI localization:** the web UI's chrome (buttons, labels, placeholders,
toasts, tab names, empty-state hints — never a collected message, drafted
reply, task/thread title, or anything else from the pipeline's own content,
which always stays in whatever language it actually is, per CLAUDE.md) is
localizable via `static/i18n.js` and per-locale catalogues under
`static/locales/*.json`. English-only today; the active locale is persisted
server-side in the `settings` key/value table and surfaced through
`GET/PATCH /api/config`'s `locale` field, with the Settings page's locale
picker (sourced from `static/locales/registry.json`) driving the PATCH.
Adding a locale is a catalogue-drop (`static/locales/xx.json`) plus a
registry entry — `tests/test_locales.py` enforces exact key parity against
`en.json` so a half-translated locale fails loudly.

**Notifications:** desktop toast via the browser Notification API (works
identically on macOS/Windows/Linux) **only** for what actually needs
attention — default threshold: `urgency=3`, or `category in
{incident, action_required}` with `environment=prod`; also fired the
moment a reclassification *raises* a thread to that threshold. Everything
else updates the sidebar/tab-title badge silently. Vacation mode (§7.3)
suppresses this for a muted project's tasks regardless of urgency, unless
the task's `requires_user_decision` is true. A menu-bar/tray icon
(`pystray`, cross-platform) is a v2 nice-to-have — toasts cover most of the
need.

## 9. Voice

Uses the existing shared LocalAI/xtts infrastructure — **new projects
connect to the existing ports, they do not spin up their own copies**:
- STT: `POST http://127.0.0.1:1240/v1/audio/transcriptions` (LocalAI,
  `whisper-large-q5_0`).
- TTS (opt-in, v2+): `xtts-server` on `:9876`.

**Incoming voice**: collector downloads the attachment, Whisper transcribes
it; the transcript (not raw audio) is what feeds classification and Claude
session context; the mirror shows a player plus the transcript.

**Outgoing voice**: record in the input, then choose:
- *Voice as voice*: preview card shows the player and its own Whisper
  transcript (so it's clear what will actually be heard) → Send; delivered
  per the destination's capability (Telegram native voice note, Slack audio
  file upload, mail attachment).
- *Voice as text*: transcribed, then **polished by the local model using thread
  context** (participant names, language, my usual tone from `contacts` and
  the memory layer) — not a raw STT dump — producing an editable draft in
  the preview card.
- Voice commands ("thumbs-up his last message", "move to done", "reply that
  I'll look tomorrow") are routed the same way as typed input (§5): mapped
  to an intent + parameters by the local model, always surfaced as a preview/confirm
  action, never executed silently.
- v2+, strictly opt-in and off by default: Claude-authored text synthesized
  in the user's own cloned voice via xtts, sent as a voice note.

## 10. Memory

Two layers:
- **Structured (SQLite, `contacts`)**: per-contact language, tone, timezone,
  role, greeting style — used by the classifier, router, and voice
  polishing. Populated automatically (language detected from history) and
  editable in the UI.
- **Freeform (`~/.quietdesk/memory/*.md`)**: facts Claude actually reads as
  session context — "reply to X in Russian, informal", "client Acme is
  prod, incident contact is Y", "my Slack replies are short, no
  greetings". Updated by an MCP tool (`remember(fact)`) that Claude itself
  calls when it learns something; the user can inspect and edit the files
  directly.

## 11. MCP server (daemon tools)

Exposed over stdio + HTTP, thin wrappers around the same service layer the
UI uses (no duplicated logic):

- `list_tasks(filter)`
- `get_thread_context(task_id)`
- `draft_reply(task_id, thread_id, text, reply_to_external_id=None, compose=False)`
  — writes to outbox, does not send. `compose=True` treats `text` as a
  rough intent and composes a polished draft in the user's own voice via
  the local LLM instead of writing it verbatim (§6 reply style corpus)
- `send_reply(outbox_id)` — sends via the source's `Sender` (Slack
  `chat.postMessage` with `thread_ts`, Telethon `reply_to`, SMTP with
  `In-Reply-To`/`References`, Graph). **Never** changes source read-state.
- `mark_read(task_id, up_to_message_id)` — the explicit, separate read
  cursor call (§8); deliberately not bundled into `send_reply`.
- `add_reaction(message_id, emoji)` / `remove_reaction(message_id, emoji)`
- `set_priority(task_id, priority)` (sets `priority_source=manual`)
- `merge_tasks(task_ids)` / `split_task(task_id, thread_ids)`
- `move_to_done(task_id)`
- `add_manual_item(title, notes)`
- `remember(fact)` — appends to the freeform memory layer (§10)
- `list_related_tasks(task_id)` / `dismiss_related_suggestion(task_id, other_task_id)`
  — cross-channel correlation suggestions (§4 point 9); never merges by itself
- `set_claude_mode(task_id, mode)` — §7.1; sticky, logged
- `list_projects()` / `create_project(...)` / `update_project(...)` /
  `delete_project(project_id)` / `set_task_project(task_id, project_id)` /
  `restart_session(task_id)` — §7.2
- `list_prompt_components(prompt_name=None)` / `set_prompt_component_enabled(component_id, enabled)`
  — §6 prompt transparency
- `run_self_review()` — on-demand proposal run, persisted (§6) /
  `list_self_review_proposals()` — pending persisted proposals from either
  an on-demand or scheduled run

`send_reply` only ever runs as a result of an explicit user command in a
session or a UI preview-card click.

Because MCP is a vendor-neutral standard, this same server is the bridge for
Claude Desktop, Claude Code, *and* any other MCP-capable assistant — a user
on a different vendor's agent still gets full task/thread access through
this layer even without the bespoke chat UI (§7's `AgentBridge`/`turns`
design is exactly what keeps that possible).

## 12. Plugins

Collectors and senders are dynamically loaded from `~/.quietdesk/plugins/`,
each with a manifest (`plugin.yaml`): name, protocol version, declared
capabilities (`reactions: any|fixed_set|none`, `voice_attachments: bool`,
`read_cursor: bool`, platform constraint if any). Built-in collectors load
through the identical mechanism, so the loader path is always exercised.
A v2 "add integration" button in Settings opens a Claude session pre-seeded
with the `Collector`/`Sender` protocol, two reference implementations, and
the plugin test harness, and drops the result into `~/.quietdesk/plugins/`
after the harness passes — but this is a convenience over an already-solid
plugin mechanism, not a prerequisite for it.

## 13. Milestones

**Phase S (sequential, blocks everything):** project skeleton, frozen
contracts (`models.py`), full SQLite schema + migrations, config, a fixture
generator so downstream streams don't wait on live collectors.

**Parallel streams (after Phase S):**
- A1 Slack collector, A2 Telegram collector, A3a Gmail (IMAP), A3b
  Microsoft Graph mail collector
- B Classifier + router (context-budget benchmark, repair loop, rolling
  summary, priority formula, few-shot from corrections)
- C Web UI (built against fixtures: sidebar, mirror, chat, Settings incl.
  source management and the Prompt inspector, notifications)
- D Claude layer (`AgentBridge`, persisted per-session queue, permissions)
- E MCP server (thin wrappers over the shared service layer)
- F Outbox/senders (reply, reactions, mark-read cursors)

**Integrations (sequential):** I1 live collectors → classifier pipeline; I2
UI on live data + notifications; I3 Claude sessions + MCP + permissions,
end-to-end; I4 outbound sending + read cursors.

**v1.1:** voice (§9), memory layer + `remember` (§10), few-shot self-learning
in the classifier/router.

**v2:** Teams, Accessibility/Playwright fallback collectors, the "add
integration" button, `~/ongoing` write-only folder projection, weekly
self-review, opt-in voice-cloned TTS.

## 14. Risks and open questions

1. `[!]` Slack ToS/workspace policy for a dedicated app with user scopes —
   verify before shipping the collector.
2. `[!]` Teams `ChannelMessage.Read.All` may need tenant admin consent —
   non-blocking for MVP (mail on the same Azure app doesn't need it).
3. `[!]` Local model JSON reliability — repair loop is mandatory; measure the
   actual failure rate in stream B.
4. `[!]` Headless daemon turns must never hang on a permission prompt —
   covered by a required test: a headless turn attempting Bash gets an
   immediate deny, not a wait.
5. `[?]` Final priority formula `f(urgency, importance, environment)` — a
   concrete table is proposed in stream B for sign-off.
6. `[?]` Retention: keep everything (the DB is small) — default unless
   this proves wrong.
7. Confirmed, not open: no UI auth (localhost-only; remote access via
   Tailscale); public repo → English-only code/docs/UI; classification
   context budget defaults to ~10–15k characters pending the stream-B
   benchmark.
