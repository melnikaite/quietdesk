"""Frozen contracts shared by collectors, senders, the classifier/router, and the agent layer.

Every parallel stream in SPEC.md §13 builds against this file. Changing a
protocol here after streams have started requires updating all of them.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime
from enum import StrEnum
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field


# --- Classification -----------------------------------------------------


class Environment(StrEnum):
    demo = "demo"
    prod = "prod"
    unknown = "unknown"


class Category(StrEnum):
    question = "question"
    incident = "incident"
    fyi = "fyi"
    action_required = "action_required"
    spam = "spam"
    unknown = "unknown"
    """Repair-loop fallback only (SPEC.md §4.8) — never a real LLM target label."""


class PrioritySource(StrEnum):
    auto = "auto"
    manual = "manual"


class ClaudeMode(StrEnum):
    """How much a task's content is allowed to reach Claude (cloud).

    `auto`: the daemon pushes batch updates and creates a session on its
    own. `on_demand` (the global default): a session exists only once the
    user has explicitly written to the task — also avoids a session per
    FYI thread. `private`: task content NEVER reaches Claude; classification,
    the mirror, reactions, and reply drafts still work via the local model
    and the source APIs only. The local model may only *suggest* a mode
    change, never silently apply one — see `quietdesk.service.set_claude_mode`.
    """

    auto = "auto"
    on_demand = "on_demand"
    private = "private"


class Classification(BaseModel):
    title: str
    urgency: int = Field(ge=1, le=3)
    importance: int = Field(ge=1, le=3)
    clients_affected: list[str] = []
    environment: Environment
    category: Category
    resolved_by_other: bool = False
    """Vacation mode (CLAUDE.md, migration 0013): the thread's most recent
    activity indicates the matter was already resolved/handled by someone
    OTHER than the local user (explicit resolution language -- "fixed",
    "done", "closing this", "all set" -- said by someone who isn't the
    user). An LLM judgment call, grounded by the deterministic
    mentions_me/from_me facts `classify/prompts.py` feeds into the prompt,
    but never itself collector-computed. Only ever consulted for
    auto-close when `requires_user_decision` is False AND the task's
    project is currently muted (see `main._maybe_auto_close_task`) --
    never a general-purpose "mark done" signal."""
    requires_user_decision: bool = False
    """Someone explicitly asked the LOCAL USER PERSONALLY (by name/@mention,
    or in a 1:1 DM/direct email) to decide, confirm, approve, or verify
    something. Hard override: when both this and `resolved_by_other` could
    apply, `requires_user_decision=True` wins and the task must NEVER be
    auto-closed -- it's held, visibly, for after the user returns (see
    `main._maybe_auto_close_task`). Also overrides vacation-mode
    notification muting (SPEC.md's vacation-mode section) -- muting
    suppresses routine noise, not "someone is asking you directly"."""


class RouterIntent(StrEnum):
    reply = "reply"
    local_query = "local_query"
    agent_task = "agent_task"


class RouterDecision(BaseModel):
    intent: RouterIntent
    reasoning: str | None = None


# --- Messages, attachments, reactions -----------------------------------


class Attachment(BaseModel):
    kind: Literal["image", "audio", "file"]
    url: str | None = None
    local_path: str | None = None
    mime_type: str | None = None


class MentionKind(StrEnum):
    """How directly a message addresses the local user -- computed by the
    collector from platform-native data (mention entities, To/Cc headers,
    DM-vs-group context), never inferred by the LLM from raw text. `direct`:
    an explicit @mention/To of the user, or any message in a 1:1 DM/thread.
    `cc`: the user is a bystander (email Cc, a broadcast @channel/@here that
    is NOT a personal mention -- see IncomingMessage.mentions_me). `none`:
    no addressing signal found. `IncomingMessage.mentions_me` is `None`
    instead of one of these when the collector doesn't compute this at all
    yet -- kept distinct from `none` so prompt-building can stay neutral on
    "unknown" rather than treating it as "confirmed not addressed"."""

    direct = "direct"
    cc = "cc"
    none = "none"


class SourceIdentity(BaseModel):
    """The local user's own identity on one `sources` row, as resolved by
    that collector's `whoami()` (see Collector protocol below) and cached
    in `sources.identity_json`. Shape is deliberately generic across
    platforms: `external_id` is whatever a mention/author-id comparison
    needs to match against (a Slack/Telegram/Graph user id, or a
    configured mailbox address for IMAP), `handles` covers any additional
    strings worth matching in mention text (a Telegram @username, a
    display name) beyond the bare id."""

    external_id: str
    display_name: str | None = None
    handles: list[str] = []


class ReactionSummary(BaseModel):
    """Current-state snapshot as read during a poll, not a delta.

    Collectors re-poll a rolling window of recent messages (see
    Collector.poll) because reactions and edits arrive as changes to
    already-collected messages, not as new ones; storage.py diffs this
    snapshot against what's on record to detect additions/removals.
    """

    emoji: str
    authors: list[str] = []
    count: int | None = None


class IncomingMessage(BaseModel):
    source: str
    """Source id matching a row in the `sources` table, e.g. "slack:enneo"."""

    external_id: str
    thread_key: str
    author: str
    author_display: str | None = None
    text: str
    ts: datetime
    edited_at: datetime | None = None
    deep_link: str | None = None
    reply_to_external_id: str | None = None
    attachments: list[Attachment] = []
    reactions: list[ReactionSummary] = []
    mentions_me: MentionKind | None = None
    """Deterministic, collector-computed (see MentionKind) -- never set by
    the classifier. `None` means this collector doesn't compute the signal
    yet, not "confirmed not addressed"."""
    from_me: bool | None = None
    """Whether the local user authored this message -- collector-computed
    from `SourceIdentity.external_id`/`handles` vs `IncomingMessage.author`.
    `None` has the same "not computed yet" meaning as `mentions_me`."""
    raw: dict = {}


# --- Plugin manifest ------------------------------------------------------


class ReactionSupport(StrEnum):
    any = "any"
    fixed_set = "fixed_set"
    none = "none"


class PluginManifest(BaseModel):
    name: str
    version: str
    protocol_version: str
    reactions: ReactionSupport = ReactionSupport.none
    fixed_reactions: list[str] = []
    voice_attachments: bool = False
    read_cursor: bool = False
    identity: bool = False
    """Whether this collector implements the optional `whoami()` method
    (see Collector protocol) -- mirrors `read_cursor`'s capability-flag
    pattern. `False` (the default) means "no whoami" for collectors with no
    stable per-platform identity to resolve (fallback/synthetic
    collectors); callers must check this flag (or duck-type
    `hasattr(collector, "whoami")`) before calling it, since it is NOT part
    of the required `Collector` protocol below."""
    platforms: list[Literal["macos", "windows", "linux"]] = [
        "macos",
        "windows",
        "linux",
    ]

    # --- Dynamic-loader wiring (SPEC.md §12) --------------------------------
    # Additive, optional fields: a manifest with neither set can still be
    # parsed/inspected by anything that predates the loader (e.g. a future
    # Settings-UI manifest reader), it just can't be handed to
    # `quietdesk.plugins.loader.instantiate_collector`. `collector_module` is
    # an importable dotted path (`quietdesk.collectors.slack`) OR a
    # filesystem path to a `.py` file for out-of-package user plugins;
    # `collector_class`/`sender_class` are the class names within that
    # module. See `quietdesk.plugins.loader.load_collector_class`.
    collector_module: str | None = None
    collector_class: str | None = None
    sender_module: str | None = None
    sender_class: str | None = None


# --- Collector / Sender protocols ----------------------------------------


@runtime_checkable
class Collector(Protocol):
    source_id: str
    manifest: PluginManifest

    async def poll(self) -> list[IncomingMessage]:
        """Return new and recently-changed messages (see ReactionSummary)."""
        ...

    # `whoami() -> SourceIdentity` is a deliberately OPTIONAL, NOT a
    # required protocol member -- a collector implements it and sets
    # `manifest.identity = True` only when the platform has a stable
    # "who owns this token" identity to resolve (Slack `auth.test`,
    # Telegram `get_me()`, Microsoft Graph `/me`). Adding it here as a
    # required method would force every fallback/synthetic collector to
    # implement a meaningless no-op. Callers check `manifest.identity`
    # (mirroring how `mark_read` callers check `manifest.read_cursor`)
    # before calling `getattr(collector, "whoami")`.


@runtime_checkable
class Sender(Protocol):
    source_id: str
    manifest: PluginManifest

    async def send_reply(
        self, thread_key: str, text: str, reply_to_external_id: str | None
    ) -> str:
        """Send text into the thread; never touches source read-state. Returns the sent message's external_id."""
        ...

    async def send_voice(
        self, thread_key: str, audio_path: str, reply_to_external_id: str | None
    ) -> str:
        ...

    async def add_reaction(self, message_external_id: str, emoji: str) -> None: ...

    async def remove_reaction(self, message_external_id: str, emoji: str) -> None: ...

    async def mark_read(self, thread_key: str, up_to_external_id: str) -> None:
        """Explicit read-cursor call. Never invoked implicitly, never bundled with send_reply."""
        ...


# --- Agent bridge ----------------------------------------------------------


class PermissionMode(StrEnum):
    headless = "headless"
    interactive = "interactive"


class TurnEventType(StrEnum):
    text = "text"
    tool_use = "tool_use"
    tool_result = "tool_result"
    permission_request = "permission_request"
    error = "error"
    done = "done"


class TurnEvent(BaseModel):
    type: TurnEventType
    payload: dict = {}


@runtime_checkable
class AgentBridge(Protocol):
    """Wraps the underlying agent SDK so it can be swapped for another vendor's
    without touching the rest of the app. claude-agent-sdk is the only
    implementation for now; jsonl session files are that implementation's
    detail, not the canonical chat history (see `turns` table in storage.py).
    """

    async def start_session(self, task_id: str, cwd: str) -> str:
        """Returns a new session_id."""
        ...

    async def send_turn(
        self,
        session_id: str,
        prompt: str,
        model: str,
        mode: PermissionMode,
        *,
        origin: str = "interactive",
        route: str | None = None,
    ) -> AsyncIterator[TurnEvent]:
        """`origin` ("interactive" | "daemon_batch") and `route` (reply |
        local_query | agent_task | None) are recorded on the `turns` row this
        call produces — the queue's per-origin concurrency cap (SPEC.md §7)
        and the UI's route chip both key off them. Keyword-only with
        defaults so a caller matching the historical 4-positional-arg shape
        still works.
        """
        ...

    async def resume(self, session_id: str) -> None: ...
