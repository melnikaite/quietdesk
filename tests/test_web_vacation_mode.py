"""Tests for vacation mode's web surface (SPEC.md §7.3): the mute/unmute
project endpoints, the reopen endpoint, the auto-closed-tasks list endpoint,
and the `/events` SSE notification-gating signal (`_task_signatures`)
respecting a muted project unless `requires_user_decision` overrides it.

Follows tests/test_web.py's pattern: seeds a scratch DB directly via SQL
(not scripts/generate_fixtures.py) so this suite controls exactly the
project/task/mute state it needs.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from quietdesk.config import AppConfig
from quietdesk.service import auto_close_task
from quietdesk.storage import connect
from quietdesk.web.app import _task_signatures, create_app


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


async def _seed(db_path: Path) -> None:
    conn = await connect(db_path)
    await conn.execute("INSERT INTO projects (id, name, path) VALUES ('proj-1', 'Vac Project', '/tmp/vac')")
    await conn.execute(
        "INSERT INTO tasks (id, title, urgency, importance, environment, category, project_id) "
        "VALUES ('task-open', 'An open task', 2, 2, 'unknown', 'fyi', 'proj-1')"
    )
    await conn.commit()
    await conn.close()


@pytest.fixture()
def client(tmp_path: Path):
    db_path = tmp_path / "test.db"
    asyncio.run(_seed(db_path))
    config = AppConfig(data_dir=tmp_path)
    app = create_app(config, db_path)
    with TestClient(app) as c:
        c.db_path = db_path  # convenience: a second, independent connection for helper unit tests
        yield c


async def _run(db_path: Path, coro_fn):
    conn = await connect(db_path)
    try:
        return await coro_fn(conn)
    finally:
        await conn.close()


# --- POST /api/projects/{id}/mute + /unmute ----------------------------------


def test_mute_project_sets_muted_until(client: TestClient):
    muted_until = _iso(datetime.now(UTC) + timedelta(days=7))
    resp = client.post("/api/projects/proj-1/mute", json={"muted_until": muted_until})
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "muted_until": muted_until}

    projects = client.get("/api/projects").json()
    assert projects[0]["muted_until"] == muted_until


def test_unmute_project_clears_it_early(client: TestClient):
    muted_until = _iso(datetime.now(UTC) + timedelta(days=7))
    client.post("/api/projects/proj-1/mute", json={"muted_until": muted_until})

    resp = client.post("/api/projects/proj-1/unmute")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}

    projects = client.get("/api/projects").json()
    assert projects[0]["muted_until"] is None


def test_mute_project_rejects_unparseable_muted_until(client: TestClient):
    """A malformed value stored as-is would raise unhandled deep inside
    `main._is_muted` (during the daemon's poll loop), taking down the
    ENTIRE poll iteration rather than just this project -- must be
    rejected here, at the API boundary, as a normal 400."""
    resp = client.post("/api/projects/proj-1/mute", json={"muted_until": "not a date"})
    assert resp.status_code == 422  # FastAPI's Pydantic-validation-error status

    projects = client.get("/api/projects").json()
    assert projects[0]["muted_until"] is None  # rejected, never written


def test_mute_unknown_project_404s(client: TestClient):
    resp = client.post("/api/projects/nope/mute", json={"muted_until": _iso(datetime.now(UTC))})
    assert resp.status_code == 404


def test_unmute_unknown_project_404s(client: TestClient):
    resp = client.post("/api/projects/nope/unmute")
    assert resp.status_code == 404


# --- POST /api/tasks/{id}/reopen + GET /api/tasks/auto_closed ---------------


def test_reopen_endpoint_clears_audit_trail(client: TestClient):
    asyncio.run(_run(client.db_path, lambda conn: auto_close_task(conn, "task-open", "resolved by someone else")))

    resp = client.post("/api/tasks/task-open/reopen")
    assert resp.status_code == 200
    assert resp.json() == {"status": "open"}

    detail = client.get("/api/tasks/task-open").json()
    assert detail["task"]["status"] == "open"
    assert detail["task"]["auto_closed_reason"] is None
    assert detail["task"]["auto_closed_at"] is None


def test_reopen_unknown_task_404s(client: TestClient):
    resp = client.post("/api/tasks/nope/reopen")
    assert resp.status_code == 404


def test_auto_closed_tasks_endpoint_lists_reason_and_project_name(client: TestClient):
    asyncio.run(_run(client.db_path, lambda conn: auto_close_task(conn, "task-open", "resolved by someone else")))

    resp = client.get("/api/tasks/auto_closed")
    assert resp.status_code == 200
    listed = resp.json()
    assert len(listed) == 1
    assert listed[0]["id"] == "task-open"
    assert listed[0]["auto_closed_reason"] == "resolved by someone else"
    assert listed[0]["project_name"] == "Vac Project"

    # Reopening removes it from this list -- it only ever shows currently
    # (or still) auto-closed tasks.
    client.post("/api/tasks/task-open/reopen")
    assert client.get("/api/tasks/auto_closed").json() == []


def test_auto_closed_task_also_visible_via_task_detail_badge_fields(client: TestClient):
    asyncio.run(_run(client.db_path, lambda conn: auto_close_task(conn, "task-open", "resolved by someone else")))

    detail = client.get("/api/tasks/task-open").json()
    assert detail["task"]["auto_closed_reason"] == "resolved by someone else"
    assert detail["task"]["auto_closed_at"] is not None
    assert detail["task"]["status"] == "done"


# --- notification gating: _task_signatures respects mute + the override ----


def test_task_signatures_flags_a_muted_projects_task(client: TestClient):
    muted_until = _iso(datetime.now(UTC) + timedelta(days=1))

    async def mute(conn):
        await conn.execute("UPDATE projects SET muted_until = ? WHERE id = 'proj-1'", (muted_until,))
        await conn.commit()

    asyncio.run(_run(client.db_path, mute))

    signatures = asyncio.run(_run(client.db_path, _task_signatures))
    notify = signatures["task-open"]["notify"]
    assert notify["muted"] is True
    assert notify["requires_user_decision"] is False


def test_task_signatures_not_muted_once_the_mute_has_expired(client: TestClient):
    expired = _iso(datetime.now(UTC) - timedelta(days=1))

    async def mute(conn):
        await conn.execute("UPDATE projects SET muted_until = ? WHERE id = 'proj-1'", (expired,))
        await conn.commit()

    asyncio.run(_run(client.db_path, mute))

    signatures = asyncio.run(_run(client.db_path, _task_signatures))
    assert signatures["task-open"]["notify"]["muted"] is False


def test_task_signatures_not_muted_by_default(client: TestClient):
    signatures = asyncio.run(_run(client.db_path, _task_signatures))
    assert signatures["task-open"]["notify"]["muted"] is False


def test_task_signatures_requires_user_decision_surfaces_alongside_mute(client: TestClient):
    """The override: a task whose latest classification set
    requires_user_decision=True still carries that signal through
    _task_signatures even while its project is muted -- `app.js`'s
    `maybeNotify` uses exactly this pair (`muted` + `requires_user_decision`)
    to decide whether to still notify."""
    muted_until = _iso(datetime.now(UTC) + timedelta(days=1))

    async def setup(conn):
        await conn.execute("UPDATE projects SET muted_until = ? WHERE id = 'proj-1'", (muted_until,))
        await conn.execute("UPDATE tasks SET requires_user_decision = 1 WHERE id = 'task-open'")
        await conn.commit()

    asyncio.run(_run(client.db_path, setup))

    signatures = asyncio.run(_run(client.db_path, _task_signatures))
    notify = signatures["task-open"]["notify"]
    assert notify["muted"] is True
    assert notify["requires_user_decision"] is True
