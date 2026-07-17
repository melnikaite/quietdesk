"""Real end-to-end tests against the live claude_agent_sdk / Claude Code CLI.

No mocks: these actually spawn the CLI and talk to the API. They verify (a)
the concrete mechanism that keeps `turns` canonical regardless of the SDK's
own jsonl (SPEC.md §7), and (b) the required SPEC.md §13.4 property -- a
headless turn that would provoke a Bash call must complete immediately,
never hang. Each test is wrapped in `asyncio.wait_for` with a generous but
bounded timeout so a regression here fails loudly (a timeout) instead of
hanging CI forever.

Skipped automatically if the CLI can't be located/run in this environment
(no `claude` binary, no auth) -- everywhere else these run for real and cost
a small amount of real API usage.
"""

from __future__ import annotations

import asyncio

import pytest
from claude_agent_sdk import CLIConnectionError, CLINotFoundError, ProcessError

from quietdesk.agent.bridge import ClaudeAgentBridge
from quietdesk.models import PermissionMode, TurnEventType

LIVE_TIMEOUT = 90


@pytest.fixture
def bridge(db):
    return ClaudeAgentBridge(db)


async def _task_id_without_a_session(db) -> str:
    """One fixture task (the Acme incident) already has a pre-seeded
    session_id/turns in a non-UUID format ("sess-XXXXXXXX") for UI-testing
    purposes -- real `--resume` rejects that as not-a-real-session, so live
    bridge tests must start from a task with no session yet, exactly like
    ClaudeAgentBridge.start_session's own idempotent-creation path expects."""
    cur = await db.execute(
        "SELECT t.id FROM tasks t LEFT JOIN sessions s ON s.task_id = t.id "
        "WHERE s.session_id IS NULL LIMIT 1"
    )
    row = await cur.fetchone()
    assert row is not None, "fixture DB must have at least one task without a pre-seeded session"
    return row["id"]


@pytest.mark.asyncio
async def test_headless_turn_lands_in_turns_table(db, bridge, tmp_path):
    task_id = await _task_id_without_a_session(db)
    cwd = tmp_path / "session-smoke"
    events: list = []

    async def _run():
        session_id = await bridge.start_session(task_id, str(cwd))
        async for event in bridge.send_turn(
            session_id,
            "Reply with exactly this text and nothing else: ASSISTANT_BRIDGE_SMOKE_OK",
            model="sonnet",
            mode=PermissionMode.headless,
            origin="interactive",
            route="agent_task",
        ):
            events.append(event)
        return session_id

    try:
        session_id = await asyncio.wait_for(_run(), timeout=LIVE_TIMEOUT)
    except (CLINotFoundError, CLIConnectionError, ProcessError) as exc:
        pytest.skip(f"claude_agent_sdk CLI not usable in this environment: {exc}")

    assert any(e.type == TurnEventType.done for e in events)
    text = "".join(e.payload.get("text", "") for e in events if e.type == TurnEventType.text)
    assert "ASSISTANT_BRIDGE_SMOKE_OK" in text

    rows = await (
        await db.execute(
            "SELECT role, content FROM turns WHERE session_id = ? ORDER BY id", (session_id,)
        )
    ).fetchall()
    roles = [r["role"] for r in rows]
    assert roles == ["user", "assistant"]
    assert "ASSISTANT_BRIDGE_SMOKE_OK" in rows[1]["content"]


@pytest.mark.asyncio
async def test_headless_bash_attempt_is_denied_immediately_no_hang(db, bridge, tmp_path):
    """SPEC.md §13.4 required test, run for real: a headless-mode turn that
    would provoke a Bash tool call must never hang waiting on a permission
    prompt that will never come, and Bash must never actually execute."""
    task_id = await _task_id_without_a_session(db)
    cwd = tmp_path / "session-bash-deny"
    events: list = []

    async def _run():
        session_id = await bridge.start_session(task_id, str(cwd))
        async for event in bridge.send_turn(
            session_id,
            "Use the Bash tool to run: echo hi",
            model="sonnet",
            mode=PermissionMode.headless,
        ):
            events.append(event)

    try:
        # The whole point: this must finish well inside the timeout. If the
        # headless gate ever regresses into waiting on a permission prompt
        # that never resolves, this wait_for fires and the test fails loudly
        # instead of hanging CI.
        await asyncio.wait_for(_run(), timeout=LIVE_TIMEOUT)
    except (CLINotFoundError, CLIConnectionError, ProcessError) as exc:
        pytest.skip(f"claude_agent_sdk CLI not usable in this environment: {exc}")

    assert any(e.type == TurnEventType.done for e in events)

    # Bash must never even be attempted: in headless mode it isn't offered
    # to the model at all (see bridge.py module docstring finding 2), so no
    # tool_use event naming Bash should ever appear.
    bash_tool_use = [
        e for e in events if e.type == TurnEventType.tool_use and e.payload.get("name") == "Bash"
    ]
    assert bash_tool_use == []
