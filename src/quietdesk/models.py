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
    the mirror, reactions, and reply drafts still work via local Gemma and
    the source APIs only. Gemma may only *suggest* a mode change, never
    silently apply one — see `quietdesk.service.set_claude_mode`.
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
