"""Persisted per-session FIFO turn queue (SPEC.md §1/§7).

Backed by the `turn_queue` table so it survives a daemon restart: on
startup the queue is rebuilt from SQLite, not from in-memory state. My
interactive turns and the daemon's batch updates share this one queue --
there is no "is it busy" heuristic. Within a session, turns run strictly
FIFO, one at a time; different sessions run concurrently. A configurable cap
applies only to `daemon_batch`-origin turns (SPEC.md §7: "A configurable cap
on concurrent daemon-driven batch turns ... interactive turns are never
capped") -- capping is keyed off *origin*, not `mode`, since `mode` is a
permission setting (headless/interactive) orthogonal to why a turn was
queued.

Protocol note: `turn_queue` (storage.py, migration 0001) originally had
neither `origin` nor `route`. Migrations 0002/0003 add them (additive) so
both survive a restart and can be threaded through to
`AgentBridge.send_turn(..., origin=..., route=...)` on dispatch -- an
in-memory-only map for either would not survive the crash/restart this
queue exists to survive.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

import aiosqlite

from quietdesk.config import AppConfig
from quietdesk.models import AgentBridge, PermissionMode, TurnEvent

logger = logging.getLogger(__name__)

DEFAULT_TURN_TIMEOUT_SECONDS = 600.0

EventCallback = Callable[[str, TurnEvent], Awaitable[None]]


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class PersistedSessionQueue:
    def __init__(
        self,
        conn: aiosqlite.Connection,
        bridge: AgentBridge,
        config: AppConfig,
        *,
        turn_timeout_seconds: float = DEFAULT_TURN_TIMEOUT_SECONDS,
        on_event: EventCallback | None = None,
    ) -> None:
        self._conn = conn
        self._bridge = bridge
        self._config = config
        self._turn_timeout = turn_timeout_seconds
        self._on_event = on_event

        self._running_sessions: set[str] = set()
        self._daemon_batch_running = 0
        self._dispatch_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()

    async def start(self) -> int:
        """Startup recovery, then kick off any now-pending work.

        Returns the number of rows recovered from a stuck 'running' state
        (i.e. the daemon crashed mid-turn last time).
        """
        recovered = await self.recover()
        await self._dispatch()
        return recovered

    async def recover(self) -> int:
        """Requeue rows stuck 'running' from a previous process.

        Choice made here (SPEC.md leaves this open): requeue to 'pending'
        rather than mark 'failed'. AgentBridge.send_turn's only side effect
        is chat history (turns table) plus whatever the resumed Claude
        session itself did -- there is no external send hiding behind a
        queued turn (SPEC.md's outbox is a separate, explicit-preview path)
        -- so silently losing a queued turn's intent after a crash is worse
        than the small risk of a duplicate prompt being resent into an
        already-resumable session. Returns the number of rows recovered.
        """
        cur = await self._conn.execute(
            "UPDATE turn_queue SET status = 'pending', started_at = NULL "
            "WHERE status = 'running'"
        )
        await self._conn.commit()
        return cur.rowcount or 0

    async def enqueue(
        self,
        session_id: str,
        prompt: str,
        model: str,
        mode: PermissionMode,
        *,
        origin: str = "interactive",
        route: str | None = None,
    ) -> int:
        cur = await self._conn.execute(
            "INSERT INTO turn_queue (session_id, prompt, model, mode, origin, route, status) "
            "VALUES (?, ?, ?, ?, ?, ?, 'pending')",
            (session_id, prompt, model, str(mode), origin, route),
        )
        await self._conn.commit()
        row_id = cur.lastrowid
        assert row_id is not None
        await self._dispatch()
        return row_id

    async def _dispatch(self) -> None:
        """Start every eligible pending turn (FIFO per session, capped per origin)."""
        async with self._dispatch_lock:
            cur = await self._conn.execute(
                "SELECT id, session_id, prompt, model, mode, origin, route FROM turn_queue "
                "WHERE status = 'pending' ORDER BY created_at ASC, id ASC"
            )
            rows = await cur.fetchall()

            claimed_sessions: set[str] = set()
            for row in rows:
                session_id = row["session_id"]
                if session_id in self._running_sessions or session_id in claimed_sessions:
                    continue  # one active turn per session at a time (FIFO)

                origin = row["origin"]
                if origin == "daemon_batch":
                    cap = self._config.daemon.batch_turn_concurrency
                    if self._daemon_batch_running >= cap:
                        continue  # cap applies only to daemon-driven batch turns

                await self._conn.execute(
                    "UPDATE turn_queue SET status = 'running', started_at = ? WHERE id = ?",
                    (_now(), row["id"]),
                )
                await self._conn.commit()

                self._running_sessions.add(session_id)
                claimed_sessions.add(session_id)
                if origin == "daemon_batch":
                    self._daemon_batch_running += 1

                task = asyncio.create_task(
                    self._run(
                        row["id"],
                        session_id,
                        row["prompt"],
                        row["model"],
                        row["mode"],
                        origin,
                        row["route"],
                    )
                )
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)

    async def _run(
        self,
        row_id: int,
        session_id: str,
        prompt: str,
        model: str,
        mode: str,
        origin: str,
        route: str | None,
    ) -> None:
        try:
            await asyncio.wait_for(
                self._drain(session_id, prompt, model, mode, origin, route),
                timeout=self._turn_timeout,
            )
        except TimeoutError:
            logger.error("turn_queue row %s timed out after %ss", row_id, self._turn_timeout)
            await self._finish(row_id, "failed", error="turn timed out")
        except Exception as exc:  # noqa: BLE001 - one turn's failure must never wedge the worker
            logger.exception("turn_queue row %s failed", row_id)
            await self._finish(row_id, "failed", error=str(exc))
        else:
            await self._finish(row_id, "done", error=None)
        finally:
            self._running_sessions.discard(session_id)
            if origin == "daemon_batch":
                self._daemon_batch_running -= 1
            await self._dispatch()  # free capacity/slot -> pick up the next eligible row

    async def _drain(
        self, session_id: str, prompt: str, model: str, mode: str, origin: str, route: str | None
    ) -> None:
        async for event in self._bridge.send_turn(
            session_id, prompt, model, PermissionMode(mode), origin=origin, route=route
        ):
            if self._on_event is not None:
                await self._on_event(session_id, event)

    async def _finish(self, row_id: int, status: str, *, error: str | None) -> None:
        await self._conn.execute(
            "UPDATE turn_queue SET status = ?, error = ?, finished_at = ? WHERE id = ?",
            (status, error, _now(), row_id),
        )
        await self._conn.commit()

    async def wait_idle(self) -> None:
        """Test/debug helper: wait for all currently-tracked tasks to finish."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
