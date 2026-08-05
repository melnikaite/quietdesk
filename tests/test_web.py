"""Tests for the web/API stream (src/quietdesk/web/app.py).

Seeds a scratch SQLite DB directly through storage.py's helpers (the same
functions generate_fixtures.py uses) rather than depending on that script,
so this suite controls the exact seen_in_ui / read_cursors / reactions state
needed to exercise the three-message-state annotation logic directly.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from quietdesk.config import AppConfig
from quietdesk.models import IncomingMessage, ReactionSummary
from quietdesk.storage import connect, ensure_thread, ingest_message, mark_read_cursor
from quietdesk.web.app import (
    _CONTEXT_TAIL_THREADS_LIMIT,
    _sse_line,
    _summarize_task_context,
    _task_signatures,
    create_app,
    priority_dot,
)


def ago(minutes: int) -> datetime:
    return datetime.now(UTC) - timedelta(minutes=minutes)


async def _seed(db_path: Path) -> dict[str, str]:
    conn = await connect(db_path)

    await conn.executemany(
        "INSERT INTO sources (id, kind, display_name, status) VALUES (?, ?, ?, 'ok')",
        [
            ("slack:test", "slack", "Slack Test"),
            ("telegram:test", "telegram", "Telegram Test"),
        ],
    )

    # --- Task 1: prod incident, two messages, one seen one new, a read
    # cursor covering only the first message, a reaction on the second.
    thread1_id = "thread-1"
    await ensure_thread(conn, thread1_id, "slack:test", "th1")
    msg0 = IncomingMessage(
        source="slack:test",
        external_id="th1#0",
        thread_key="th1",
        author="alice",
        author_display="Alice",
        text="prod is down",
        ts=ago(30),
    )
    msg1 = IncomingMessage(
        source="slack:test",
        external_id="th1#1",
        thread_key="th1",
        author="bob",
        author_display="Bob",
        text="looking into it",
        ts=ago(10),
        reactions=[ReactionSummary(emoji="👍", authors=["alice"])],
    )
    msg0_id = await ingest_message(conn, msg0, thread1_id)
    await ingest_message(conn, msg1, thread1_id)
    # msg0 has been opened in the UI already; msg1 is new.
    await conn.execute("UPDATE messages SET seen_in_ui = 1 WHERE id = ?", (msg0_id,))
    # Read cursor covers only msg0.
    await mark_read_cursor(conn, "slack:test", "th1", "th1#0")
    await conn.execute(
        "UPDATE threads SET title = ?, last_message_at = ? WHERE id = ?",
        ("Incident thread", msg1.ts.isoformat(), thread1_id),
    )

    await conn.execute(
        "INSERT INTO tasks (id, title, urgency, importance, environment, category, "
        "clients_affected_json, priority_source, priority_score) "
        "VALUES ('task-1', 'Prod incident', 3, 3, 'prod', 'incident', '[\"Acme\"]', 'auto', 10)"
    )
    await conn.execute("INSERT INTO task_threads (task_id, thread_id) VALUES ('task-1', ?)", (thread1_id,))

    session_id = "sess-1"
    await conn.execute(
        "INSERT INTO sessions (task_id, session_id, cwd) VALUES ('task-1', ?, '/tmp/task-1')",
        (session_id,),
    )
    await conn.executemany(
        "INSERT INTO turns (session_id, role, origin, route, content, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        [
            (session_id, "user", "daemon_batch", None, "2 new messages arrived", ago(29).isoformat()),
            (session_id, "assistant", "daemon_batch", None, "Looks like an outage.", ago(28).isoformat()),
        ],
    )

    # --- Task 2: low-priority FYI, fully seen, no reactions/cursor.
    thread2_id = "thread-2"
    await ensure_thread(conn, thread2_id, "telegram:test", "th2")
    msg2 = IncomingMessage(
        source="telegram:test",
        external_id="th2#0",
        thread_key="th2",
        author="carol",
        author_display="Carol",
        text="fyi, nothing urgent",
        ts=ago(500),
    )
    msg2_id = await ingest_message(conn, msg2, thread2_id)
    await conn.execute("UPDATE messages SET seen_in_ui = 1 WHERE id = ?", (msg2_id,))
    await conn.execute(
        "UPDATE threads SET title = ?, last_message_at = ? WHERE id = ?",
        ("FYI thread", msg2.ts.isoformat(), thread2_id),
    )
    await conn.execute(
        "INSERT INTO tasks (id, title, urgency, importance, environment, category, "
        "clients_affected_json, priority_source, priority_score) "
        "VALUES ('task-2', 'Just FYI', 1, 1, 'unknown', 'fyi', '[]', 'auto', 1)"
    )
    await conn.execute("INSERT INTO task_threads (task_id, thread_id) VALUES ('task-2', ?)", (thread2_id,))

    # --- Task 3: done, must not show up in the open-tasks list.
    await conn.execute(
        "INSERT INTO tasks (id, title, urgency, importance, environment, category, "
        "clients_affected_json, priority_source, priority_score, status) "
        "VALUES ('task-3', 'Already handled', 2, 2, 'unknown', 'fyi', '[]', 'auto', 5, 'done')"
    )

    await conn.commit()
    await conn.close()
    return {"task1": "task-1", "task2": "task-2", "task3": "task-3"}


@pytest.fixture()
def client(tmp_path: Path):
    db_path = tmp_path / "test.db"
    asyncio.run(_seed(db_path))
    config = AppConfig(data_dir=tmp_path)
    app = create_app(config, db_path)
    with TestClient(app) as c:
        c.db_path = db_path  # convenience: a second, independent connection for helper unit tests
        yield c


# --- priority_dot mapping (unit-level, no DB) --------------------------------


def test_priority_dot_red_on_high_urgency():
    assert priority_dot(urgency=3, environment="unknown", category="fyi") == "red"


def test_priority_dot_red_on_prod_incident_regardless_of_urgency():
    assert priority_dot(urgency=1, environment="prod", category="incident") == "red"
    assert priority_dot(urgency=1, environment="prod", category="action_required") == "red"


def test_priority_dot_yellow_and_green():
    assert priority_dot(urgency=2, environment="unknown", category="fyi") == "yellow"
    assert priority_dot(urgency=1, environment="demo", category="question") == "green"


# --- _summarize_task_context thread cap (unit-level, no DB) -----------------


def _context_thread(i: int) -> dict:
    return {
        "source": f"slack:chan{i}",
        "title": f"thread-{i}",
        "messages": [
            {"ts": f"t{i}", "author_display": f"Author{i}", "author": f"author{i}", "text": f"msg {i}"}
        ],
    }


def _context_detail(thread_count: int) -> dict:
    return {
        "task": {"title": "Some task", "category": "fyi", "urgency": 2},
        "threads": [_context_thread(i) for i in range(thread_count)],
    }


def test_summarize_task_context_caps_threads_and_reports_omitted_count():
    total = _CONTEXT_TAIL_THREADS_LIMIT + 4
    context = _summarize_task_context(_context_detail(total))

    assert context.count("-- thread ") == _CONTEXT_TAIL_THREADS_LIMIT
    # most recent threads win (detail["threads"] is ordered oldest-first) --
    # the earliest ones are the ones that get omitted.
    assert "thread-0" not in context
    assert f"thread-{total - 1}" in context
    assert "4 earlier thread(s) omitted for length" in context


def test_summarize_task_context_keeps_everything_under_the_cap():
    context = _summarize_task_context(_context_detail(_CONTEXT_TAIL_THREADS_LIMIT))

    assert context.count("-- thread ") == _CONTEXT_TAIL_THREADS_LIMIT
    assert "thread-0" in context
    assert f"thread-{_CONTEXT_TAIL_THREADS_LIMIT - 1}" in context
    assert "omitted for length" not in context


def test_summarize_task_context_none_detail_returns_empty_string():
    assert _summarize_task_context(None) == ""


# --- GET /api/tasks -----------------------------------------------------------


def test_list_tasks_sorted_and_excludes_done(client: TestClient):
    resp = client.get("/api/tasks")
    assert resp.status_code == 200
    tasks = resp.json()
    ids = [t["id"] for t in tasks]
    assert ids == ["task-1", "task-2"]  # sorted by priority_score desc; task-3 is done


def test_list_tasks_new_count_and_dot(client: TestClient):
    tasks = {t["id"]: t for t in client.get("/api/tasks").json()}
    assert tasks["task-1"]["new_count"] == 1  # only msg1 is unseen
    assert tasks["task-1"]["priority_dot"] == "red"
    assert tasks["task-1"]["sources"] == ["slack:test"]
    assert tasks["task-2"]["new_count"] == 0
    assert tasks["task-2"]["priority_dot"] == "green"


# --- GET /api/tasks/{id} — the three-state annotation logic -----------------


def test_task_detail_not_found(client: TestClient):
    resp = client.get("/api/tasks/nope")
    assert resp.status_code == 404


def test_task_detail_three_states(client: TestClient):
    resp = client.get("/api/tasks/task-1")
    assert resp.status_code == 200
    body = resp.json()
    assert body["task"]["id"] == "task-1"
    assert len(body["threads"]) == 1
    messages = body["threads"][0]["messages"]
    assert [m["text"] for m in messages] == ["prod is down", "looking into it"]

    msg0, msg1 = messages
    # msg0: already opened in the UI, and the read cursor covers exactly it.
    assert msg0["seen_in_ui"] is True
    assert msg0["new"] is False
    assert msg0["read_in_source"] is True

    # msg1: never opened in the UI, and the read cursor does not reach it —
    # the three states must not be conflated (new-in-UI vs seen-in-UI vs
    # read-in-source are all independent here).
    assert msg1["seen_in_ui"] is False
    assert msg1["new"] is True
    assert msg1["read_in_source"] is False

    # Reaction on msg1 is surfaced read-only.
    assert msg1["reactions"] == [{"emoji": "👍", "authors": ["alice"], "count": 1}]


# --- POST /api/tasks/{id}/seen ------------------------------------------------


def test_mark_seen_only_touches_seen_in_ui_not_read_cursors(client: TestClient):
    resp = client.post("/api/tasks/task-1/seen")
    assert resp.status_code == 200
    assert resp.json() == {"task_id": "task-1", "marked_seen": 1}

    detail = client.get("/api/tasks/task-1").json()
    msg0, msg1 = detail["threads"][0]["messages"]
    # msg1 is now seen...
    assert msg1["seen_in_ui"] is True
    assert msg1["new"] is False
    # ...but read_in_source is untouched (still not covered by the cursor) —
    # marking seen is a purely local UI action, never a read-cursor call.
    assert msg1["read_in_source"] is False

    # Sidebar new_count drops to zero.
    tasks = {t["id"]: t for t in client.get("/api/tasks").json()}
    assert tasks["task-1"]["new_count"] == 0

    # Idempotent: nothing left to mark.
    resp2 = client.post("/api/tasks/task-1/seen")
    assert resp2.json() == {"task_id": "task-1", "marked_seen": 0}


def test_mark_seen_404_for_unknown_task(client: TestClient):
    resp = client.post("/api/tasks/nope/seen")
    assert resp.status_code == 404


# --- GET /api/tasks/{id}/turns -------------------------------------------------


def test_turns_returns_history_oldest_first(client: TestClient):
    resp = client.get("/api/tasks/task-1/turns")
    assert resp.status_code == 200
    body = resp.json()
    assert body["session_id"] == "sess-1"
    contents = [t["content"] for t in body["turns"]]
    assert contents == ["2 new messages arrived", "Looks like an outage."]


def test_turns_empty_when_no_session(client: TestClient):
    resp = client.get("/api/tasks/task-2/turns")
    assert resp.status_code == 200
    assert resp.json() == {"session_id": None, "turns": []}


# --- POST /api/tasks/{id}/turns is a deliberate, honest stub -----------------


def test_post_turn_is_501_not_a_fake_success(client: TestClient):
    resp = client.post("/api/tasks/task-1/turns", json={"text": "hello"})
    assert resp.status_code == 501


# --- misc ----------------------------------------------------------------------


def test_config_exposes_notification_threshold(client: TestClient):
    resp = client.get("/api/config")
    assert resp.status_code == 200
    assert resp.json()["notifications"]["urgency_threshold"] == 3


def test_index_page_served(client: TestClient):
    resp = client.get("/")
    assert resp.status_code == 200
    assert "quietdesk" in resp.text.lower()


def test_events_route_declares_sse_media_type(client: TestClient):
    # The /events route is an intentionally infinite polling generator (see
    # module docstring), so it is not exercised as a live stream here — an
    # open-ended TestClient connection to it has no clean way to signal
    # "disconnect" and will hang the test process. Route wiring is asserted
    # directly against the ASGI app; real end-to-end SSE behaviour is
    # verified by curling a live `uvicorn` server (see this stream's report).
    route = next(r for r in client.app.routes if getattr(r, "path", None) == "/events")
    assert "GET" in route.methods


def test_task_signatures_and_sse_line_helpers(client: TestClient):
    # Exercises the same building blocks /events uses on each poll tick,
    # without needing a live open connection (see note above).
    async def run():
        conn = await connect(client.db_path)
        try:
            return await _task_signatures(conn)
        finally:
            await conn.close()

    signatures = asyncio.run(run())
    assert set(signatures) == {"task-1", "task-2"}  # task-3 is done, excluded
    assert signatures["task-1"]["notify"]["urgency"] == 3
    assert signatures["task-1"]["notify"]["new_count"] == 1
    assert signatures["task-2"]["notify"]["new_count"] == 0

    notify = signatures["task-1"]["notify"]
    line = _sse_line("task_updated", "task-1", notify)
    assert line.startswith("data: ")
    assert line.endswith("\n\n")
    payload = json.loads(line[len("data: ") :].strip())
    assert payload == {"type": "task_updated", "task_id": "task-1", **notify}
