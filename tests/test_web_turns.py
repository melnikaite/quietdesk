"""Tests for the wired-up `POST /api/tasks/{id}/turns` endpoint (main.py's
integration of web/app.py with the router/queue/bridge). Uses fakes for
`AgentBridge`/`PersistedSessionQueue`/`LLMClient` so this is fast and
deterministic -- the real end-to-end path (router -> queue -> live Claude
turn) was verified manually against the actual LocalAI + Claude Agent SDK
during synthesis; see the synthesis report.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from quietdesk.config import AppConfig
from quietdesk.web.app import create_app
from scripts.generate_fixtures import main as generate_fixtures_main


class FakeLLMClient:
    """Returns a canned RouterDecision JSON regardless of prompt content."""

    def __init__(self, intent: str, reasoning: str = "fake"):
        self._response = json.dumps({"intent": intent, "reasoning": reasoning})
        self.calls: list[list[dict]] = []

    async def chat(self, messages: list[dict[str, str]]) -> str:
        self.calls.append(messages)
        return self._response


class FakeAgentBridge:
    def __init__(self):
        self._sessions: dict[str, str] = {}
        self._counter = 0

    async def start_session(self, task_id: str, cwd: str) -> str:
        if task_id not in self._sessions:
            self._counter += 1
            self._sessions[task_id] = f"fake-session-{self._counter}"
        return self._sessions[task_id]

    async def send_turn(self, *args, **kwargs):
        raise NotImplementedError("the endpoint dispatches turns via the queue, not the bridge directly")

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
    """Factory fixture: `make_client(intent)` returns a TestClient wired to
    fakes, with the FastAPI lifespan (and its app.state.db) actually entered
    -- a plain `TestClient(app)` without `with`/`__enter__` never runs
    startup, so `get_db` would raise on the first request."""
    import asyncio

    opened: list[TestClient] = []

    def _factory(intent: str) -> TestClient:
        db_path = tmp_path / f"test-{len(opened)}.db"
        asyncio.run(generate_fixtures_main(db_path, reset=True))
        config = AppConfig(data_dir=tmp_path)
        bridge = FakeAgentBridge()
        queue = FakeTurnQueue()
        llm = FakeLLMClient(intent)
        app = create_app(config, db_path, agent_bridge=bridge, turn_queue=queue, llm_client=llm)
        client = TestClient(app)
        client.__enter__()
        client.bridge = bridge
        client.queue = queue
        client.llm = llm
        client.db_path = db_path
        opened.append(client)
        return client

    yield _factory

    for c in opened:
        c.__exit__(None, None, None)


def _first_open_task_id(client: TestClient) -> str:
    return client.get("/api/tasks").json()[0]["id"]


def test_agent_task_route_enqueues_with_context_prepended_on_first_turn(make_client):
    client = make_client("agent_task")
    task_id = _first_open_task_id(client)

    resp = client.post(f"/api/tasks/{task_id}/turns", json={"text": "what should I do next?"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["routed"] == "agent_task"
    assert "session_id" in body and "queued_turn_id" in body

    assert len(client.queue.enqueued) == 1
    enqueued = client.queue.enqueued[0]
    assert enqueued["origin"] == "interactive"
    assert enqueued["route"] == "agent_task"
    # First turn for a brand-new session -> context is prepended.
    assert "Task:" in enqueued["prompt"]
    assert "what should I do next?" in enqueued["prompt"]


def test_agent_task_route_does_not_reprepend_context_on_later_turns(make_client):
    client = make_client("agent_task")
    task_id = _first_open_task_id(client)

    client.post(f"/api/tasks/{task_id}/turns", json={"text": "first"})
    # Simulate the first turn having actually landed in `turns` (the real
    # bridge does this; the fake bridge here doesn't, so insert directly).
    session_id = client.queue.enqueued[0]["session_id"]
    import sqlite3

    conn = sqlite3.connect(client.db_path)
    conn.execute(
        "INSERT INTO turns (session_id, role, origin, content) VALUES (?, 'user', 'interactive', 'first')",
        (session_id,),
    )
    conn.commit()
    conn.close()

    client.post(f"/api/tasks/{task_id}/turns", json={"text": "second"})

    second_prompt = client.queue.enqueued[1]["prompt"]
    assert second_prompt == "second"
    assert "Task:" not in second_prompt


def test_local_query_route_is_answered_and_never_enqueued(make_client):
    """local_query is answered instantly from local context (SPEC.md §5) --
    never touches the agent queue and never inserts into `turns`."""
    client = make_client("local_query")
    task_id = _first_open_task_id(client)

    import sqlite3

    conn = sqlite3.connect(client.db_path)
    turn_count_before = conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
    conn.close()

    resp = client.post(f"/api/tasks/{task_id}/turns", json={"text": "summarize this thread"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["routed"] == "local_query"
    assert isinstance(body["answer"], str) and body["answer"]
    assert not client.queue.enqueued

    conn = sqlite3.connect(client.db_path)
    turn_count_after = conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
    conn.close()
    assert turn_count_after == turn_count_before


def test_reply_route_creates_a_real_outbox_draft_and_does_not_send(make_client):
    client = make_client("reply")
    task_id = _first_open_task_id(client)

    resp = client.post(f"/api/tasks/{task_id}/turns", json={"text": "tell them we'll fix it tomorrow"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["routed"] == "reply"
    assert body["status"] == "draft"
    assert not client.queue.enqueued  # a drafted reply never touches the agent queue

    import sqlite3

    conn = sqlite3.connect(client.db_path)
    row = conn.execute(
        "SELECT status, text FROM outbox WHERE id = ?", (body["outbox_id"],)
    ).fetchone()
    conn.close()
    assert row == ("draft", "tell them we'll fix it tomorrow")


def test_turns_endpoint_404s_for_unknown_task(make_client):
    client = make_client("agent_task")
    resp = client.post("/api/tasks/does-not-exist/turns", json={"text": "hi"})
    assert resp.status_code == 404


def _set_claude_mode(db_path: Path, task_id: str, mode: str) -> None:
    import sqlite3

    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE tasks SET claude_mode = ? WHERE id = ?", (mode, task_id))
    conn.commit()
    conn.close()


def _get_claude_mode(db_path: Path, task_id: str) -> str:
    import sqlite3

    conn = sqlite3.connect(db_path)
    row = conn.execute("SELECT claude_mode FROM tasks WHERE id = ?", (task_id,)).fetchone()
    conn.close()
    return row[0]


# --- claude_mode privacy gate on the agent_task branch (SPEC.md privacy) -----


def test_private_task_without_confirmation_requires_confirmation_and_does_not_enqueue(make_client):
    client = make_client("agent_task")
    task_id = _first_open_task_id(client)
    _set_claude_mode(client.db_path, task_id, "private")

    resp = client.post(f"/api/tasks/{task_id}/turns", json={"text": "do the thing"})

    assert resp.status_code == 200
    body = resp.json()
    assert body == {
        "routed": "agent_task",
        "requires_confirmation": True,
        "reason": "This task is private — its content hasn't reached Claude yet. Send anyway?",
    }
    assert not client.queue.enqueued
    # claude_mode is untouched -- merely asking must never itself be the confirmation.
    assert _get_claude_mode(client.db_path, task_id) == "private"


def test_private_task_with_confirmation_flips_mode_and_enqueues(make_client):
    client = make_client("agent_task")
    task_id = _first_open_task_id(client)
    _set_claude_mode(client.db_path, task_id, "private")

    resp = client.post(
        f"/api/tasks/{task_id}/turns", json={"text": "do the thing", "confirm_private": True}
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["routed"] == "agent_task"
    assert "requires_confirmation" not in body
    assert len(client.queue.enqueued) == 1
    # The confirmation IS the manual mode change -- sticky, so later turns
    # on this task don't re-prompt.
    assert _get_claude_mode(client.db_path, task_id) == "on_demand"


def test_on_demand_task_ignores_confirm_private(make_client):
    client = make_client("agent_task")
    task_id = _first_open_task_id(client)
    assert _get_claude_mode(client.db_path, task_id) == "on_demand"  # fixture default

    resp = client.post(
        f"/api/tasks/{task_id}/turns", json={"text": "do the thing", "confirm_private": True}
    )

    assert resp.status_code == 200
    assert resp.json()["routed"] == "agent_task"
    assert len(client.queue.enqueued) == 1
    assert _get_claude_mode(client.db_path, task_id) == "on_demand"  # unaffected


def test_auto_task_ignores_confirm_private(make_client):
    client = make_client("agent_task")
    task_id = _first_open_task_id(client)
    _set_claude_mode(client.db_path, task_id, "auto")

    resp = client.post(
        f"/api/tasks/{task_id}/turns", json={"text": "do the thing", "confirm_private": False}
    )

    assert resp.status_code == 200
    assert resp.json()["routed"] == "agent_task"
    assert len(client.queue.enqueued) == 1
    assert _get_claude_mode(client.db_path, task_id) == "auto"  # unaffected


def test_unwired_app_still_501s_as_before(tmp_path: Path):
    """No agent_bridge/turn_queue/llm_client passed -> the original
    deliberate-501 behavior (proves the wiring is additive, not a
    replacement of the honest-stub default)."""
    db_path = tmp_path / "test.db"
    import asyncio

    asyncio.run(generate_fixtures_main(db_path, reset=True))
    config = AppConfig(data_dir=tmp_path)
    app = create_app(config, db_path)
    with TestClient(app) as client:
        task_id = client.get("/api/tasks").json()[0]["id"]
        resp = client.post(f"/api/tasks/{task_id}/turns", json={"text": "hi"})
    assert resp.status_code == 501
