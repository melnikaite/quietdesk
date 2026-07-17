"""Tests for projects (session working-directory resolution)."""

from __future__ import annotations

import json

import pytest

from quietdesk import service


async def _task_id_by_title_substr(db, substr: str) -> str:
    row = await (
        await db.execute("SELECT id FROM tasks WHERE title LIKE ?", (f"%{substr}%",))
    ).fetchone()
    return row["id"]


@pytest.mark.asyncio
async def test_create_list_update_delete_project(db):
    pid = await service.create_project(
        db, "quietdesk", "/Users/m/projects/quietdesk", "unified inbox",
        hints={"repos": ["enneo/quietdesk"], "channels": ["slack:enneo"]},
    )

    projects = await service.list_projects(db)
    assert [p["id"] for p in projects] == [pid]
    assert projects[0]["hints"]["repos"] == ["enneo/quietdesk"]

    await service.update_project(db, pid, description="updated description")
    projects = await service.list_projects(db)
    assert projects[0]["description"] == "updated description"
    assert projects[0]["path"] == "/Users/m/projects/quietdesk"  # untouched fields preserved

    await service.delete_project(db, pid)
    assert await service.list_projects(db) == []


@pytest.mark.asyncio
async def test_delete_project_unassigns_tasks_instead_of_cascading(db):
    pid = await service.create_project(db, "p1", "/tmp/p1")
    task_id = await _task_id_by_title_substr(db, "Acme: invoice import")
    await service.set_task_project(db, task_id, pid)

    await service.delete_project(db, pid)

    row = await (await db.execute("SELECT project_id FROM tasks WHERE id = ?", (task_id,))).fetchone()
    assert row["project_id"] is None
    # the task itself must still exist
    exists = await (await db.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,))).fetchone()
    assert exists is not None


@pytest.mark.asyncio
async def test_delete_unknown_project_raises(db):
    with pytest.raises(service.ServiceError):
        await service.delete_project(db, "does-not-exist")


@pytest.mark.asyncio
async def test_set_task_project_is_sticky_and_logs_correction(db):
    pid = await service.create_project(db, "p1", "/tmp/p1")
    task_id = await _task_id_by_title_substr(db, "#eng-updates")  # no pre-seeded session

    result = await service.set_task_project(db, task_id, pid)
    assert result == {"status": "ok", "session_restart_required": False}  # no session exists yet

    row = await (
        await db.execute("SELECT project_id, project_source FROM tasks WHERE id = ?", (task_id,))
    ).fetchone()
    assert row["project_id"] == pid
    assert row["project_source"] == "manual"

    corr = await (
        await db.execute(
            "SELECT after_json FROM corrections WHERE kind = 'project' AND task_id = ?", (task_id,)
        )
    ).fetchone()
    assert json.loads(corr["after_json"])["project_id"] == pid


@pytest.mark.asyncio
async def test_set_task_project_flags_restart_when_session_cwd_differs(db):
    pid = await service.create_project(db, "p1", "/tmp/p1")
    task_id = await _task_id_by_title_substr(db, "#eng-updates")
    await db.execute(
        "INSERT INTO sessions (task_id, session_id, cwd) VALUES (?, 'sess-x', '/tmp/sandbox/task-x')",
        (task_id,),
    )
    await db.commit()

    result = await service.set_task_project(db, task_id, pid)
    assert result["session_restart_required"] is True


@pytest.mark.asyncio
async def test_set_task_project_no_restart_when_cwd_already_matches(db):
    pid = await service.create_project(db, "p1", "/tmp/p1")
    task_id = await _task_id_by_title_substr(db, "#eng-updates")
    await db.execute(
        "INSERT INTO sessions (task_id, session_id, cwd) VALUES (?, 'sess-x', '/tmp/p1')", (task_id,)
    )
    await db.commit()

    result = await service.set_task_project(db, task_id, pid)
    assert result["session_restart_required"] is False


@pytest.mark.asyncio
async def test_set_task_project_rejects_unknown_project(db):
    task_id = await _task_id_by_title_substr(db, "Acme: invoice import")
    with pytest.raises(service.ServiceError):
        await service.set_task_project(db, task_id, "does-not-exist")


@pytest.mark.asyncio
async def test_set_task_project_can_clear_with_none(db):
    pid = await service.create_project(db, "p1", "/tmp/p1")
    task_id = await _task_id_by_title_substr(db, "Acme: invoice import")
    await service.set_task_project(db, task_id, pid)

    result = await service.set_task_project(db, task_id, None)
    assert result == {"status": "ok", "session_restart_required": False}
    row = await (await db.execute("SELECT project_id FROM tasks WHERE id = ?", (task_id,))).fetchone()
    assert row["project_id"] is None


@pytest.mark.asyncio
async def test_resolve_project_for_thread_matches_by_github_repo_ref(db):
    from quietdesk.tasks.refs import record_thread_refs

    pid = await service.create_project(db, "quietdesk", "/tmp/quietdesk", hints={"repos": ["enneo/quietdesk"]})
    task_id = await _task_id_by_title_substr(db, "#eng-updates")
    thread_row = await (
        await db.execute(
            "SELECT thread_id FROM task_threads WHERE task_id = ?", (task_id,)
        )
    ).fetchone()
    thread_id = thread_row["thread_id"]

    await record_thread_refs(db, thread_id, "see https://github.com/enneo/quietdesk/pull/9")

    matched = await service.resolve_project_for_thread(db, thread_id)
    assert matched == pid


@pytest.mark.asyncio
async def test_resolve_project_for_thread_matches_by_channel(db):
    pid = await service.create_project(db, "quietdesk", "/tmp/quietdesk", hints={"channels": ["slack:enneo"]})
    task_id = await _task_id_by_title_substr(db, "Acme: invoice import")  # slack:enneo source
    thread_row = await (
        await db.execute("SELECT thread_id FROM task_threads WHERE task_id = ?", (task_id,))
    ).fetchone()

    matched = await service.resolve_project_for_thread(db, thread_row["thread_id"])
    assert matched == pid


@pytest.mark.asyncio
async def test_resolve_project_for_thread_returns_none_without_a_match(db):
    task_id = await _task_id_by_title_substr(db, "Acme: invoice import")
    thread_row = await (
        await db.execute("SELECT thread_id FROM task_threads WHERE task_id = ?", (task_id,))
    ).fetchone()
    assert await service.resolve_project_for_thread(db, thread_row["thread_id"]) is None


@pytest.mark.asyncio
async def test_resolve_project_for_thread_unknown_thread_returns_none(db):
    assert await service.resolve_project_for_thread(db, "does-not-exist") is None


@pytest.mark.asyncio
async def test_archive_task_session_lets_start_session_create_a_fresh_one(db):
    task_id = await _task_id_by_title_substr(db, "Acme: invoice import")  # has a pre-seeded session
    old_row = await (
        await db.execute("SELECT session_id FROM sessions WHERE task_id = ? AND active = 1", (task_id,))
    ).fetchone()
    assert old_row is not None

    await service.archive_task_session(db, task_id)

    active = await (
        await db.execute("SELECT * FROM sessions WHERE task_id = ? AND active = 1", (task_id,))
    ).fetchone()
    assert active is None
    archived = await (
        await db.execute(
            "SELECT active, archived_at FROM sessions WHERE session_id = ?", (old_row["session_id"],)
        )
    ).fetchone()
    assert archived["active"] == 0
    assert archived["archived_at"] is not None

    # Old turns must still be there, findable via the archived session_id.
    old_turns = await (
        await db.execute("SELECT COUNT(*) AS n FROM turns WHERE session_id = ?", (old_row["session_id"],))
    ).fetchone()
    assert old_turns["n"] > 0


@pytest.mark.asyncio
async def test_archive_task_session_raises_when_no_active_session(db):
    task_id = await _task_id_by_title_substr(db, "#eng-updates")  # no session at all
    with pytest.raises(service.ServiceError):
        await service.archive_task_session(db, task_id)


@pytest.mark.asyncio
async def test_start_session_creates_a_new_active_session_after_archive(db):
    """End-to-end proof that restarting a session in a new project's cwd
    actually works: archive the old one, then AgentBridge.start_session
    (pure DB logic, no live SDK call) must create a genuinely new session
    rather than returning the archived one."""
    from quietdesk.agent.bridge import ClaudeAgentBridge

    task_id = await _task_id_by_title_substr(db, "Acme: invoice import")
    old_row = await (
        await db.execute("SELECT session_id, cwd FROM sessions WHERE task_id = ? AND active = 1", (task_id,))
    ).fetchone()

    await service.archive_task_session(db, task_id)

    bridge = ClaudeAgentBridge(db)
    new_session_id = await bridge.start_session(task_id, "/tmp/new-project-cwd")

    assert new_session_id != old_row["session_id"]
    active_rows = await (
        await db.execute("SELECT session_id, cwd FROM sessions WHERE task_id = ? AND active = 1", (task_id,))
    ).fetchall()
    assert len(active_rows) == 1
    assert active_rows[0]["session_id"] == new_session_id
    assert active_rows[0]["cwd"] == "/tmp/new-project-cwd"
