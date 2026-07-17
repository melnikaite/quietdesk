"""Tests for `POST /api/sources/request_integration` (SPEC.md §12 v2 "add
integration" for a brand-new collector *kind*, as opposed to
`POST /api/sources`'s "add a new instance of an existing kind" -- see
tests/test_api_sources.py for that one).

Uses fakes for AgentBridge/turn_queue, same convention as
`tests/test_web_turns.py`, so this proves the *wiring* (a real task backs
the session, the prompt references the real plugins_dir/description, the
turn is queued through the exact same queue every other Claude turn uses)
fast and deterministically. The real end-to-end path -- an actual Claude
Agent SDK session writing a real, loadable collector plugin file -- is
proven live in tests/test_request_integration_live.py, which auto-skips if
the CLI isn't usable in this environment (same convention as
tests/test_bridge_live.py).
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from quietdesk.config import AppConfig
from quietdesk.models import PermissionMode
from quietdesk.web.app import create_app
from scripts.generate_fixtures import main as generate_fixtures_main


class FakeAgentBridge:
    """Mirrors `tests/test_web_turns.py`'s `FakeAgentBridge` exactly:
    `start_session` is in-memory only (no DB writes), `send_turn` must never
    be called directly by the endpoint under test (it dispatches turns via
    the queue, never the bridge)."""

    def __init__(self):
        self.start_session_calls: list[tuple[str, str]] = []
        self._counter = 0

    async def start_session(self, task_id: str, cwd: str) -> str:
        self.start_session_calls.append((task_id, cwd))
        self._counter += 1
        return f"fake-session-{self._counter}"

    async def send_turn(self, *args, **kwargs):
        raise NotImplementedError(
            "the endpoint dispatches turns via the queue, not the bridge directly"
        )

    async def resume(self, session_id: str) -> None:
        return None


class FakeTurnQueue:
    def __init__(self):
        self.enqueued: list[dict] = []
        self._next_id = 0

    async def enqueue(self, session_id, prompt, model, mode, *, origin="interactive", route=None):
        self._next_id += 1
        self.enqueued.append(
            {
                "session_id": session_id,
                "prompt": prompt,
                "model": model,
                "mode": mode,
                "origin": origin,
                "route": route,
            }
        )
        return self._next_id


@pytest.fixture()
def make_client(tmp_path: Path):
    import asyncio

    opened: list[TestClient] = []

    def _factory():
        db_path = tmp_path / f"test-{len(opened)}.db"
        asyncio.run(generate_fixtures_main(db_path, reset=True))
        config = AppConfig(data_dir=tmp_path)
        bridge = FakeAgentBridge()
        queue = FakeTurnQueue()
        app = create_app(config, db_path, agent_bridge=bridge, turn_queue=queue)
        client = TestClient(app)
        client.__enter__()
        client.bridge = bridge
        client.queue = queue
        client.db_path = db_path
        client.config = config
        opened.append(client)
        return client

    yield _factory
    for c in opened:
        c.__exit__(None, None, None)


def test_request_integration_happy_path(make_client):
    client = make_client()
    description = "a collector for Discord DMs using discord.py"
    resp = client.post("/api/sources/request_integration", json={"description": description})
    assert resp.status_code == 202
    body = resp.json()
    assert body["task_id"]
    assert body["session_id"] == "fake-session-1"
    assert body["queued_turn_id"] == 1
    assert re.fullmatch(r"[a-z0-9-]+", body["slug"])

    # A real `tasks` row backs the session (sessions.task_id's NOT NULL FK)
    # and is what makes the normal task-mirror UI a real "watch it work"
    # surface for this session -- no bespoke progress UI needed.
    conn = sqlite3.connect(client.db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT title FROM tasks WHERE id = ?", (body["task_id"],)).fetchone()
    corrections = conn.execute(
        "SELECT after_json FROM corrections WHERE task_id = ? AND kind = 'manual_item'",
        (body["task_id"],),
    ).fetchone()
    conn.close()
    assert "Discord" in row["title"]
    assert description in corrections["after_json"]

    # bridge.start_session got the real repo checkout as cwd (so Claude can
    # read collectors/base.py etc. for reference), not a per-task sandbox.
    assert len(client.bridge.start_session_calls) == 1
    called_task_id, cwd = client.bridge.start_session_calls[0]
    assert called_task_id == body["task_id"]
    assert (Path(cwd) / "src" / "quietdesk" / "collectors" / "base.py").is_file()
    assert (Path(cwd) / "CLAUDE.md").is_file()

    # The queued prompt references the user's own description, the real
    # plugins_dir, and is dispatched through the exact same queue/mode every
    # other interactive Claude turn uses -- never headless (headless
    # structurally strips Write/Bash, which this task needs to write files).
    assert len(client.queue.enqueued) == 1
    enqueued = client.queue.enqueued[0]
    assert enqueued["session_id"] == "fake-session-1"
    assert description in enqueued["prompt"]
    assert str(client.config.plugins_dir) in enqueued["prompt"]
    assert "src/" in enqueued["prompt"]  # told not to modify it
    assert enqueued["mode"] == PermissionMode.interactive
    assert enqueued["origin"] == "interactive"
    assert enqueued["route"] == "agent_task"


def test_request_integration_empty_description_400(make_client):
    client = make_client()
    resp = client.post("/api/sources/request_integration", json={"description": "   "})
    assert resp.status_code == 400
    client_no_calls = client.bridge.start_session_calls
    assert client_no_calls == []


def test_request_integration_501_when_not_wired(tmp_path: Path):
    import asyncio

    db_path = tmp_path / "test.db"
    asyncio.run(generate_fixtures_main(db_path, reset=True))
    config = AppConfig(data_dir=tmp_path)
    app = create_app(config, db_path)  # no agent_bridge/turn_queue passed
    with TestClient(app) as client:
        resp = client.post("/api/sources/request_integration", json={"description": "x"})
        assert resp.status_code == 501


def test_request_integration_distinct_slugs_across_calls(make_client):
    """Two different requests must not collide on the same plugins_dir
    subdirectory (each becomes its own <slug>/ under config.plugins_dir)."""
    client = make_client()
    r1 = client.post(
        "/api/sources/request_integration", json={"description": "a Discord DM collector"}
    ).json()
    r2 = client.post(
        "/api/sources/request_integration", json={"description": "a Mastodon mentions collector"}
    ).json()
    assert r1["slug"] != r2["slug"]
    assert r1["task_id"] != r2["task_id"]
