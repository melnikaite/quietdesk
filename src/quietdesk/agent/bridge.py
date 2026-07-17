"""Concrete `AgentBridge` (see `quietdesk.models`) backed by `claude_agent_sdk`.

Adapter notes -- read this before changing anything below. `models.py`'s
`AgentBridge` protocol was written conceptually, without inspecting the real
SDK; two real-SDK behaviors meaningfully shaped this implementation and are
worth flagging for reconciliation (see the report that shipped with this
file):

1. **`can_use_tool` needs a persistent `ClaudeSDKClient`, not the stateless
   `query()` function.** `query()` accepts an `AsyncIterable[dict]` prompt so
   `can_use_tool` *can* be registered, but if that iterable is exhausted
   (e.g. a generator that yields one message and returns) the transport's
   stdin write-side closes once the prompt is drained. When the CLI later
   sends a `can_use_tool` control request back over that same channel, the
   write side is already gone and the round trip fails with `AbortError:
   Stream closed` -- confirmed live: a `curl` command denied via
   `can_use_tool` came back as a stream-closed error, not our deny message,
   when driven through `query()`. Switching to `ClaudeSDKClient` (which
   keeps the connection open independent of when the prompt iterable
   finishes) fixed this immediately and reproducibly. So: `send_turn` always
   uses `ClaudeSDKClient`, one instance per turn (turns are already
   serialized per session by `queue.py`, so there is no benefit to keeping
   a client alive across turns, and real per-turn resume via
   `ClaudeAgentOptions.resume` works cleanly).

2. **The CLI can auto-approve some tool calls without ever invoking
   `can_use_tool`.** Confirmed live: with `permission_mode="default"` and a
   `can_use_tool` callback registered that denies everything but `Read`, a
   prompt asking to run `echo hi` via Bash executed successfully and the
   callback was never called (`permission_denials=[]`, and our own call log
   stayed empty). A prompt asking to run a `curl` command *did* reach the
   callback and was denied correctly. So a "safe command" heuristic inside
   the CLI can silently short-circuit the ask-tier entirely for some Bash
   invocations, regardless of `permission_mode`/`can_use_tool`. Relying on
   the callback alone is therefore not a reliable way to guarantee "no Bash
   in headless mode" -- so in headless mode this bridge restricts
   `ClaudeAgentOptions.tools` to exactly `PermissionGate.headless_builtin_tools()`
   (currently `["Read"]`), which removes Bash (and everything else not
   allowlisted) from the model's available tools *structurally* -- it is
   never offered, so there is nothing to auto-approve or ask about. The
   `can_use_tool` callback stays wired as defense-in-depth for anything the
   `tools` restriction doesn't cover (MCP tools in particular, whose
   availability isn't governed by `tools`).

Both findings were reproduced against the live SDK/CLI in this environment
(claude-agent-sdk 0.2.121, CLI 2.1.212) before this file was written this
way -- see the smoke scripts referenced in the accompanying report.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import aiosqlite
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from quietdesk.agent.permissions import PermissionGate
from quietdesk.models import PermissionMode, TurnEvent, TurnEventType

logger = logging.getLogger(__name__)


def _tool_result_event(block: ToolResultBlock) -> TurnEvent:
    return TurnEvent(
        type=TurnEventType.tool_result,
        payload={
            "tool_use_id": block.tool_use_id,
            "content": block.content,
            "is_error": block.is_error,
        },
    )


def _map_message(message: object) -> list[TurnEvent]:
    """Map one `claude_agent_sdk` message to zero or more `TurnEvent`s.

    Message-level granularity, not token-level: each `AssistantMessage`
    arrives once its content blocks are complete. True token streaming is
    available from the SDK (`include_partial_messages=True` + `StreamEvent`
    parsing) but is deliberately not wired here -- the daemon/UI layer that
    actually needs SSE token streaming is a separate stream's job, and this
    coarser granularity is simpler to get right and to test. `ThinkingBlock`
    content, plain `SystemMessage`/`RateLimitEvent`/task-lifecycle messages
    are intentionally not mapped to a `TurnEventType` (none fits) and are
    silently skipped.
    """
    events: list[TurnEvent] = []

    if isinstance(message, AssistantMessage):
        for block in message.content:
            if isinstance(block, TextBlock):
                events.append(TurnEvent(type=TurnEventType.text, payload={"text": block.text}))
            elif isinstance(block, ToolUseBlock):
                events.append(
                    TurnEvent(
                        type=TurnEventType.tool_use,
                        payload={"id": block.id, "name": block.name, "input": block.input},
                    )
                )
            elif isinstance(block, ToolResultBlock):
                events.append(_tool_result_event(block))
        if message.error:
            events.append(TurnEvent(type=TurnEventType.error, payload={"error": message.error}))

    elif isinstance(message, UserMessage):
        content = message.content
        if isinstance(content, list):
            for block in content:
                if isinstance(block, ToolResultBlock):
                    events.append(_tool_result_event(block))

    elif isinstance(message, ResultMessage):
        if message.is_error:
            events.append(
                TurnEvent(
                    type=TurnEventType.error,
                    payload={"error": message.result or message.errors or message.subtype},
                )
            )
        events.append(
            TurnEvent(
                type=TurnEventType.done,
                payload={
                    "session_id": message.session_id,
                    "num_turns": message.num_turns,
                    "total_cost_usd": message.total_cost_usd,
                    "result": message.result,
                    "is_error": message.is_error,
                },
            )
        )

    return events


class ClaudeAgentBridge:
    """`AgentBridge` implementation backed by `claude_agent_sdk`.

    `send_turn`'s `origin`/`route` keyword-only params (see `AgentBridge` in
    models.py) fill the `turns` table's `origin`/`route` columns.
    """

    def __init__(
        self,
        conn: aiosqlite.Connection,
        permission_gate: PermissionGate | None = None,
    ) -> None:
        self._conn = conn
        self._gate = permission_gate or PermissionGate()

    # -- AgentBridge protocol -------------------------------------------------

    async def start_session(self, task_id: str, cwd: str) -> str:
        Path(cwd).mkdir(parents=True, exist_ok=True)

        cur = await self._conn.execute(
            "SELECT session_id FROM sessions WHERE task_id = ? AND active = 1", (task_id,)
        )
        row = await cur.fetchone()
        if row is not None:
            # Idempotent: a task has at most one ACTIVE session at a time
            # (partial unique index on sessions(task_id) WHERE active = 1),
            # so re-calling start_session for the same task just hands back
            # the existing session_id rather than erroring. Restarting a
            # session in a new project's cwd (SPEC.md §7.x "Projects")
            # archives the old row first (see service.archive_task_session)
            # so this lookup naturally falls through to creating a fresh one.
            return row["session_id"]

        session_id = str(uuid.uuid4())
        await self._conn.execute(
            "INSERT INTO sessions (task_id, session_id, cwd) VALUES (?, ?, ?)",
            (task_id, session_id, cwd),
        )
        await self._conn.commit()
        return session_id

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
        cwd = await self._fetch_cwd(session_id)
        is_first = await self._is_first_turn(session_id)

        await self._insert_turn(session_id, role="user", origin=origin, route=route, content=prompt)

        options = self._build_options(
            cwd=cwd, model=model, mode=mode, session_id=session_id, is_first=is_first
        )

        text_parts: list[str] = []
        last_result: ResultMessage | None = None
        try:
            async with ClaudeSDKClient(options) as client:
                await client.query(prompt)
                async for message in client.receive_response():
                    if isinstance(message, ResultMessage):
                        last_result = message
                    for event in _map_message(message):
                        if event.type == TurnEventType.text:
                            text_parts.append(event.payload.get("text", ""))
                        yield event
        except Exception as exc:  # noqa: BLE001 - surface as a TurnEvent, never let a turn wedge the queue
            logger.exception("send_turn failed for session %s", session_id)
            yield TurnEvent(type=TurnEventType.error, payload={"error": str(exc)})
            yield TurnEvent(
                type=TurnEventType.done, payload={"session_id": session_id, "is_error": True}
            )
            final_text = "".join(text_parts) or f"[bridge error: {exc}]"
            await self._insert_turn(
                session_id, role="assistant", origin=origin, route=route, content=final_text
            )
            return

        final_text = "".join(text_parts)
        if not final_text and last_result is not None:
            final_text = last_result.result or ""
        await self._insert_turn(
            session_id, role="assistant", origin=origin, route=route, content=final_text
        )

    async def resume(self, session_id: str) -> None:
        """Validate that a session can be resumed.

        There's no long-lived SDK connection to "reattach" to -- each turn
        opens a fresh `ClaudeSDKClient` and resumes via
        `ClaudeAgentOptions.resume=session_id` (see `send_turn`), so real
        resume-by-session_id happens there regardless of whether this was
        called first. This method exists for the daemon's startup path: it
        confirms the session is known and its working directory still
        exists (recreating it if not), so a stale/missing session fails
        fast here rather than mid-turn.
        """
        await self._fetch_cwd(session_id)  # raises if unknown

    # -- internals -------------------------------------------------------------

    def _make_can_use_tool(self, mode: PermissionMode):
        async def can_use_tool(tool_name: str, tool_input: dict, _context: object):
            decision = await self._gate.decide(tool_name, tool_input, mode)
            if decision.allow:
                return PermissionResultAllow()
            return PermissionResultDeny(message=decision.reason, interrupt=False)

        return can_use_tool

    def _build_options(
        self, *, cwd: str, model: str, mode: PermissionMode, session_id: str, is_first: bool
    ) -> ClaudeAgentOptions:
        kwargs: dict = dict(
            cwd=cwd,
            model=model,
            # We gate every call ourselves via can_use_tool; "default" is the
            # only mode that reliably invokes it (bypassPermissions/acceptEdits
            # shadow it; dontAsk denies before it's ever consulted).
            permission_mode="default",
            # Isolate each task session from this machine's own dev-environment
            # settings (global CLAUDE.md, skills, agents) -- a per-task
            # assistant session should not inherit unrelated developer tooling.
            setting_sources=[],
            can_use_tool=self._make_can_use_tool(mode),
        )
        if mode == PermissionMode.headless:
            # Structural denial, not just callback denial -- see module
            # docstring finding (2).
            kwargs["tools"] = self._gate.headless_builtin_tools()
        if is_first:
            kwargs["session_id"] = session_id
        else:
            kwargs["resume"] = session_id
        return ClaudeAgentOptions(**kwargs)

    async def _fetch_cwd(self, session_id: str) -> str:
        cur = await self._conn.execute(
            "SELECT cwd FROM sessions WHERE session_id = ?", (session_id,)
        )
        row = await cur.fetchone()
        if row is None:
            raise ValueError(f"Unknown session_id: {session_id!r}")
        cwd = row["cwd"]
        Path(cwd).mkdir(parents=True, exist_ok=True)
        return cwd

    async def _is_first_turn(self, session_id: str) -> bool:
        cur = await self._conn.execute(
            "SELECT 1 FROM turns WHERE session_id = ? LIMIT 1", (session_id,)
        )
        return (await cur.fetchone()) is None

    async def _insert_turn(
        self, session_id: str, *, role: str, origin: str, route: str | None, content: str
    ) -> None:
        await self._conn.execute(
            "INSERT INTO turns (session_id, role, origin, route, content) VALUES (?, ?, ?, ?, ?)",
            (session_id, role, origin, route, content),
        )
        await self._conn.commit()
