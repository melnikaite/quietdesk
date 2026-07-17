"""Tests for the web endpoints wrapping cross-channel correlation (SPEC.md
§4.9): GET /related, POST /related/{id}/dismiss, POST /merge."""

from __future__ import annotations

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from quietdesk.config import AppConfig
from quietdesk.storage import connect, ensure_thread
from quietdesk.tasks.refs import record_thread_refs
from quietdesk.web.app import create_app


async def _seed_two_related_tasks(db_path: Path) -> None:
    conn = await connect(db_path)
    await conn.execute("INSERT INTO sources (id, kind, display_name) VALUES ('slack:test', 'slack', 'S')")
    await conn.execute(
        "INSERT INTO sources (id, kind, display_name) VALUES ('mail:gmail:eugene', 'mail_imap', 'M')"
    )
    await ensure_thread(conn, "thread-a", "slack:test", "Ca:1")
    await ensure_thread(conn, "thread-b", "mail:gmail:eugene", "msg-b")
    await conn.execute("INSERT INTO tasks (id, title) VALUES ('task-a', 'Task A')")
    await conn.execute("INSERT INTO tasks (id, title) VALUES ('task-b', 'Task B')")
    await conn.execute("INSERT INTO task_threads (task_id, thread_id) VALUES ('task-a', 'thread-a')")
    await conn.execute("INSERT INTO task_threads (task_id, thread_id) VALUES ('task-b', 'thread-b')")
    await conn.commit()

    pr_text = "please review https://github.com/enneo/assistant/pull/7"
    await record_thread_refs(conn, "thread-a", pr_text)
    await record_thread_refs(conn, "thread-b", pr_text)
    await conn.close()


@pytest.fixture()
def client(tmp_path: Path):
    import asyncio

    db_path = tmp_path / "test.db"
    asyncio.run(_seed_two_related_tasks(db_path))
    config = AppConfig(data_dir=tmp_path)
    app = create_app(config, db_path)
    with TestClient(app) as c:
        c.db_path = db_path
        yield c


def test_get_related_returns_the_matching_task(client: TestClient):
    resp = client.get("/api/tasks/task-a/related")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body) == 1
    assert body[0]["task_id"] == "task-b"
    assert body[0]["matched_refs"][0]["ref_type"] == "github_pr"


def test_dismiss_removes_the_suggestion(client: TestClient):
    resp = client.post("/api/tasks/task-a/related/task-b/dismiss")
    assert resp.status_code == 200

    assert client.get("/api/tasks/task-a/related").json() == []
    assert client.get("/api/tasks/task-b/related").json() == []


def test_merge_keeps_task_a_and_marks_task_b_done(client: TestClient):
    resp = client.post("/api/tasks/task-a/merge", json={"other_task_id": "task-b"})
    assert resp.status_code == 200
    assert resp.json() == {"status": "merged", "kept_task_id": "task-a"}

    detail = client.get("/api/tasks/task-a").json()
    thread_ids = {t["id"] for t in detail["threads"]}
    assert thread_ids == {"thread-a", "thread-b"}

    task_list = client.get("/api/tasks").json()
    assert "task-b" not in [t["id"] for t in task_list]  # done, excluded from the open list


def test_merge_404s_for_unknown_task(client: TestClient):
    resp = client.post("/api/tasks/task-a/merge", json={"other_task_id": "does-not-exist"})
    assert resp.status_code == 404


def test_mark_done_endpoint_moves_task_out_of_open_list(client: TestClient):
    resp = client.post("/api/tasks/task-a/done")
    assert resp.status_code == 200
    assert resp.json() == {"status": "done"}

    task_ids = [t["id"] for t in client.get("/api/tasks").json()]
    assert "task-a" not in task_ids


def test_mark_done_404s_for_unknown_task(client: TestClient):
    resp = client.post("/api/tasks/does-not-exist/done")
    assert resp.status_code == 404
