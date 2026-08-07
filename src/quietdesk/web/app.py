"""Web UI + JSON API (SPEC.md §8).

This module owns the "mirror" reading surface and its sidebar/chat scaffolding.
Sending a chat turn is wired to the real router/queue/bridge when `create_app`
is given `llm_client`/`turn_queue`/`agent_bridge` (see main.py) — routing to
`agent_task` runs a real Claude turn end-to-end; `reply` creates a real
outbox draft (no preview-card UI exists yet to show/send/cancel it — that's
a follow-up, tracked below); `local_query` is answered instantly by
`classify.local_query.answer_local_query` from the task's own context, never
touching the `turns` table (SPEC.md §5). Adding/removing reactions is wired
to `service.add_reaction`/`remove_reaction` (a real `Sender` registry is
still mostly unavailable — no live credentials yet — but `service.py`
already handles a missing entry gracefully, so this is not a stub) and also
records per-emoji usage in `reaction_uses` for the frequent-reactions picker
(SPEC.md §8). Voice (SPEC.md §9) is wired end-to-end against the real
LocalAI Whisper endpoint and xtts-server (`quietdesk.voice.stt`/`.tts`) —
`POST .../voice_message` transcribes+polishes+routes exactly like a typed
message; `POST .../voice_reply` synthesizes speech and is gated behind
`config.voice.tts_enabled` (off by default). The Prompt inspector (SPEC.md
§6) and the on-demand self-review agent are also wired here.

Design notes worth keeping in sync with static/app.js if this file changes:

- **Priority dot mapping** (`priority_dot`): "red" if urgency == 3 or a prod
  incident/action_required (matches SPEC.md §4.6 "a prod incident always
  outranks everything else"); "yellow" if urgency == 2; "green" otherwise.
  This is a documented judgment call, not a spec-mandated formula (SPEC.md
  §14.5 leaves the actual priority formula open, owned by stream B) — it only
  drives the sidebar dot colour, not `priority_score`/sort order.
- **Three message states**, never conflated (SPEC.md §8): `seen_in_ui` (the
  `messages.seen_in_ui` column, local "opened in our UI" state), `new`
  (derived: `not seen_in_ui`), `read_in_source` (derived by comparing a
  message's `ts` against the `read_cursors` row for its (source, thread_key),
  resolved through the cursor's `up_to_external_id` message). Marking seen
  (`POST /api/tasks/{id}/seen`) never touches `read_cursors` — that's a
  separate, explicit, not-yet-implemented action (mark-read cursor call,
  SPEC.md §11 `mark_read`).
- **SSE** (`GET /events`) is a simple 2-second polling loop over a per-task
  signature (updated_at, new-message count, urgency/environment/category),
  not a real pub/sub. The wire format — `{"type": "task_updated"/"task_created"
  /"task_removed", "task_id": ..., "urgency": ..., "importance": ...,
  "environment": ..., "category": ..., "new_count": ...}` as an SSE `data:`
  line — is the contract a later stream can preserve while swapping in
  push-on-write.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite
import httpx
from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, field_validator

from quietdesk.agent.queue import PersistedSessionQueue
from quietdesk.classify.classifier import classify_thread, fetch_few_shot_components
from quietdesk.classify.llm_client import LLMClient
from quietdesk.classify.local_query import answer_local_query, polish_voice_transcript
from quietdesk.classify.project_suggester import suggest_project
from quietdesk.classify.prompts import build_classification_prompt
from quietdesk.classify.router import route as route_input
from quietdesk.classify.self_review import review_corrections
from quietdesk.collectors import mail_graph, teams
from quietdesk.config import AppConfig
from quietdesk.models import AgentBridge, PermissionMode, RouterIntent, Sender
from quietdesk.plugins.loader import discover_manifests
from quietdesk.service import (
    VALID_CLAUDE_MODES,
    ServiceError,
    add_manual_item,
    add_reaction,
    archive_task_session,
    create_project,
    delete_project,
    dismiss_related_suggestion,
    draft_reply,
    get_setting,
    list_auto_closed_tasks,
    list_projects,
    list_related_tasks,
    merge_tasks,
    move_to_done,
    mute_project,
    remove_reaction,
    reopen_task,
    resolve_project_for_thread,
    set_claude_mode,
    set_setting,
    set_task_project,
    unmute_project,
    update_project,
)
from quietdesk.storage import connect
from quietdesk.voice.stt import STTError, transcribe
from quietdesk.voice.tts import TTSError, synthesize
from quietdesk.web import oauth_device

# src/quietdesk/web/app.py -> parents[3] is the repo root; static/ lives there
# (it is not part of the installed package, matching how this stream was
# scoped: the static/ directory already existed at the repo root).
_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_STATIC_DIR = _REPO_ROOT / "static"

# src/quietdesk/web/app.py -> parents[1] is src/quietdesk; mirrors main.py's
# own BUILTIN_COLLECTORS_DIR (Path(__file__).parent / "collectors" there,
# same target directory) -- not imported from main.py to avoid this module
# depending on the daemon entry point.
_BUILTIN_COLLECTORS_DIR = Path(__file__).resolve().parents[1] / "collectors"

_SSE_POLL_INTERVAL_SECONDS = 2.0

# --- add-a-source (SPEC.md §8 "a per-source OAuth/device-code connect flow
# ... designed but not yet built", §12 "a v2 add integration button") -------

_REQUIRED_SOURCE_CONFIG_FIELDS: dict[str, list[str]] = {
    "slack": ["token", "channel_ids"],
    "telegram": ["api_id", "api_hash", "session_path", "dialog_ids"],
    "mail_graph": ["client_id", "tenant_id", "token_cache_path"],
    "teams": ["client_id", "tenant_id", "token_cache_path"],
}
"""Which `config` keys `POST /api/sources` requires, per `kind` -- mirrors
each collector's own constructor-required fields (see each collector's own
`CredentialError` checks in `quietdesk.collectors.*`) so a bad/incomplete
paste is caught here as a clear 400 instead of surfacing later as an opaque
`PluginLoadError`/`TypeError` from `instantiate_collector` on the daemon's
next poll. Not derived from the manifests themselves -- `PluginManifest`
carries module/class wiring (SPEC.md §12), not per-field credential
requirements -- so this is a small hand-maintained map, same scope as
`_GRAPH_KIND_SCOPES` below. Telegram's `session_path` is expected to already
point at a `.session` file produced by `scripts/auth_telegram.py` --
there's no paste-a-token equivalent for Telegram's interactive
phone/code/2FA login (see that script's own docstring), so this endpoint
only wires already-obtained api_id/api_hash/session_path/dialog_ids into
`config_json`, it does not run the login itself."""

_GRAPH_KIND_SCOPES: dict[str, list[str]] = {
    "mail_graph": mail_graph.SCOPES,
    "teams": teams.SCOPES,
}
"""Which `kind`s are Graph/device-code-based, and the scopes their own
collector needs (SPEC.md: "keep it overridable per kind if you add another
Graph-based kind later") -- `POST /api/sources/oauth/start` looks `kind` up
here; a `kind` not present is rejected with a 400 rather than silently
doing nothing."""


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    return slug or "source"


def _new_collector_prompt(description: str, plugins_dir: Path, slug: str) -> str:
    """Builds the first-turn prompt for `POST /api/sources/request_integration`
    (SPEC.md §12: "a v2 'add integration' button in Settings opens a Claude
    session pre-seeded with the Collector/Sender protocol, two reference
    implementations, and the plugin test harness, and drops the result into
    `~/.quietdesk/plugins/`"). Points the session at the real, already-
    checked-out repo (its own `cwd`, per `POST .../request_integration`) for
    reference material, but is explicit that the *output* goes under
    `plugins_dir` (a real user-plugin directory, discovered by
    `quietdesk.plugins.loader.discover_manifests` exactly like any
    hand-written user plugin), never into `src/` -- this repo is meant to
    stay stateless (CLAUDE.md ground rules), a generated plugin is runtime
    state like anything else under `~/.quietdesk/`.
    """
    target_dir = plugins_dir / slug
    module_path = target_dir / f"{slug}.py"
    manifest_path = target_dir / f"{slug}.plugin.yaml"
    return (
        "A user of this \"quietdesk\" unified-inbox project has requested a new message-source "
        "collector plugin, described in their own words as:\n\n"
        f"    {description}\n\n"
        "Your job: write a real, working Collector plugin for it, using this project's dynamic "
        "plugin-loading mechanism (SPEC.md section 12). Do NOT modify anything already tracked in "
        "this repository (src/, tests/, static/, SPEC.md, etc. are read-only reference material for "
        "you here -- read them freely, but every file you write must go under the plugins directory "
        "given below, nowhere else).\n\n"
        "Before writing anything, read (in this checkout, which is your cwd):\n"
        "  - src/quietdesk/collectors/base.py -- shared conventions: `CredentialError`/`require()` "
        "for loudly reporting a missing secret, the \"constructor kwargs match config_json keys\" "
        "convention, `segment_by_time_gap` for non-threaded sources.\n"
        "  - src/quietdesk/collectors/slack.py plus src/quietdesk/collectors/slack.plugin.yaml -- one "
        "complete, real reference collector + its manifest.\n"
        "  - src/quietdesk/models.py -- the exact `Collector` protocol (`async def poll(self) -> "
        "list[IncomingMessage]`) and the `IncomingMessage` / `Attachment` / `ReactionSummary` / "
        "`PluginManifest` shapes your plugin must produce/declare.\n\n"
        f"Then create exactly two new files under {target_dir} (an absolute path outside this repo "
        "checkout -- create the directory if it doesn't exist):\n\n"
        f"1. {module_path} -- a class implementing the `Collector` protocol:\n"
        "   - `__init__` takes its credentials/config as plain keyword arguments (mirroring "
        "`SlackCollector(token, channel_ids, ...)` -- this is what lets "
        "`quietdesk.plugins.loader.instantiate_collector` construct it as `cls(**config_json)` with "
        "no adapter layer), validates required secrets via `require()`/`CredentialError` (never "
        "silently no-ops), and sets `self.manifest = PluginManifest(...)`.\n"
        "   - `async def poll(self) -> list[IncomingMessage]` returns real messages (or `[]` if there "
        "are none right now -- only raise `CredentialError` for a genuine auth/config problem, never "
        "for \"nothing new\").\n"
        "   - If the requested source needs a third-party client library that isn't already a "
        "dependency of this project, do not try to edit pyproject.toml or run any install command -- "
        "just write the code assuming the import is available, and say so explicitly in your final "
        "reply so a human can add the real dependency.\n\n"
        f"2. {manifest_path} -- a manifest matching `quietdesk.models.PluginManifest` exactly (`name`, "
        "`version`, `protocol_version`, `reactions`, `fixed_reactions`, `voice_attachments`, "
        "`read_cursor`, `platforms`, `collector_module`, `collector_class`). Because this file lives "
        f"outside the installed `quietdesk` package, `collector_module` must be the absolute "
        f"filesystem path to the `.py` file above (\"{module_path}\"), NOT a dotted import path -- "
        "`quietdesk.plugins.loader.load_collector_class` falls back to loading by file path exactly "
        "for this case (see that module's docstring).\n\n"
        "When done, verify your own work -- confirm the `.py` file is syntactically valid (e.g. "
        "`python -m py_compile <path>`) -- and in your final reply briefly summarize what you built "
        "plus any open questions (a missing dependency, an assumption about the source's API, "
        "anything a human should double-check before enabling it from Settings)."
    )


class PostTurnRequest(BaseModel):
    text: str
    model: str | None = None
    confirm_private: bool = False
    """Set True to acknowledge sending a `private`-mode task's content to
    Claude once (SPEC.md privacy) -- see the agent_task branch of post_turn.
    Ignored for tasks whose claude_mode is already auto/on_demand."""


class MergeRequest(BaseModel):
    other_task_id: str


class ClaudeModeRequest(BaseModel):
    mode: str


class CreateProjectRequest(BaseModel):
    name: str
    path: str
    description: str = ""
    hints: dict[str, Any] | None = None


class UpdateProjectRequest(BaseModel):
    name: str | None = None
    path: str | None = None
    description: str | None = None
    hints: dict[str, Any] | None = None


class SetTaskProjectRequest(BaseModel):
    project_id: str | None = None


class MuteProjectRequest(BaseModel):
    muted_until: str
    """ISO 8601 UTC timestamp (vacation mode, SPEC.md) -- the client computes
    this from a quick preset ("1 week"/"2 weeks") or an explicit date/time
    picker; a dedicated action rather than folding `muted_until` into
    `UpdateProjectRequest`'s generic PATCH, since "not provided" (leave
    unchanged) and "clear the mute" both need to be expressible and a plain
    optional nullable field can't distinguish them -- see the paired
    `POST .../unmute` for the explicit-clear action."""

    @field_validator("muted_until")
    @classmethod
    def _must_be_a_parseable_timestamp(cls, value: str) -> str:
        """A malformed value stored as-is would raise unhandled deep inside
        `main._is_muted`'s `datetime.fromisoformat` -- unlike every other
        per-source/per-task failure mode in the daemon loop, THAT exception
        would take down the entire poll iteration (all sources, all
        threads), not just the affected project, since it's not wrapped in
        its own try/except. Reject it here, at the one point it's still
        just a normal 400, rather than let it become a 3am daemon crash."""
        try:
            _parse_ts(value)
        except ValueError as exc:
            raise ValueError(f"muted_until must be a parseable ISO 8601 timestamp: {exc}") from exc
        return value


class UpdateSourceRequest(BaseModel):
    enabled: bool | None = None
    default_claude_mode: str | None = None
    default_project_id: str | None = None


class CreateSourceRequest(BaseModel):
    kind: str
    display_name: str
    id: str | None = None
    """Explicit source id (`"<kind>:<slug>"` convention). Derived from
    `kind`/`display_name` when omitted -- see `_slugify`."""
    config: dict[str, Any] = {}
    """Goes verbatim into `sources.config_json` -- its keys must match the
    collector's constructor kwargs (see `quietdesk.plugins.loader`'s module
    docstring). For a Graph-based `kind` this is normally
    `{"client_id", "tenant_id", "token_cache_path"}`, exactly what
    `POST /api/sources/oauth/poll`'s success response returns -- this
    endpoint never talks to Microsoft itself, it only persists what that
    flow already obtained."""


class OAuthStartRequest(BaseModel):
    kind: str
    client_id: str
    tenant_id: str = "common"


class OAuthPollRequest(BaseModel):
    flow_id: str


class RequestIntegrationRequest(BaseModel):
    description: str
    """Free-text description of a brand-new collector *kind* that doesn't
    exist yet (SPEC.md §12's v2 "add integration" button) -- e.g. "a
    collector for Discord DMs using discord.py". Distinct from
    `CreateSourceRequest`, which only ever adds a new source *instance* of
    an already-existing kind."""


class NotificationSettingsRequest(BaseModel):
    urgency_threshold: int | None = None
    prod_action_required_always_notifies: bool | None = None


class ConfigPatchRequest(BaseModel):
    notifications: NotificationSettingsRequest | None = None
    locale: str | None = None
    """UI chrome locale code (e.g. "en"), validated against
    static/locales/registry.json -- the single source of truth for both this
    validation and static/i18n.js's locale picker (SPEC.md §8)."""


class AddReactionRequest(BaseModel):
    emoji: str


class PromptComponentEnabledRequest(BaseModel):
    enabled: bool


class CreatePromptComponentRequest(BaseModel):
    prompt_name: str
    kind: str
    content: str
    source_correction_id: int | None = None


class PromptReplayRequest(BaseModel):
    prompt_name: str = "classifier"
    thread_ids: list[str] | None = None
    """Explicit thread ids to replay against. `None` (the default) replays
    against the last 20 threads by `last_message_at` (SPEC.md §6: "replay
    against the last 20 threads")."""
    disabled_component_ids: list[int] = []
    """Simulates disabling these `prompt_components` ids for the "after"
    classification, so a user can check "what would change if I disabled
    component X" before actually disabling it."""


class VoiceReplyRequest(BaseModel):
    text: str
    voice: str | None = None


# --- priority dot mapping (see module docstring) ----------------------------


def _registered_locale_codes(static_dir: Path) -> set[str]:
    """Reads static/locales/registry.json for the set of valid UI locale
    codes -- the single source of truth shared with static/i18n.js's locale
    picker and tests/test_locales.py's parity check (no duplicated hardcoded
    list here). Missing/unparseable registry degrades to `{"en"}` rather than
    rejecting every locale PATCH outright."""
    registry_path = static_dir / "locales" / "registry.json"
    try:
        entries = json.loads(registry_path.read_text())
        return {entry["code"] for entry in entries}
    except (OSError, ValueError, KeyError, TypeError):
        return {"en"}


def priority_dot(urgency: int, environment: str, category: str) -> str:
    """Maps urgency/environment/category to a sidebar priority dot colour."""
    if urgency >= 3 or (environment == "prod" and category in ("incident", "action_required")):
        return "red"
    if urgency == 2:
        return "yellow"
    return "green"


# --- app factory -------------------------------------------------------------


def create_app(
    config: AppConfig,
    db_path: Path,
    *,
    static_dir: Path | None = None,
    agent_bridge: AgentBridge | None = None,
    turn_queue: PersistedSessionQueue | None = None,
    llm_client: LLMClient | None = None,
    sender_registry: dict[str, Sender] | None = None,
    oauth_http_client: httpx.AsyncClient | None = None,
) -> FastAPI:
    """Builds the FastAPI app. A factory (not a module-level instance) so it
    can be mounted/tested cleanly alongside the daemon/MCP server.

    `agent_bridge`/`turn_queue`/`llm_client` are optional: main.py passes real
    instances to wire up `POST /api/tasks/{id}/turns` end-to-end; tests (and
    any caller that only needs the read-only mirror/sidebar) can omit them,
    in which case that endpoint stays a deliberate 501.

    `sender_registry` (a `sources.id` -> `Sender` mapping, same shape as
    `quietdesk.mcp.server.build_server`'s) is likewise optional and defaults
    to `{}` -- no live `Sender` implementations exist yet (a parallel
    stream), and `service.add_reaction`/`remove_reaction` already handle a
    missing registry entry gracefully (a `forwarded_to_source: False`
    result, never a crash). NOTE for main.py's wiring: this mirrors the MCP
    server's `sender_registry` parameter exactly so the same registry
    instance can be passed to both once senders exist.

    `oauth_http_client` is likewise optional dependency injection, used only
    by `POST /api/sources/oauth/{start,poll}` (Microsoft device-code calls,
    see `quietdesk.web.oauth_device`) -- tests pass an `httpx.AsyncClient`
    built on `httpx.MockTransport`; when omitted (the real daemon), each
    call opens and closes its own short-lived real client.
    """
    static_dir = static_dir or _DEFAULT_STATIC_DIR
    registry: dict[str, Sender] = sender_registry if sender_registry is not None else {}

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.db = await connect(db_path)
        try:
            yield
        finally:
            await app.state.db.close()

    app = FastAPI(title="quietdesk", lifespan=lifespan)
    app.state.config = config
    app.state.db_path = db_path
    # In-memory flow_id -> {kind, client_id, tenant_id, device_code,
    # created_at} store for in-flight device-code logins (SPEC.md's
    # oauth/start-then-poll split; see the docstrings on those two endpoints
    # for why a server-generated flow_id is handed to the frontend instead
    # of the raw device_code). Deliberately in-memory, not a table: a flow
    # only matters for the few minutes a user is actively completing a
    # device-code login in a browser tab, this app is single-process/
    # single-user by SPEC.md's own ground rules, and a daemon restart
    # mid-login is fine to just require restarting that one login.
    app.state.oauth_flows = {}

    async def get_db(request: Request) -> aiosqlite.Connection:
        return request.app.state.db

    @asynccontextmanager
    async def _oauth_client() -> AsyncIterator[httpx.AsyncClient]:
        if oauth_http_client is not None:
            yield oauth_http_client
            return
        async with httpx.AsyncClient(timeout=30) as client:
            yield client

    # --- pages / static assets ----------------------------------------------

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(static_dir / "index.html")

    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=static_dir), name="static")

    # --- config (client needs the notification threshold, SPEC.md §8) ------
    #
    # AppConfig/config.yaml is process-restart-only, so user-editable
    # overrides (currently just the two notification settings) are persisted
    # in the small `settings` key/value table and merged on top of the
    # AppConfig defaults here -- a minimal alternative to a full settings
    # framework, matching the scope of what's actually user-editable today.

    @app.get("/api/config")
    async def get_config_endpoint(db: aiosqlite.Connection = Depends(get_db)) -> dict[str, Any]:
        urgency_threshold = await get_setting(
            db, "notifications.urgency_threshold", config.notifications.urgency_threshold
        )
        prod_always_notifies = await get_setting(
            db,
            "notifications.prod_action_required_always_notifies",
            config.notifications.prod_action_required_always_notifies,
        )
        locale = await get_setting(db, "ui.locale", "en")
        return {
            "notifications": {
                "urgency_threshold": urgency_threshold,
                "prod_action_required_always_notifies": prod_always_notifies,
            },
            "locale": locale,
        }

    @app.patch("/api/config")
    async def patch_config_endpoint(
        body: ConfigPatchRequest, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        if body.notifications is not None:
            if body.notifications.urgency_threshold is not None:
                await set_setting(
                    db, "notifications.urgency_threshold", body.notifications.urgency_threshold
                )
            if body.notifications.prod_action_required_always_notifies is not None:
                await set_setting(
                    db,
                    "notifications.prod_action_required_always_notifies",
                    body.notifications.prod_action_required_always_notifies,
                )
        if body.locale is not None:
            valid_locales = _registered_locale_codes(static_dir)
            if body.locale not in valid_locales:
                raise HTTPException(status_code=400, detail=f"invalid locale: {body.locale!r}")
            await set_setting(db, "ui.locale", body.locale)
        return await get_config_endpoint(db)

    # --- tasks ---------------------------------------------------------------

    @app.get("/api/tasks")
    async def list_tasks(db: aiosqlite.Connection = Depends(get_db)) -> list[dict[str, Any]]:
        return await _fetch_open_tasks(db)

    @app.get("/api/tasks/auto_closed")
    async def get_auto_closed_tasks(db: aiosqlite.Connection = Depends(get_db)) -> list[dict[str, Any]]:
        """Vacation mode's safety-net view (SPEC.md): every task the
        auto-close pipeline ever touched, regardless of whether it's still
        closed -- surfaced in Settings since `GET /api/tasks` (the Inbox
        list) only ever shows `status='open'` tasks, so an auto-closed task
        would otherwise be invisible without this.

        MUST be registered before `GET /api/tasks/{task_id}` below --
        Starlette matches routes in registration order, and `{task_id}`
        would otherwise greedily match the literal path `auto_closed` as a
        task id."""
        return await list_auto_closed_tasks(db)

    @app.get("/api/tasks/{task_id}")
    async def get_task(task_id: str, db: aiosqlite.Connection = Depends(get_db)) -> dict[str, Any]:
        detail = await _fetch_task_detail(db, task_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="task not found")
        return detail

    @app.post("/api/tasks/{task_id}/seen")
    async def mark_seen(
        task_id: str, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        exists = await (
            await db.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,))
        ).fetchone()
        if exists is None:
            raise HTTPException(status_code=404, detail="task not found")
        cursor = await db.execute(
            """
            UPDATE messages SET seen_in_ui = 1
            WHERE seen_in_ui = 0
              AND thread_id IN (SELECT thread_id FROM task_threads WHERE task_id = ?)
            """,
            (task_id,),
        )
        await db.commit()
        return {"task_id": task_id, "marked_seen": cursor.rowcount}

    @app.get("/api/tasks/{task_id}/turns")
    async def get_turns(
        task_id: str, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        task_exists = await (
            await db.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,))
        ).fetchone()
        if task_exists is None:
            raise HTTPException(status_code=404, detail="task not found")

        session_row = await (
            await db.execute(
                "SELECT session_id FROM sessions WHERE task_id = ? AND active = 1", (task_id,)
            )
        ).fetchone()
        if session_row is None:
            return {"session_id": None, "turns": []}

        session_id = session_row["session_id"]
        rows = await (
            await db.execute(
                "SELECT id, role, origin, route, content, created_at FROM turns "
                "WHERE session_id = ? ORDER BY created_at, id",
                (session_id,),
            )
        ).fetchall()
        return {"session_id": session_id, "turns": [dict(r) for r in rows]}

    @app.post("/api/tasks/{task_id}/claude_mode")
    async def post_claude_mode(
        task_id: str, body: ClaudeModeRequest, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        if body.mode not in VALID_CLAUDE_MODES:
            raise HTTPException(status_code=400, detail=f"invalid claude_mode: {body.mode!r}")
        try:
            await set_claude_mode(db, task_id, body.mode)
        except ServiceError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"status": "ok", "claude_mode": body.mode, "claude_mode_source": "manual"}

    async def _route_and_dispatch_text(
        db: aiosqlite.Connection,
        task_id: str,
        text: str,
        model: str | None,
        confirm_private: bool,
    ) -> dict[str, Any]:
        """Shared core of `POST .../turns`: given a task and some already-
        produced text (typed input, or a voice transcript already polished
        by the local model), runs the exact same reply/local_query/agent_task routing
        and dispatch (SPEC.md §5) -- both the text and voice endpoints call
        this so the branching logic is never duplicated. Raises the same
        `HTTPException`s (404/409) the text endpoint always has.
        """
        task_row = await (
            await db.execute(
                "SELECT id, claude_mode, project_id FROM tasks WHERE id = ?", (task_id,)
            )
        ).fetchone()
        if task_row is None:
            raise HTTPException(status_code=404, detail="task not found")

        detail = await _fetch_task_detail(db, task_id)
        task_context = _summarize_task_context(detail)

        decision = await route_input(llm_client, config, text, task_context)

        if decision.intent == RouterIntent.local_query:
            # Answered instantly from local context, never touching Claude
            # or the `turns` table (SPEC.md §5).
            answer = await answer_local_query(llm_client, config, text, task_context)
            return {
                "routed": "local_query",
                "reasoning": decision.reasoning,
                "answer": answer,
            }

        if decision.intent == RouterIntent.reply:
            thread_id, reply_to_external_id = _latest_thread_for_reply(detail)
            if thread_id is None:
                raise HTTPException(
                    status_code=409, detail="task has no thread to draft a reply into"
                )
            outbox_id = await draft_reply(db, task_id, thread_id, text, reply_to_external_id)
            return {
                "routed": "reply",
                "reasoning": decision.reasoning,
                "outbox_id": outbox_id,
                "status": "draft",
            }

        # Privacy gate (SPEC.md claude_mode): a `private` task's content must
        # never reach Claude without an explicit, per-request confirmation.
        # Routing itself (above) is a local-model call, never Claude, so it
        # runs regardless of claude_mode -- only the actual enqueue is gated.
        claude_mode = task_row["claude_mode"]
        if claude_mode == "private" and not confirm_private:
            return {
                "routed": "agent_task",
                "requires_confirmation": True,
                "reason": (
                    "This task is private — its content hasn't reached Claude yet. "
                    "Send anyway?"
                ),
            }
        if claude_mode == "private" and confirm_private:
            # The confirmation itself IS the mode change: sticky and logged
            # (service.set_claude_mode), so later turns on this task don't
            # re-prompt. auto/on_demand tasks are unaffected by
            # confirm_private either way.
            await set_claude_mode(db, task_id, "on_demand")

        # Projects (SPEC.md §7.x): a session's cwd is the assigned project's
        # real repo path if one is set, else the sandbox fallback.
        project_path = None
        if task_row["project_id"]:
            project_row = await (
                await db.execute(
                    "SELECT path FROM projects WHERE id = ?", (task_row["project_id"],)
                )
            ).fetchone()
            if project_row is not None:
                project_path = project_row["path"]
        cwd = project_path or str(Path(config.data_dir) / "sessions" / task_id)
        session_id = await agent_bridge.start_session(task_id, cwd)

        # A brand-new session has no context of its own yet -- prepend the
        # thread context to the first turn so Claude isn't asked to reason
        # about a task it's never seen (SPEC.md: "full context of each
        # thread"). Later turns rely on the session's own conversation
        # history instead of repeating this every time.
        is_first_turn = not await (
            await db.execute("SELECT 1 FROM turns WHERE session_id = ? LIMIT 1", (session_id,))
        ).fetchone()
        prompt = f"{task_context}\n\n---\n\n{text}" if is_first_turn else text

        queued_id = await turn_queue.enqueue(
            session_id,
            prompt,
            model or "sonnet",
            PermissionMode.interactive,
            origin="interactive",
            route=decision.intent.value,
        )
        return {
            "routed": "agent_task",
            "reasoning": decision.reasoning,
            "session_id": session_id,
            "queued_turn_id": queued_id,
        }

    @app.post("/api/tasks/{task_id}/turns")
    async def post_turn(
        task_id: str, body: PostTurnRequest, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        if agent_bridge is None or turn_queue is None or llm_client is None:
            # Not wired (e.g. in tests, or a read-only mirror deployment).
            # Deliberately a real 501, not a fake 200.
            raise HTTPException(
                status_code=501,
                detail=(
                    "Sending a chat turn requires create_app(..., agent_bridge=..., "
                    "turn_queue=..., llm_client=...) — see main.py."
                ),
            )
        return await _route_and_dispatch_text(
            db, task_id, body.text, body.model, body.confirm_private
        )

    # --- cross-channel correlation (SPEC.md §4.9) -----------------------------

    @app.get("/api/tasks/{task_id}/related")
    async def get_related(
        task_id: str, db: aiosqlite.Connection = Depends(get_db)
    ) -> list[dict[str, Any]]:
        return await list_related_tasks(db, task_id)

    @app.post("/api/tasks/{task_id}/related/{other_task_id}/dismiss")
    async def dismiss_related(
        task_id: str, other_task_id: str, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        await dismiss_related_suggestion(db, task_id, other_task_id)
        return {"status": "dismissed"}

    @app.post("/api/tasks/{task_id}/merge")
    async def merge_related(
        task_id: str, body: MergeRequest, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        try:
            await merge_tasks(db, [task_id, body.other_task_id], keep_task_id=task_id)
        except ServiceError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"status": "merged", "kept_task_id": task_id}

    @app.post("/api/tasks/{task_id}/done")
    async def mark_done(
        task_id: str, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        try:
            await move_to_done(db, task_id)
        except ServiceError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"status": "done"}

    @app.post("/api/tasks/{task_id}/reopen")
    async def reopen_task_endpoint(
        task_id: str, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        """Moves a task back to `status='open'`, unconditionally clearing
        `auto_closed_reason`/`auto_closed_at` (CLAUDE.md: a reopened task
        must never retain a stale auto-close audit trail) -- this is the
        Reopen action behind the task-view's "Auto-closed: <reason>" badge
        and the Settings auto-closed-tasks list (SPEC.md's vacation-mode
        section)."""
        try:
            await reopen_task(db, task_id)
        except ServiceError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"status": "open"}

    # --- projects (SPEC.md §7.x: a Claude session's real cwd) ------------------

    @app.get("/api/projects")
    async def get_projects(db: aiosqlite.Connection = Depends(get_db)) -> list[dict[str, Any]]:
        return await list_projects(db)

    @app.post("/api/projects")
    async def post_project(
        body: CreateProjectRequest, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        project_id = await create_project(db, body.name, body.path, body.description, body.hints)
        return {"id": project_id}

    @app.patch("/api/projects/{project_id}")
    async def patch_project(
        project_id: str, body: UpdateProjectRequest, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        try:
            await update_project(
                db,
                project_id,
                name=body.name,
                path=body.path,
                description=body.description,
                hints=body.hints,
            )
        except ServiceError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"status": "ok"}

    @app.delete("/api/projects/{project_id}")
    async def delete_project_endpoint(
        project_id: str, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        try:
            await delete_project(db, project_id)
        except ServiceError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"status": "ok"}

    @app.post("/api/projects/{project_id}/mute")
    async def mute_project_endpoint(
        project_id: str, body: MuteProjectRequest, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        """Vacation mode (SPEC.md): mutes this project's notification-
        worthiness until `body.muted_until`, and is the gate
        `main._maybe_auto_close_task` checks before ever auto-closing one
        of this project's tasks. A dedicated action, not folded into
        `PATCH /api/projects/{id}` -- see `MuteProjectRequest`."""
        try:
            await mute_project(db, project_id, body.muted_until)
        except ServiceError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"status": "ok", "muted_until": body.muted_until}

    @app.post("/api/projects/{project_id}/unmute")
    async def unmute_project_endpoint(
        project_id: str, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        """"Unmute now" -- clears the mute early rather than waiting for
        `muted_until` to pass on its own."""
        try:
            await unmute_project(db, project_id)
        except ServiceError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"status": "ok"}

    @app.post("/api/tasks/{task_id}/project")
    async def post_task_project(
        task_id: str, body: SetTaskProjectRequest, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        try:
            return await set_task_project(db, task_id, body.project_id)
        except ServiceError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/tasks/{task_id}/restart_session")
    async def restart_session(
        task_id: str, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        # Archives the task's current active session only -- it does NOT
        # create anything itself. The next turn submitted through
        # POST .../turns naturally creates a fresh session (AgentBridge.
        # start_session's idempotent-or-create logic, keyed off the partial
        # unique index on sessions(task_id) WHERE active=1) using whatever
        # cwd that endpoint resolves at that time (the task's currently
        # assigned project's path, or the sandbox fallback) -- see the
        # `agent_task` branch of post_turn above.
        try:
            await archive_task_session(db, task_id)
        except ServiceError as exc:
            raise HTTPException(status_code=404, detail="no active session to restart") from exc
        return {"status": "ok"}

    @app.get("/api/tasks/{task_id}/project_suggestion")
    async def get_project_suggestion(
        task_id: str, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any] | None:
        """A task legitimately having no suggestion is a normal 200 null,
        not an error -- only an unknown task_id is a 404."""
        detail = await _fetch_task_detail(db, task_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="task not found")

        task = detail["task"]
        if task["project_id"]:
            return None  # already assigned -- nothing to suggest

        projects = await list_projects(db)
        if not projects:
            return None

        # Deterministic ref/channel match first -- cheap and certain beats
        # an LLM call, and skips it entirely when it hits.
        for thread in detail["threads"]:
            matched_id = await resolve_project_for_thread(db, thread["id"])
            if matched_id is not None:
                matched = next((p for p in projects if p["id"] == matched_id), None)
                if matched is not None:
                    return {
                        "project_id": matched_id,
                        "name": matched["name"],
                        "reasoning": "matched by channel/repo",
                    }

        if llm_client is None:
            # Not wired (e.g. tests, or a read-only mirror deployment) --
            # skip straight to "no suggestion" rather than erroring.
            return None

        task_context = _summarize_task_context(detail)
        return await suggest_project(llm_client, config, task_context, projects)

    # --- reactions (SPEC.md §8, §11) --------------------------------------------
    #
    # `service.add_reaction`/`remove_reaction` already exist and handle a
    # missing sender_registry entry gracefully -- these endpoints are just
    # the HTTP surface, plus per-emoji frequency tracking (`reaction_uses`,
    # migration 0009) so the picker can show "your usual reactions" first.

    @app.post("/api/messages/{message_id}/reactions")
    async def post_reaction(
        message_id: int, body: AddReactionRequest, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        try:
            result = await add_reaction(db, message_id, body.emoji, registry)
        except ServiceError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        await _record_reaction_use(db, body.emoji)
        return result

    @app.delete("/api/messages/{message_id}/reactions/{emoji}")
    async def delete_reaction(
        message_id: int, emoji: str, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        try:
            return await remove_reaction(db, message_id, emoji, registry)
        except ServiceError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/reactions/frequent")
    async def get_frequent_reactions(
        limit: int = 6, db: aiosqlite.Connection = Depends(get_db)
    ) -> list[dict[str, Any]]:
        rows = await (
            await db.execute(
                "SELECT emoji, use_count, last_used_at FROM reaction_uses "
                "ORDER BY use_count DESC, last_used_at DESC LIMIT ?",
                (limit,),
            )
        ).fetchall()
        return [dict(r) for r in rows]

    # --- prompt inspector (SPEC.md §6) -------------------------------------------
    #
    # `prompt_components` is already populated by classify/classifier.py's
    # `fetch_few_shot_components` few-shot wiring -- this is the missing
    # read/manage surface: list, toggle-enable, delete, a live preview of the
    # assembled prompt, and a "replay against recent threads" diff. The
    # preview/replay reuse classify/classifier.py's/prompts.py's own
    # `build_classification_prompt` + few-shot-appending logic verbatim (see
    # `_build_live_classification_prompt`) so they can never drift from what
    # actually gets sent to the local model.

    @app.get("/api/prompt_components")
    async def get_prompt_components(
        prompt_name: str | None = None, db: aiosqlite.Connection = Depends(get_db)
    ) -> list[dict[str, Any]]:
        sql = (
            "SELECT id, prompt_name, kind, content, source_correction_id, enabled, "
            "version, created_at FROM prompt_components"
        )
        params: list[Any] = []
        if prompt_name is not None:
            sql += " WHERE prompt_name = ?"
            params.append(prompt_name)
        sql += " ORDER BY id"
        rows = await (await db.execute(sql, params)).fetchall()
        return [{**dict(r), "enabled": bool(r["enabled"])} for r in rows]

    @app.post("/api/prompt_components")
    async def post_prompt_component(
        body: CreatePromptComponentRequest, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        """Create a new enabled prompt component -- this is both the
        general-purpose "create" side of the inspector AND how a user
        approves a self-review proposal (SPEC.md §6): fetch proposals from
        `GET /api/self_review`, then POST each accepted one here."""
        cursor = await db.execute(
            "INSERT INTO prompt_components (prompt_name, kind, content, source_correction_id, enabled) "
            "VALUES (?, ?, ?, ?, 1)",
            (body.prompt_name, body.kind, body.content, body.source_correction_id),
        )
        await db.commit()
        return {"id": cursor.lastrowid, "status": "ok"}

    @app.patch("/api/prompt_components/{component_id}")
    async def patch_prompt_component(
        component_id: int,
        body: PromptComponentEnabledRequest,
        db: aiosqlite.Connection = Depends(get_db),
    ) -> dict[str, Any]:
        result = await db.execute(
            "UPDATE prompt_components SET enabled = ? WHERE id = ?",
            (int(body.enabled), component_id),
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="prompt component not found")
        await db.commit()
        return {"status": "ok", "id": component_id, "enabled": body.enabled}

    @app.delete("/api/prompt_components/{component_id}")
    async def delete_prompt_component(
        component_id: int, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        result = await db.execute("DELETE FROM prompt_components WHERE id = ?", (component_id,))
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="prompt component not found")
        await db.commit()
        return {"status": "ok"}

    @app.get("/api/prompt_components/preview")
    async def get_prompt_preview(
        prompt_name: str = "classifier", db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        if prompt_name != "classifier":
            # Only the classifier prompt is assembled from a real thread
            # today (the router prompt needs a live chat input, which a
            # "preview" has none of) -- an honest message, not a guess.
            return {
                "prompt_text": f"Preview is not implemented for prompt_name={prompt_name!r}."
            }
        prompt_text = await _build_live_classification_prompt(db, config)
        if prompt_text is None:
            return {"prompt_text": "No thread available yet to preview a live prompt against."}
        return {"prompt_text": prompt_text}

    @app.post("/api/prompt_components/replay")
    async def post_prompt_replay(
        body: PromptReplayRequest = PromptReplayRequest(),
        db: aiosqlite.Connection = Depends(get_db),
    ) -> list[dict[str, Any]]:
        if llm_client is None:
            raise HTTPException(
                status_code=501,
                detail="replay requires create_app(..., llm_client=...) — see main.py.",
            )

        thread_ids = body.thread_ids
        if thread_ids is None:
            thread_rows = await (
                await db.execute(
                    "SELECT id FROM threads ORDER BY last_message_at DESC LIMIT 20"
                )
            ).fetchall()
            thread_ids = [r["id"] for r in thread_rows]

        enabled_components = await fetch_few_shot_components(db, body.prompt_name)
        hypothetical_components = enabled_components
        if body.disabled_component_ids:
            exclude_placeholders = ",".join("?" for _ in body.disabled_component_ids)
            hypothetical_rows = await (
                await db.execute(
                    "SELECT content FROM prompt_components WHERE prompt_name = ? "
                    "AND kind IN ('few_shot', 'prior') AND enabled = 1 "
                    f"AND id NOT IN ({exclude_placeholders}) ORDER BY id",
                    (body.prompt_name, *body.disabled_component_ids),
                )
            ).fetchall()
            hypothetical_components = [r["content"] for r in hypothetical_rows]

        results: list[dict[str, Any]] = []
        for thread_id in thread_ids:
            thread_row = await (
                await db.execute("SELECT * FROM threads WHERE id = ?", (thread_id,))
            ).fetchone()
            if thread_row is None:
                continue
            message_rows = await (
                await db.execute(
                    "SELECT * FROM messages WHERE thread_id = ? ORDER BY ts", (thread_id,)
                )
            ).fetchall()
            clients_yaml = _read_clients_yaml(config)

            before = await classify_thread(
                llm_client, config, thread_row, message_rows, clients_yaml, enabled_components
            )
            after = await classify_thread(
                llm_client, config, thread_row, message_rows, clients_yaml, hypothetical_components
            )
            before_dict = before.model_dump(mode="json")
            after_dict = after.model_dump(mode="json")
            results.append(
                {
                    "thread_id": thread_id,
                    "before": before_dict,
                    "after": after_dict,
                    "changed": before_dict != after_dict,
                }
            )
        return results

    # --- self-review (SPEC.md §6) -----------------------------------------------

    @app.get("/api/self_review")
    async def get_self_review(db: aiosqlite.Connection = Depends(get_db)) -> list[dict[str, Any]]:
        """Runs the self-review agent on demand (a scheduled weekly run is
        future work, SPEC.md §6) and returns candidate `prompt_components`
        proposals -- never applies them. Approve one via
        `POST /api/prompt_components`."""
        if llm_client is None:
            raise HTTPException(
                status_code=501,
                detail="self-review requires create_app(..., llm_client=...) — see main.py.",
            )
        return await review_corrections(llm_client, config, db)

    # --- voice (SPEC.md §9) -------------------------------------------------------

    @app.post("/api/tasks/{task_id}/voice_message")
    async def post_voice_message(
        task_id: str,
        file: UploadFile = File(...),
        db: aiosqlite.Connection = Depends(get_db),
    ) -> dict[str, Any]:
        """"Voice as text" (SPEC.md §9): transcribe -> local-model-polish using
        thread context -> route through the EXACT SAME reply/local_query/
        agent_task dispatch a typed message uses (`_route_and_dispatch_text`)
        -- never a blind auto-send. Returns the same shape `POST .../turns`
        does, plus the raw transcript and polished text so the frontend can
        show both as an editable draft.
        """
        if agent_bridge is None or turn_queue is None or llm_client is None:
            raise HTTPException(
                status_code=501,
                detail=(
                    "Voice messages require create_app(..., agent_bridge=..., "
                    "turn_queue=..., llm_client=...) — see main.py."
                ),
            )
        task_exists = await (
            await db.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,))
        ).fetchone()
        if task_exists is None:
            raise HTTPException(status_code=404, detail="task not found")

        media_dir = Path(config.media_dir)
        media_dir.mkdir(parents=True, exist_ok=True)
        suffix = Path(file.filename or "voice.wav").suffix or ".wav"
        dest = media_dir / f"voice-{uuid.uuid4().hex[:8]}{suffix}"
        dest.write_bytes(await file.read())

        async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as http_client:
            try:
                transcript = await transcribe(http_client, config, dest)
            except STTError as exc:
                raise HTTPException(
                    status_code=502, detail=f"transcription failed: {exc}"
                ) from exc

        detail = await _fetch_task_detail(db, task_id)
        task_context = _summarize_task_context(detail)
        polished_text = await polish_voice_transcript(llm_client, config, transcript, task_context)

        result = await _route_and_dispatch_text(db, task_id, polished_text, None, False)
        return {**result, "transcript": transcript, "polished_text": polished_text}

    @app.post("/api/tasks/{task_id}/voice_reply")
    async def post_voice_reply(
        task_id: str, body: VoiceReplyRequest, db: aiosqlite.Connection = Depends(get_db)
    ) -> Response:
        """"Voice as voice" (SPEC.md §9, v2+, strictly opt-in): synthesizes
        `body.text` (e.g. a drafted outbox reply) via xtts-server and
        returns the audio bytes. Gated on `config.voice.tts_enabled` -- an
        explicit 403 with an actionable message when disabled, never a
        silent no-op."""
        if not config.voice.tts_enabled:
            raise HTTPException(
                status_code=403,
                detail=(
                    "Voice replies (text spoken in your voice via xtts) are opt-in and "
                    "disabled by default (SPEC.md §9). Set voice.tts_enabled: true in "
                    "config.yaml to enable this."
                ),
            )
        task_exists = await (
            await db.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,))
        ).fetchone()
        if task_exists is None:
            raise HTTPException(status_code=404, detail="task not found")

        try:
            audio_bytes = await synthesize(config, body.text, body.voice)
        except TTSError as exc:
            raise HTTPException(status_code=502, detail=f"speech synthesis failed: {exc}") from exc
        return Response(content=audio_bytes, media_type="audio/wav")

    # --- sources / settings (SPEC.md §8 Settings page) --------------------------

    @app.get("/api/sources")
    async def get_sources(db: aiosqlite.Connection = Depends(get_db)) -> list[dict[str, Any]]:
        rows = await (
            await db.execute(
                "SELECT id, kind, display_name, enabled, status, last_error, "
                "default_claude_mode, default_project_id, identity_json FROM sources ORDER BY id"
            )
        ).fetchall()
        result = []
        for r in rows:
            d = {**dict(r), "enabled": bool(r["enabled"])}
            d["identity"] = _parse_identity_for_display(d.pop("identity_json"))
            result.append(d)
        return result

    @app.patch("/api/sources/{source_id}")
    async def patch_source(
        source_id: str, body: UpdateSourceRequest, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        if body.default_claude_mode is not None and body.default_claude_mode not in VALID_CLAUDE_MODES:
            raise HTTPException(
                status_code=400,
                detail=f"invalid default_claude_mode: {body.default_claude_mode!r}",
            )
        existing = await (
            await db.execute("SELECT * FROM sources WHERE id = ?", (source_id,))
        ).fetchone()
        if existing is None:
            raise HTTPException(status_code=404, detail="source not found")

        fields_set = body.model_fields_set
        new_enabled = int(body.enabled) if body.enabled is not None else existing["enabled"]
        new_mode = (
            body.default_claude_mode
            if body.default_claude_mode is not None
            else existing["default_claude_mode"]
        )
        # default_project_id's valid values include None (clear it), so
        # "not provided" vs "explicitly null" must be told apart via
        # model_fields_set rather than a plain `is not None` check.
        new_project_id = (
            body.default_project_id
            if "default_project_id" in fields_set
            else existing["default_project_id"]
        )

        await db.execute(
            "UPDATE sources SET enabled = ?, default_claude_mode = ?, default_project_id = ? "
            "WHERE id = ?",
            (new_enabled, new_mode, new_project_id, source_id),
        )
        await db.commit()
        return {"status": "ok"}

    @app.get("/api/sources/kinds")
    async def get_source_kinds() -> list[dict[str, Any]]:
        """Enumerates addable source *kinds* for the "Add integration" UI
        from the real plugin manifests (SPEC.md §12), so this can never
        silently drift the way a hand-maintained UI-only list would --
        a manifest with no `collector_module`/`collector_class` (e.g. a
        future sender-only plugin) is skipped, it can't be instantiated as a
        collector. `auth`/`required_config_fields` still come from this
        module's small hand-maintained maps (manifests don't carry per-field
        credential requirements)."""
        manifests = discover_manifests([_BUILTIN_COLLECTORS_DIR, config.plugins_dir])
        return [
            {
                "kind": manifest.name,
                "auth": "oauth_device" if manifest.name in _GRAPH_KIND_SCOPES else "paste_token",
                "required_config_fields": _REQUIRED_SOURCE_CONFIG_FIELDS.get(manifest.name, []),
            }
            for _, manifest in manifests
            if manifest.collector_module and manifest.collector_class
        ]

    @app.post("/api/sources", status_code=201)
    async def post_source(
        body: CreateSourceRequest, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        """The direct "paste token(s)" path for Slack/Telegram, and the
        finalize step for a Graph-based kind once `oauth/start`+`oauth/poll`
        already produced a `token_cache_path` (SPEC.md §8/§12 "add
        integration"). Never makes a live call to the source itself --
        credentials are trusted at face value here (loud validation is only
        "is this field present and non-empty"); the daemon's next poll is
        what actually proves a token works, surfacing a bad one via
        `sources.status`/`last_error` exactly like any other source.

        `kind` is validated against the real discovered manifests (same
        source of truth as `GET /api/sources/kinds`), not just against
        `_REQUIRED_SOURCE_CONFIG_FIELDS`'s keys -- a kind with no entry in
        that hand-maintained map (e.g. `mail_imap`, `accessibility_macos`)
        is still a legitimate, addable kind, it just has no required fields
        to check here."""
        manifests = discover_manifests([_BUILTIN_COLLECTORS_DIR, config.plugins_dir])
        known_kinds = {
            manifest.name for _, manifest in manifests if manifest.collector_module and manifest.collector_class
        }
        if body.kind not in known_kinds:
            raise HTTPException(status_code=400, detail=f"unknown source kind: {body.kind!r}")
        required = _REQUIRED_SOURCE_CONFIG_FIELDS.get(body.kind, [])
        missing = [f for f in required if not body.config.get(f)]
        if missing:
            raise HTTPException(
                status_code=400,
                detail=f"{body.kind}: missing required config field(s): {', '.join(missing)}",
            )

        source_id = body.id or f"{body.kind}:{_slugify(body.display_name)}"
        existing = await (
            await db.execute("SELECT 1 FROM sources WHERE id = ?", (source_id,))
        ).fetchone()
        if existing is not None:
            raise HTTPException(status_code=409, detail=f"source already exists: {source_id!r}")

        await db.execute(
            "INSERT INTO sources (id, kind, display_name, config_json, enabled, status) "
            "VALUES (?, ?, ?, ?, 1, 'ok')",
            (source_id, body.kind, body.display_name, json.dumps(body.config)),
        )
        await db.commit()
        return {"id": source_id, "status": "ok"}

    @app.post("/api/sources/oauth/start")
    async def post_oauth_start(body: OAuthStartRequest) -> dict[str, Any]:
        """Kicks off a Microsoft device-code login (SPEC.md §3 "Mail
        (Microsoft): Graph API ... device code flow", §12 "add integration").

        Design choice (device_code identification): the raw `device_code` is
        never handed to the frontend. Instead this endpoint mints an opaque
        server-generated `flow_id`, stashes `{kind, client_id, tenant_id,
        device_code, created_at}` in `app.state.oauth_flows` (see its
        definition above), and returns `flow_id` alongside the
        user-facing fields (`user_code`, `verification_uri`, `expires_in`,
        `interval`). The frontend polls `oauth/poll` with just the
        `flow_id` -- this both avoids round-tripping a sensitive-ish value
        through the browser on every poll tick and keeps the poll endpoint's
        request body trivial.
        """
        scopes = _GRAPH_KIND_SCOPES.get(body.kind)
        if scopes is None:
            raise HTTPException(
                status_code=400,
                detail=f"kind {body.kind!r} is not a device-code/Graph-based source",
            )
        async with _oauth_client() as http_client:
            try:
                flow = await oauth_device.start_device_flow(
                    http_client, body.client_id, body.tenant_id, scopes
                )
            except oauth_device.OAuthDeviceError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

        flow_id = uuid.uuid4().hex
        app.state.oauth_flows[flow_id] = {
            "kind": body.kind,
            "client_id": body.client_id,
            "tenant_id": body.tenant_id,
            "device_code": flow["device_code"],
            "created_at": _now_iso(),
        }
        return {
            "flow_id": flow_id,
            "user_code": flow["user_code"],
            "verification_uri": flow["verification_uri"],
            "expires_in": flow["expires_in"],
            "interval": flow.get("interval", 5),
            "message": flow.get("message"),
        }

    @app.post("/api/sources/oauth/poll")
    async def post_oauth_poll(body: OAuthPollRequest) -> dict[str, Any]:
        """One non-blocking check of an in-flight device-code login started
        by `oauth/start`. Returns `{"status": "pending"}` while the user
        hasn't finished authenticating yet, `{"status": "error", "error":
        ..., "error_description": ...}` on a declined/expired/bad-code
        response (the flow is discarded either way -- the frontend must call
        `oauth/start` again to retry), or on success persists a real MSAL
        token cache (see `quietdesk.web.oauth_device.populate_msal_cache`'s
        docstring for exactly what interop this achieves with
        `quietdesk.collectors.mail_graph.acquire_token_silent`) and returns
        `{"status": "success", "client_id", "tenant_id",
        "token_cache_path"}` -- the frontend then calls `POST /api/sources`
        with `config={"client_id", "tenant_id", "token_cache_path"}` to
        finalize. This endpoint never blocks/sleeps waiting for the user;
        the frontend is what re-calls it on `interval` seconds.
        """
        flow = app.state.oauth_flows.get(body.flow_id)
        if flow is None:
            raise HTTPException(status_code=404, detail="unknown or expired oauth flow_id")

        async with _oauth_client() as http_client:
            try:
                token_response = await oauth_device.poll_device_token(
                    http_client, flow["client_id"], flow["tenant_id"], flow["device_code"]
                )
            except oauth_device.OAuthDeviceError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

        outcome = oauth_device.classify_poll_response(token_response)
        if outcome == "pending":
            return {"status": "pending"}

        del app.state.oauth_flows[body.flow_id]
        if outcome == "error":
            return {
                "status": "error",
                "error": token_response.get("error"),
                "error_description": token_response.get("error_description"),
            }

        # success -- keyed by flow_id (not source_id, which doesn't exist
        # yet: finalization via POST /api/sources happens after this call)
        # so two concurrent Graph logins never clobber each other's cache.
        token_cache_path = Path(config.data_dir) / f"graph_token_cache_{body.flow_id}.json"
        oauth_device.populate_msal_cache(
            token_cache_path,
            flow["client_id"],
            flow["tenant_id"],
            flow["device_code"],
            token_response,
        )
        return {
            "status": "success",
            "client_id": flow["client_id"],
            "tenant_id": flow["tenant_id"],
            "token_cache_path": str(token_cache_path),
        }

    # --- request a brand-new integration (SPEC.md §12 v2) -----------------------

    @app.post("/api/sources/request_integration", status_code=202)
    async def post_request_integration(
        body: RequestIntegrationRequest, db: aiosqlite.Connection = Depends(get_db)
    ) -> dict[str, Any]:
        """SPEC.md §12's v2 "add integration" button, for a collector *kind*
        that doesn't exist yet at all -- as opposed to `POST /api/sources`
        above, which only ever adds a new source *instance* of an
        already-existing kind. Spawns a real Claude Agent SDK session
        through the exact same `AgentBridge`/`PersistedSessionQueue`
        machinery every other Claude turn in this app goes through (CLAUDE.md:
        "the daemon is the only writer into Claude sessions" -- this reuses
        that one FIFO queue rather than a bespoke second path) with a prompt
        instructing it to write a new collector plugin under
        `config.plugins_dir`, never into this repo's own `src/` (see
        `_new_collector_prompt`).

        The backing `tasks` row (via `service.add_manual_item`) exists only
        to satisfy `sessions.task_id`'s NOT NULL FK and give this session a
        real, already-existing surface to watch unfold -- the normal task
        mirror UI (`GET /api/tasks/{id}/turns`) -- so no bespoke progress UI
        is needed; the response here just hands back enough ids for the
        Settings page to point the user at it.

        This returns as soon as the turn is *queued*, not once Claude is
        done writing the plugin (that can take a while and SPEC.md's queue
        is fire-and-forget from an HTTP caller's point of view, same as
        `POST /api/tasks/{id}/turns`) -- 202 Accepted, not 200/201.
        """
        if agent_bridge is None or turn_queue is None:
            raise HTTPException(
                status_code=501,
                detail=(
                    "Requesting a new integration requires create_app(..., "
                    "agent_bridge=..., turn_queue=...) — see main.py."
                ),
            )
        description = body.description.strip()
        if not description:
            raise HTTPException(status_code=400, detail="description must not be empty")

        slug = _slugify(description)[:40] or "integration"
        title = f"New integration request: {description[:80]}"
        task_id = await add_manual_item(db, title, description)

        session_id = await agent_bridge.start_session(task_id, str(_REPO_ROOT))
        prompt = _new_collector_prompt(description, config.plugins_dir, slug)
        queued_id = await turn_queue.enqueue(
            session_id,
            prompt,
            "sonnet",
            PermissionMode.interactive,
            origin="interactive",
            route="agent_task",
        )
        return {
            "task_id": task_id,
            "session_id": session_id,
            "queued_turn_id": queued_id,
            "slug": slug,
        }

    # --- SSE -------------------------------------------------------------------

    @app.get("/events")
    async def events(request: Request, db: aiosqlite.Connection = Depends(get_db)) -> StreamingResponse:
        async def stream() -> AsyncIterator[str]:
            previous = await _task_signatures(db)
            while True:
                if await request.is_disconnected():
                    break
                await asyncio.sleep(_SSE_POLL_INTERVAL_SECONDS)
                current = await _task_signatures(db)
                for tid, sig in current.items():
                    if tid not in previous:
                        yield _sse_line("task_created", tid, sig["notify"])
                    elif sig["sig"] != previous[tid]["sig"]:
                        yield _sse_line("task_updated", tid, sig["notify"])
                for tid in previous:
                    if tid not in current:
                        yield _sse_line("task_removed", tid, {})
                previous = current

        return StreamingResponse(stream(), media_type="text/event-stream")

    return app


# --- input routing helpers ---------------------------------------------------

_CONTEXT_TAIL_MESSAGES_PER_THREAD = 15
"""How many of a thread's most recent messages to include in the router's
task_context — a router decision needs recent gist, not the full thread
(that's the classifier's job, with its own char-budget handling)."""

_CONTEXT_TAIL_THREADS_LIMIT = 10
"""Caps the number of threads folded into `_summarize_task_context`'s
output (most recent by `last_message_at` win — `detail["threads"]` is
already ordered ascending by `_fetch_task_detail`, same assumption
`_latest_thread_for_reply` relies on). Before this cap, a task with many
merged threads (`merge_tasks`, SPEC.md §4.5) grew this context without
limit -- harmless against the old model's 131072-token context, but
qwen3-vl-8b-instruct's 32768-token window makes an unbounded thread count
times `_CONTEXT_TAIL_MESSAGES_PER_THREAD` lines each a real risk of
exceeding the context on a heavily-merged task. 10 threads (150 message
lines at most) keeps this block a small, bounded slice of the window even
in the worst case, matching the small-round-number style of the other caps
in this area (`_CONTEXT_TAIL_MESSAGES_PER_THREAD`, prompts.py's
`_AUTHORSHIP_TAIL_COUNT`/`_DIRECT_MENTION_CAP`)."""


def _summarize_task_context(detail: dict[str, Any] | None) -> str:
    """Builds a compact text block for the router prompt: task title/category
    plus each thread's most recent messages. Deliberately not the full
    classifier char-budget treatment (SPEC.md §4.4) — the router just needs
    enough gist to tell reply/local_query/agent_task apart.

    Caps the number of threads at `_CONTEXT_TAIL_THREADS_LIMIT` (most recent
    threads win) with an explicit "N earlier thread(s) omitted" line when the
    cap is hit -- see that constant's comment for why."""
    if detail is None:
        return ""
    task = detail["task"]
    lines = [f"Task: {task['title']} (category={task['category']}, urgency={task['urgency']})"]
    threads = detail["threads"]
    omitted_threads = max(0, len(threads) - _CONTEXT_TAIL_THREADS_LIMIT)
    if omitted_threads:
        # Honest about what got left out, same rationale as
        # prompts._build_addressing_context's omitted-mentions marker.
        lines.append(f"... [{omitted_threads} earlier thread(s) omitted for length] ...")
    for thread in threads[-_CONTEXT_TAIL_THREADS_LIMIT:]:
        lines.append(f"-- thread {thread['source']} ({thread.get('title') or 'untitled'}) --")
        tail = thread["messages"][-_CONTEXT_TAIL_MESSAGES_PER_THREAD:]
        for m in tail:
            lines.append(f"[{m['ts']}] {m['author_display'] or m['author']}: {m['text']}")
    return "\n".join(lines)


def _latest_thread_for_reply(detail: dict[str, Any] | None) -> tuple[str | None, str | None]:
    """Picks the thread to draft a reply into: the one with the most recent
    message (threads are already ordered by last_message_at from
    _fetch_task_detail), and that thread's own last message as the one being
    replied to. Returns (thread_id, reply_to_external_id), both None if the
    task has no threads/messages at all."""
    if not detail or not detail["threads"]:
        return None, None
    thread = detail["threads"][-1]
    if not thread["messages"]:
        return thread["id"], None
    return thread["id"], thread["messages"][-1]["external_id"]


# --- reactions helpers ---------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_ts(value: str) -> datetime:
    """Mirrors `main._parse_ts` -- this module doesn't import from main.py
    (see `_BUILTIN_COLLECTORS_DIR`'s comment on the same rationale: the web
    layer must not depend on the daemon entry point)."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _is_muted(muted_until: str | None, now: datetime) -> bool:
    """Mirrors `main._is_muted` (including its corrupt-value defense in
    depth -- `MuteProjectRequest` validates on write, this is a backstop,
    not the primary guard) -- see `_parse_ts`'s docstring for why this
    module doesn't import from main.py instead of duplicating the logic.
    Used by `_task_signatures` to gate the SSE notification feed's `muted`
    flag."""
    if muted_until is None:
        return False
    try:
        return _parse_ts(muted_until) > now
    except ValueError:
        return False


def _parse_identity_for_display(raw: str) -> dict[str, Any] | None:
    """Best-effort read of `sources.identity_json` (the envelope
    `main._persist_identity` writes: `{"identity": {...}, "resolved_at":
    ...}`) for the Settings "Connected as ..." line -- `None` for an
    unresolved (`'{}'`, the column default) or corrupt cache, never an
    error: this is purely informational and must never break
    `GET /api/sources`. Mirrors `_parse_ts`'s reason for not importing from
    `main.py` instead of reusing a parser there."""
    if not raw or raw == "{}":
        return None
    try:
        return json.loads(raw)["identity"]
    except Exception:  # noqa: BLE001 - informational only, never fatal
        return None


async def _record_reaction_use(db: aiosqlite.Connection, emoji: str) -> None:
    """Bumps `reaction_uses.use_count` for `emoji` (migration 0009), so the
    frequent-reactions picker (SPEC.md §8) can rank by actual usage. A tiny
    upsert, deliberately kept inline here rather than in service.py."""
    await db.execute(
        "INSERT INTO reaction_uses (emoji, use_count, last_used_at) VALUES (?, 1, ?) "
        "ON CONFLICT (emoji) DO UPDATE SET "
        "use_count = use_count + 1, last_used_at = excluded.last_used_at",
        (emoji, _now_iso()),
    )
    await db.commit()


# --- prompt inspector helpers ---------------------------------------------------

_PLACEHOLDER_CLIENTS_YAML = "clients: []\n"
"""Fallback clients.yaml text when `config.classification.clients_yaml_path`
is unset or unreadable -- classify/classifier.py's `classify_thread` always
needs a `clients_yaml` string argument, and there is no dedicated loader
function anywhere yet (owned by the classifier stream), so this module reads
the configured path directly, mirroring the documented "None or a
nonexistent path both resolve to an empty string, never an error" contract
from `config.py`'s `ClassificationConfig.clients_yaml_path` docstring."""


def _read_clients_yaml(config: AppConfig) -> str:
    path = config.classification.clients_yaml_path
    if path is None:
        return _PLACEHOLDER_CLIENTS_YAML
    try:
        text = Path(path).expanduser().read_text(encoding="utf-8")
    except OSError:
        return _PLACEHOLDER_CLIENTS_YAML
    return text or _PLACEHOLDER_CLIENTS_YAML


async def _build_live_classification_prompt(
    db: aiosqlite.Connection, config: AppConfig
) -> str | None:
    """Assembles the classifier prompt EXACTLY as `classify_thread` would for
    a representative thread (the most recently updated task's most-recently-
    active thread) -- the same `build_classification_prompt` call plus the
    same enabled-few-shot-components appending as
    `classify/classifier.py::classify_thread`, so this preview can never
    drift from what's actually sent to the local model. Returns `None` if there is no
    thread in the database yet to preview against.
    """
    task_row = await (
        await db.execute("SELECT id FROM tasks ORDER BY updated_at DESC LIMIT 1")
    ).fetchone()
    if task_row is None:
        return None

    thread_row = await (
        await db.execute(
            "SELECT th.* FROM threads th JOIN task_threads tt ON tt.thread_id = th.id "
            "WHERE tt.task_id = ? ORDER BY th.last_message_at DESC LIMIT 1",
            (task_row["id"],),
        )
    ).fetchone()
    if thread_row is None:
        return None

    message_rows = await (
        await db.execute(
            "SELECT * FROM messages WHERE thread_id = ? ORDER BY ts", (thread_row["id"],)
        )
    ).fetchall()

    clients_yaml = _read_clients_yaml(config)
    few_shot_components = await fetch_few_shot_components(db, "classifier")

    prompt = build_classification_prompt(
        thread_row["title"],
        message_rows,
        clients_yaml,
        config.classification.char_budget,
        summary=thread_row["summary"],
    )
    if few_shot_components:
        # Identical formatting to classify/classifier.py::classify_thread --
        # do not let this drift from that function's own appending logic.
        examples = "\n".join(f"- {component}" for component in few_shot_components)
        prompt += f"\n--- Learned corrections (apply if relevant) ---\n{examples}\n"
    return prompt


# --- query helpers ------------------------------------------------------------


def _sse_line(event_type: str, task_id: str, notify: dict[str, Any]) -> str:
    payload = {"type": event_type, "task_id": task_id, **notify}
    return f"data: {json.dumps(payload)}\n\n"


async def _new_counts_for_tasks(
    db: aiosqlite.Connection, task_ids: list[str]
) -> dict[str, int]:
    if not task_ids:
        return {}
    placeholders = ",".join("?" for _ in task_ids)
    rows = await (
        await db.execute(
            f"""
            SELECT tt.task_id AS task_id, COUNT(*) AS cnt
            FROM messages m
            JOIN task_threads tt ON tt.thread_id = m.thread_id
            WHERE m.seen_in_ui = 0 AND tt.task_id IN ({placeholders})
            GROUP BY tt.task_id
            """,
            task_ids,
        )
    ).fetchall()
    return {r["task_id"]: r["cnt"] for r in rows}


async def _sources_for_tasks(
    db: aiosqlite.Connection, task_ids: list[str]
) -> dict[str, list[str]]:
    if not task_ids:
        return {}
    placeholders = ",".join("?" for _ in task_ids)
    rows = await (
        await db.execute(
            f"""
            SELECT DISTINCT tt.task_id AS task_id, th.source AS source
            FROM task_threads tt JOIN threads th ON th.id = tt.thread_id
            WHERE tt.task_id IN ({placeholders})
            """,
            task_ids,
        )
    ).fetchall()
    result: dict[str, list[str]] = {}
    for r in rows:
        result.setdefault(r["task_id"], []).append(r["source"])
    return result


def _task_to_json(
    row: dict[str, Any],
    new_count: int,
    sources: list[str],
    *,
    project_name: str | None = None,
    snippet: str | None = None,
) -> dict[str, Any]:
    urgency = row["urgency"]
    environment = row["environment"]
    category = row["category"]
    return {
        "id": row["id"],
        "title": row["title"],
        "title_source": row["title_source"],
        "urgency": urgency,
        "importance": row["importance"],
        "environment": environment,
        "category": category,
        "clients_affected": json.loads(row["clients_affected_json"] or "[]"),
        "priority_source": row["priority_source"],
        "priority_score": row["priority_score"],
        "priority_dot": priority_dot(urgency, environment, category),
        "new_count": new_count,
        "sources": sources,
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "claude_mode": row["claude_mode"],
        "claude_mode_source": row["claude_mode_source"],
        "project_id": row["project_id"],
        "project_source": row["project_source"],
        "project_name": project_name,
        "snippet": snippet,
        "requires_user_decision": bool(row["requires_user_decision"]),
        "auto_closed_reason": row["auto_closed_reason"],
        "auto_closed_at": row["auto_closed_at"],
    }


async def _project_names_for_tasks(
    db: aiosqlite.Connection, task_ids: list[str]
) -> dict[str, str | None]:
    if not task_ids:
        return {}
    placeholders = ",".join("?" for _ in task_ids)
    rows = await (
        await db.execute(
            f"""
            SELECT t.id AS task_id, p.name AS project_name
            FROM tasks t LEFT JOIN projects p ON p.id = t.project_id
            WHERE t.id IN ({placeholders})
            """,
            task_ids,
        )
    ).fetchall()
    return {r["task_id"]: r["project_name"] for r in rows}


async def _snippets_for_tasks(db: aiosqlite.Connection, task_ids: list[str]) -> dict[str, str]:
    """The most recent message's text across a task's threads, truncated —
    used by the inbox list so a row previews what's actually going on
    without opening the task (SPEC.md §8 redesign)."""
    if not task_ids:
        return {}
    placeholders = ",".join("?" for _ in task_ids)
    rows = await (
        await db.execute(
            f"""
            SELECT tt.task_id AS task_id, m.text AS text, m.ts AS ts
            FROM messages m
            JOIN task_threads tt ON tt.thread_id = m.thread_id
            WHERE tt.task_id IN ({placeholders})
            ORDER BY m.ts DESC
            """,
            task_ids,
        )
    ).fetchall()
    snippets: dict[str, str] = {}
    for r in rows:
        if r["task_id"] not in snippets:
            text = (r["text"] or "").strip().replace("\n", " ")
            snippets[r["task_id"]] = text[:140]
    return snippets


async def _fetch_open_tasks(db: aiosqlite.Connection) -> list[dict[str, Any]]:
    rows = await (
        await db.execute(
            "SELECT * FROM tasks WHERE status = 'open' ORDER BY priority_score DESC, updated_at DESC"
        )
    ).fetchall()
    tasks = [dict(r) for r in rows]
    task_ids = [t["id"] for t in tasks]
    new_counts = await _new_counts_for_tasks(db, task_ids)
    sources = await _sources_for_tasks(db, task_ids)
    project_names = await _project_names_for_tasks(db, task_ids)
    snippets = await _snippets_for_tasks(db, task_ids)
    return [
        _task_to_json(
            t,
            new_counts.get(t["id"], 0),
            sources.get(t["id"], []),
            project_name=project_names.get(t["id"]),
            snippet=snippets.get(t["id"]),
        )
        for t in tasks
    ]


async def _task_signatures(db: aiosqlite.Connection) -> dict[str, dict[str, Any]]:
    """Per-open-task signature for the `/events` SSE poll, plus everything
    the client needs to decide notification-worthiness (`app.js`'s
    `crossesUrgencyThreshold`/`maybeNotify`) -- including vacation-mode
    muting (SPEC.md's vacation-mode section): `muted` is true only when the
    task's assigned project has a `muted_until` strictly in the future,
    and `requires_user_decision` carries the task's latest classification
    signal (migration 0014) so the client can still notify on a task that
    explicitly needs the user's own input EVEN while its project is muted
    -- muting suppresses routine noise, never "someone is asking you
    directly"."""
    rows = await (
        await db.execute(
            "SELECT t.id, t.updated_at, t.urgency, t.importance, t.environment, t.category, "
            "t.requires_user_decision, p.muted_until "
            "FROM tasks t LEFT JOIN projects p ON p.id = t.project_id "
            "WHERE t.status = 'open'"
        )
    ).fetchall()
    tasks = [dict(r) for r in rows]
    task_ids = [t["id"] for t in tasks]
    new_counts = await _new_counts_for_tasks(db, task_ids)
    now = datetime.now(UTC)
    result: dict[str, dict[str, Any]] = {}
    for t in tasks:
        nc = new_counts.get(t["id"], 0)
        muted = _is_muted(t["muted_until"], now)
        result[t["id"]] = {
            "sig": (t["updated_at"], nc, t["urgency"], t["environment"], t["category"], muted),
            "notify": {
                "urgency": t["urgency"],
                "importance": t["importance"],
                "environment": t["environment"],
                "category": t["category"],
                "new_count": nc,
                "muted": muted,
                "requires_user_decision": bool(t["requires_user_decision"]),
            },
        }
    return result


async def _reactions_for_messages(
    db: aiosqlite.Connection, message_ids: list[int]
) -> dict[int, list[dict[str, Any]]]:
    if not message_ids:
        return {}
    placeholders = ",".join("?" for _ in message_ids)
    rows = await (
        await db.execute(
            f"SELECT message_id, emoji, author FROM reactions "
            f"WHERE message_id IN ({placeholders}) ORDER BY id",
            message_ids,
        )
    ).fetchall()
    grouped: dict[int, dict[str, list[str]]] = {}
    for r in rows:
        grouped.setdefault(r["message_id"], {}).setdefault(r["emoji"], []).append(r["author"])
    return {
        mid: [
            {"emoji": emoji, "authors": [a for a in authors if a], "count": len(authors)}
            for emoji, authors in emojis.items()
        ]
        for mid, emojis in grouped.items()
    }


async def _read_cursors_for_threads(
    db: aiosqlite.Connection, threads: list[dict[str, Any]]
) -> dict[str, str]:
    """Resolves each thread's read cursor to a comparable `ts` string.

    `read_cursors` stores `up_to_external_id`, not a timestamp, so this looks
    up that message's `ts` within the same (source, thread_key) and returns
    thread_id -> ts. ISO-8601 strings compare correctly lexicographically
    since they're all produced the same way (see storage.ingest_message).
    """
    result: dict[str, str] = {}
    for t in threads:
        cursor_row = await (
            await db.execute(
                "SELECT up_to_external_id FROM read_cursors WHERE source = ? AND thread_key = ?",
                (t["source"], t["thread_key"]),
            )
        ).fetchone()
        if cursor_row is None:
            continue
        ts_row = await (
            await db.execute(
                "SELECT ts FROM messages WHERE source = ? AND external_id = ?",
                (t["source"], cursor_row["up_to_external_id"]),
            )
        ).fetchone()
        if ts_row is not None:
            result[t["id"]] = ts_row["ts"]
    return result


async def _fetch_task_detail(db: aiosqlite.Connection, task_id: str) -> dict[str, Any] | None:
    task_row = await (
        await db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
    ).fetchone()
    if task_row is None:
        return None
    task = dict(task_row)

    thread_rows = await (
        await db.execute(
            "SELECT th.* FROM threads th JOIN task_threads tt ON tt.thread_id = th.id "
            "WHERE tt.task_id = ? ORDER BY th.last_message_at",
            (task_id,),
        )
    ).fetchall()
    threads = [dict(r) for r in thread_rows]
    thread_ids = [t["id"] for t in threads]

    messages_by_thread: dict[str, list[dict[str, Any]]] = {tid: [] for tid in thread_ids}

    if thread_ids:
        placeholders = ",".join("?" for _ in thread_ids)
        msg_rows = await (
            await db.execute(
                f"SELECT * FROM messages WHERE thread_id IN ({placeholders}) ORDER BY ts, id",
                thread_ids,
            )
        ).fetchall()
        messages = [dict(r) for r in msg_rows]
        message_ids = [m["id"] for m in messages]
        reactions_by_message = await _reactions_for_messages(db, message_ids)
        cursor_ts_by_thread = await _read_cursors_for_threads(db, threads)

        for m in messages:
            cursor_ts = cursor_ts_by_thread.get(m["thread_id"])
            read_in_source = cursor_ts is not None and m["ts"] <= cursor_ts
            messages_by_thread[m["thread_id"]].append(
                {
                    "id": m["id"],
                    "external_id": m["external_id"],
                    "author": m["author"],
                    "author_display": m["author_display"],
                    "text": m["text"],
                    "ts": m["ts"],
                    "edited_at": m["edited_at"],
                    "deep_link": m["deep_link"],
                    "attachments": json.loads(m["attachments_json"] or "[]"),
                    "reactions": reactions_by_message.get(m["id"], []),
                    "seen_in_ui": bool(m["seen_in_ui"]),
                    "new": not bool(m["seen_in_ui"]),
                    "read_in_source": read_in_source,
                }
            )

    new_counts = await _new_counts_for_tasks(db, [task_id])
    sources = await _sources_for_tasks(db, [task_id])
    project_names = await _project_names_for_tasks(db, [task_id])

    return {
        "task": _task_to_json(
            task,
            new_counts.get(task_id, 0),
            sources.get(task_id, []),
            project_name=project_names.get(task_id),
        ),
        "threads": [
            {
                "id": t["id"],
                "source": t["source"],
                "thread_key": t["thread_key"],
                "title": t["title"],
                "title_source": t["title_source"],
                "summary": t["summary"],
                "last_message_at": t["last_message_at"],
                "messages": messages_by_thread.get(t["id"], []),
            }
            for t in threads
        ],
    }
