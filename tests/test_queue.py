"""Tests for PersistedSessionQueue: FIFO-per-session ordering, the
daemon_batch concurrency cap, and startup recovery of stuck 'running' rows
(SPEC.md §1/§7). The underlying AgentBridge is mocked here -- this is queue
logic, not SDK behavior (that's covered live in test_bridge_live.py).
"""

from __future__ import annotations

import asyncio

import pytest

from quietdesk.agent.queue import PersistedSessionQueue
from quietdesk.config import AppConfig
from quietdesk.models import PermissionMode, TurnEvent, TurnEventType


class FakeBridge:
    """Records call order/concurrency; each send_turn blocks for a fixed
    delay so tests can assert about interleaving."""

    def __init__(self, delay: float = 0.05):
        self.delay = delay
        self.started: list[str] = []  # prompts, in the order send_turn was invoked
        self.finished: list[str] = []
        self.calls: list[tuple[str, str | None]] = []  # (origin, route) per send_turn call
        self.max_concurrent = 0
        self._concurrent = 0

    async def start_session(self, task_id: str, cwd: str) -> str:
        raise NotImplementedError

    async def send_turn(self, session_id, prompt, model, mode, *, origin="interactive", route=None):
        self.started.append(prompt)
        self.calls.append((origin, route))
        self._concurrent += 1
        self.max_concurrent = max(self.max_concurrent, self._concurrent)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self._concurrent -= 1
        self.finished.append(prompt)
        yield TurnEvent(type=TurnEventType.done, payload={})

    async def resume(self, session_id: str) -> None:
        raise NotImplementedError


async def _seed_session(db, session_id: str) -> None:
    """Create a dedicated task + session row for a test session_id.

    Each session needs its own task_id (sessions.task_id is the table's
    PK), so this mints a fresh task per session rather than reusing one of
    the fixture DB's fixed set of tasks.
    """
    task_id = f"task-for-{session_id}"
    await db.execute("INSERT INTO tasks (id, title) VALUES (?, ?)", (task_id, session_id))
    await db.execute(
        "INSERT INTO sessions (task_id, session_id, cwd) VALUES (?, ?, ?)",
        (task_id, session_id, "/tmp/whatever"),
    )
    await db.commit()


@pytest.mark.asyncio
async def test_fifo_ordering_within_a_session(db):
    session_id = "sess-fifo"
    await _seed_session(db, session_id)

    bridge = FakeBridge(delay=0.05)
    queue = PersistedSessionQueue(db, bridge, AppConfig())

    await queue.enqueue(session_id, "first", "sonnet", PermissionMode.interactive)
    await queue.enqueue(session_id, "second", "sonnet", PermissionMode.interactive)
    await queue.enqueue(session_id, "third", "sonnet", PermissionMode.interactive)

    await queue.wait_idle()

    assert bridge.started == ["first", "second", "third"]
    assert bridge.finished == ["first", "second", "third"]
    # Never more than one turn active at once for this session.
    assert bridge.max_concurrent == 1

    rows = await (
        await db.execute(
            "SELECT status FROM turn_queue WHERE session_id = ? ORDER BY id", (session_id,)
        )
    ).fetchall()
    assert [r["status"] for r in rows] == ["done", "done", "done"]


@pytest.mark.asyncio
async def test_different_sessions_run_concurrently(db):
    await _seed_session(db, "sess-a")
    await _seed_session(db, "sess-b")

    bridge = FakeBridge(delay=0.05)
    queue = PersistedSessionQueue(db, bridge, AppConfig())

    await queue.enqueue("sess-a", "a1", "sonnet", PermissionMode.interactive)
    await queue.enqueue("sess-b", "b1", "sonnet", PermissionMode.interactive)

    await queue.wait_idle()

    assert bridge.max_concurrent == 2


@pytest.mark.asyncio
async def test_daemon_batch_concurrency_cap(db):
    session_ids = [f"sess-batch-{i}" for i in range(6)]
    for sid in session_ids:
        await _seed_session(db, sid)

    config = AppConfig()
    config.daemon.batch_turn_concurrency = 2
    bridge = FakeBridge(delay=0.08)
    queue = PersistedSessionQueue(db, bridge, config)

    for i, sid in enumerate(session_ids):
        await queue.enqueue(
            sid, f"batch-{i}", "sonnet", PermissionMode.headless, origin="daemon_batch"
        )

    await queue.wait_idle()

    assert bridge.max_concurrent <= 2
    assert len(bridge.finished) == 6


@pytest.mark.asyncio
async def test_interactive_turns_are_never_capped_by_batch_cap(db):
    session_ids = [f"sess-int-{i}" for i in range(5)]
    for sid in session_ids:
        await _seed_session(db, sid)

    config = AppConfig()
    config.daemon.batch_turn_concurrency = 1
    bridge = FakeBridge(delay=0.08)
    queue = PersistedSessionQueue(db, bridge, config)

    for i, sid in enumerate(session_ids):
        await queue.enqueue(
            sid, f"interactive-{i}", "sonnet", PermissionMode.interactive, origin="interactive"
        )

    await queue.wait_idle()

    # All 5 interactive turns (different sessions) should run concurrently,
    # well above the daemon_batch cap of 1.
    assert bridge.max_concurrent == 5


@pytest.mark.asyncio
async def test_startup_recovery_requeues_stuck_running_rows(db):
    session_id = "sess-crashed"
    await _seed_session(db, session_id)

    # Simulate a row left 'running' by a daemon that crashed mid-turn.
    await db.execute(
        "INSERT INTO turn_queue (session_id, prompt, model, mode, origin, status, started_at) "
        "VALUES (?, 'stuck prompt', 'sonnet', 'headless', 'daemon_batch', 'running', "
        "'2020-01-01T00:00:00.000000Z')",
        (session_id,),
    )
    await db.commit()

    bridge = FakeBridge(delay=0.01)
    queue = PersistedSessionQueue(db, bridge, AppConfig())

    recovered = await queue.recover()
    assert recovered == 1

    row = await (
        await db.execute(
            "SELECT status, started_at FROM turn_queue WHERE session_id = ?", (session_id,)
        )
    ).fetchone()
    assert row["status"] == "pending"
    assert row["started_at"] is None

    # And start() should then actually pick it up and run it to completion.
    await queue.start()
    await queue.wait_idle()

    assert bridge.finished == ["stuck prompt"]
    row = await (
        await db.execute("SELECT status FROM turn_queue WHERE session_id = ?", (session_id,))
    ).fetchone()
    assert row["status"] == "done"


@pytest.mark.asyncio
async def test_origin_and_route_are_threaded_through_to_the_bridge(db):
    """turn_queue tracks origin (for the concurrency cap) and route (for the
    turns table / UI route chip) -- both must actually reach
    AgentBridge.send_turn on dispatch, not just sit unused in the row."""
    session_id = "sess-origin-route"
    await _seed_session(db, session_id)

    bridge = FakeBridge(delay=0.01)
    queue = PersistedSessionQueue(db, bridge, AppConfig())

    await queue.enqueue(
        session_id, "reply please", "sonnet", PermissionMode.interactive,
        origin="interactive", route="reply",
    )
    await queue.enqueue(
        session_id, "batch update", "sonnet", PermissionMode.headless,
        origin="daemon_batch", route=None,
    )
    await queue.wait_idle()

    assert bridge.calls == [("interactive", "reply"), ("daemon_batch", None)]


@pytest.mark.asyncio
async def test_recovered_row_preserves_origin_and_route_on_redispatch(db):
    session_id = "sess-crashed-route"
    await _seed_session(db, session_id)

    await db.execute(
        "INSERT INTO turn_queue (session_id, prompt, model, mode, origin, route, status, started_at) "
        "VALUES (?, 'stuck', 'sonnet', 'headless', 'daemon_batch', 'agent_task', 'running', "
        "'2020-01-01T00:00:00.000000Z')",
        (session_id,),
    )
    await db.commit()

    bridge = FakeBridge(delay=0.01)
    queue = PersistedSessionQueue(db, bridge, AppConfig())
    await queue.start()
    await queue.wait_idle()

    assert bridge.calls == [("daemon_batch", "agent_task")]


@pytest.mark.asyncio
async def test_turn_timeout_marks_row_failed_without_wedging_queue(db):
    session_id = "sess-timeout"
    await _seed_session(db, session_id)

    class HangingBridge(FakeBridge):
        async def send_turn(self, session_id, prompt, model, mode, *, origin="interactive", route=None):
            await asyncio.sleep(10)
            yield TurnEvent(type=TurnEventType.done, payload={})

    bridge = HangingBridge()
    queue = PersistedSessionQueue(db, bridge, AppConfig(), turn_timeout_seconds=0.05)

    await queue.enqueue(session_id, "will hang", "sonnet", PermissionMode.interactive)
    await queue.wait_idle()

    row = await (
        await db.execute(
            "SELECT status, error FROM turn_queue WHERE session_id = ?", (session_id,)
        )
    ).fetchone()
    assert row["status"] == "failed"
    assert "timed out" in row["error"]

    # The session must not be wedged -- a subsequent turn for the same
    # session should still be able to run.
    await queue.enqueue(session_id, "after timeout", "sonnet", PermissionMode.interactive)
    await queue.wait_idle()
