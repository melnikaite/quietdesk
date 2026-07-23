"""Tests for vacation mode (SPEC.md §7.3): the classifier's two new
`Classification` fields, the conservative auto-close transition in
`main._maybe_auto_close_task`, and `service.auto_close_task`/`reopen_task`'s
audit-trail bookkeeping.

Uses the `db` fixture (conftest.py) -- a fresh, fixture-seeded DB -- and adds
its own project/task rows directly via SQL (mirroring tests/test_web.py's
`_seed` pattern) rather than depending on any particular fixture task id, so
these tests don't need to know anything about scripts/generate_fixtures.py's
random ids.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from quietdesk import service
from quietdesk.main import _maybe_auto_close_task
from quietdesk.models import Category, Classification, Environment


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


async def _make_project(db, muted_until: str | None) -> str:
    project_id = "vac-project-1"
    await db.execute(
        "INSERT INTO projects (id, name, path, muted_until) VALUES (?, 'vac project', '/tmp/vac', ?)",
        (project_id, muted_until),
    )
    await db.commit()
    return project_id


async def _make_task(db, project_id: str | None) -> str:
    task_id = "vac-task-1"
    await db.execute("INSERT INTO tasks (id, title, project_id) VALUES (?, 'Some thread', ?)", (task_id, project_id))
    await db.commit()
    return task_id


def _classification(**overrides) -> Classification:
    fields = dict(
        title="x",
        urgency=1,
        importance=1,
        environment=Environment.unknown,
        category=Category.fyi,
        resolved_by_other=True,
        requires_user_decision=False,
    )
    fields.update(overrides)
    return Classification(**fields)


# --- Classification's two new fields: schema/defaults ------------------------


def test_classification_defaults_both_new_fields_false():
    c = Classification(title="x", urgency=1, importance=1, environment=Environment.unknown, category=Category.fyi)
    assert c.resolved_by_other is False
    assert c.requires_user_decision is False


def test_classification_accepts_explicit_true_values():
    c = _classification(resolved_by_other=True, requires_user_decision=True)
    assert c.resolved_by_other is True
    assert c.requires_user_decision is True


def test_classification_rejects_non_boolean_for_new_fields():
    with pytest.raises(Exception):
        Classification(
            title="x",
            urgency=1,
            importance=1,
            environment=Environment.unknown,
            category=Category.fyi,
            requires_user_decision=42,
        )


# --- _maybe_auto_close_task: the conservative auto-close transition ---------


async def test_auto_closes_when_muted_and_resolved_and_no_user_decision_needed(db):
    muted_until = _iso(datetime.now(UTC) + timedelta(days=3))
    project_id = await _make_project(db, muted_until)
    task_id = await _make_task(db, project_id)

    closed = await _maybe_auto_close_task(db, task_id, _classification())
    assert closed is True

    row = await (
        await db.execute(
            "SELECT status, auto_closed_reason, auto_closed_at FROM tasks WHERE id = ?", (task_id,)
        )
    ).fetchone()
    assert row["status"] == "done"
    assert row["auto_closed_reason"]
    assert "resolved by someone else" in row["auto_closed_reason"]
    assert row["auto_closed_at"] is not None


async def test_no_auto_close_when_project_not_muted(db):
    project_id = await _make_project(db, None)  # never muted
    task_id = await _make_task(db, project_id)

    closed = await _maybe_auto_close_task(db, task_id, _classification())
    assert closed is False

    row = await (await db.execute("SELECT status, auto_closed_reason FROM tasks WHERE id = ?", (task_id,))).fetchone()
    assert row["status"] == "open"
    assert row["auto_closed_reason"] is None


async def test_no_auto_close_when_mute_already_expired(db):
    expired = _iso(datetime.now(UTC) - timedelta(days=1))
    project_id = await _make_project(db, expired)
    task_id = await _make_task(db, project_id)

    closed = await _maybe_auto_close_task(db, task_id, _classification())
    assert closed is False


async def test_no_auto_close_without_a_project_even_if_resolved(db):
    task_id = await _make_task(db, None)  # no project at all

    closed = await _maybe_auto_close_task(db, task_id, _classification())
    assert closed is False


# --- _is_muted (main.py's, mirrored in web/app.py) ---------------------------


def test_is_muted_true_for_future_timestamp():
    from quietdesk.main import _is_muted

    now = datetime.now(UTC)
    assert _is_muted(_iso(now + timedelta(days=1)), now) is True


def test_is_muted_false_for_none_or_past_timestamp():
    from quietdesk.main import _is_muted

    now = datetime.now(UTC)
    assert _is_muted(None, now) is False
    assert _is_muted(_iso(now - timedelta(days=1)), now) is False


def test_is_muted_degrades_to_false_for_a_corrupt_value(caplog):
    """A malformed `muted_until` (never possible via the validated
    `POST /api/projects/{id}/mute` endpoint, but defense in depth against
    stale/hand-edited data) must never raise -- an uncaught exception here
    would take down the ENTIRE daemon poll iteration, not just one
    project's tasks (see `_is_muted`'s docstring)."""
    from quietdesk.main import _is_muted

    with caplog.at_level("WARNING"):
        assert _is_muted("not a timestamp", datetime.now(UTC)) is False
    assert any("corrupt muted_until" in r.message for r in caplog.records)


def test_web_app_is_muted_mirrors_main_is_muted_including_corrupt_value():
    from quietdesk.main import _is_muted as main_is_muted
    from quietdesk.web.app import _is_muted as web_is_muted

    now = datetime.now(UTC)
    future = _iso(now + timedelta(days=1))
    past = _iso(now - timedelta(days=1))

    for value, expected in [(future, True), (past, False), (None, False), ("garbage", False)]:
        assert main_is_muted(value, now) is expected
        assert web_is_muted(value, now) is expected


async def test_requires_user_decision_overrides_resolved_by_other_even_when_muted(db):
    """The hard override (CLAUDE.md): a thread that explicitly needs the
    user's own decision must NEVER be auto-closed, no matter how resolved
    it looks and no matter that the project is muted."""
    muted_until = _iso(datetime.now(UTC) + timedelta(days=3))
    project_id = await _make_project(db, muted_until)
    task_id = await _make_task(db, project_id)

    classification = _classification(resolved_by_other=True, requires_user_decision=True)
    closed = await _maybe_auto_close_task(db, task_id, classification)
    assert closed is False

    row = await (await db.execute("SELECT status, auto_closed_reason FROM tasks WHERE id = ?", (task_id,))).fetchone()
    assert row["status"] == "open"
    assert row["auto_closed_reason"] is None


async def test_no_auto_close_when_not_resolved_by_other(db):
    muted_until = _iso(datetime.now(UTC) + timedelta(days=3))
    project_id = await _make_project(db, muted_until)
    task_id = await _make_task(db, project_id)

    classification = _classification(resolved_by_other=False)
    closed = await _maybe_auto_close_task(db, task_id, classification)
    assert closed is False


# --- service.auto_close_task / reopen_task -----------------------------------


async def test_auto_close_task_sets_status_and_audit_trail(db):
    task_id = await _make_task(db, None)
    await service.auto_close_task(db, task_id, "resolved by Maria while you were away")

    row = await (
        await db.execute(
            "SELECT status, auto_closed_reason, auto_closed_at FROM tasks WHERE id = ?", (task_id,)
        )
    ).fetchone()
    assert row["status"] == "done"
    assert row["auto_closed_reason"] == "resolved by Maria while you were away"
    assert row["auto_closed_at"] is not None


async def test_auto_close_task_unknown_task_raises(db):
    with pytest.raises(service.ServiceError):
        await service.auto_close_task(db, "nope", "reason")


async def test_reopen_task_clears_audit_trail_regardless_of_how_it_was_closed(db):
    task_id = await _make_task(db, None)
    await service.auto_close_task(db, task_id, "auto-closed reason")

    await service.reopen_task(db, task_id)

    row = await (
        await db.execute(
            "SELECT status, auto_closed_reason, auto_closed_at FROM tasks WHERE id = ?", (task_id,)
        )
    ).fetchone()
    assert row["status"] == "open"
    assert row["auto_closed_reason"] is None
    assert row["auto_closed_at"] is None


async def test_reopen_task_also_works_on_a_manually_done_task(db):
    task_id = await _make_task(db, None)
    await service.move_to_done(db, task_id)  # manual close -- never had an audit trail

    await service.reopen_task(db, task_id)

    row = await (
        await db.execute(
            "SELECT status, auto_closed_reason, auto_closed_at FROM tasks WHERE id = ?", (task_id,)
        )
    ).fetchone()
    assert row["status"] == "open"
    assert row["auto_closed_reason"] is None
    assert row["auto_closed_at"] is None


async def test_reopen_task_unknown_task_raises(db):
    with pytest.raises(service.ServiceError):
        await service.reopen_task(db, "nope")


# --- service.mute_project / unmute_project / list_auto_closed_tasks ---------


async def test_mute_and_unmute_project(db):
    project_id = await _make_project(db, None)
    muted_until = _iso(datetime.now(UTC) + timedelta(days=7))

    await service.mute_project(db, project_id, muted_until)
    row = await (await db.execute("SELECT muted_until FROM projects WHERE id = ?", (project_id,))).fetchone()
    assert row["muted_until"] == muted_until

    await service.unmute_project(db, project_id)
    row = await (await db.execute("SELECT muted_until FROM projects WHERE id = ?", (project_id,))).fetchone()
    assert row["muted_until"] is None


async def test_mute_project_unknown_project_raises(db):
    with pytest.raises(service.ServiceError):
        await service.mute_project(db, "nope", _iso(datetime.now(UTC)))


async def test_list_auto_closed_tasks_includes_reason_and_project_name(db):
    project_id = await _make_project(db, None)
    task_id = await _make_task(db, project_id)
    await service.auto_close_task(db, task_id, "resolved by someone else")

    listed = await service.list_auto_closed_tasks(db)
    assert len(listed) == 1
    assert listed[0]["id"] == task_id
    assert listed[0]["auto_closed_reason"] == "resolved by someone else"
    assert listed[0]["project_name"] == "vac project"


async def test_list_auto_closed_tasks_excludes_reopened_tasks(db):
    task_id = await _make_task(db, None)
    await service.auto_close_task(db, task_id, "resolved by someone else")
    await service.reopen_task(db, task_id)

    listed = await service.list_auto_closed_tasks(db)
    assert listed == []


# --- end-to-end: _classify_and_link_task wires the auto-close in for real --


async def test_classify_and_link_task_auto_closes_and_skips_batch_push(db, monkeypatch):
    """Full plumbing check (not just the isolated `_maybe_auto_close_task`
    helper): a reclassification that comes back `resolved_by_other=True`
    for a task whose project is muted must flip `tasks.status` to 'done'
    with the audit trail set, AND must skip pushing a batch update -- there
    is nothing left to tell an already-closed task's Claude session."""
    from quietdesk import main as main_module
    from quietdesk.models import IncomingMessage
    from quietdesk.storage import ensure_thread, ingest_message

    project_id = await _make_project(db, _iso(datetime.now(UTC) + timedelta(days=3)))
    await db.execute(
        "INSERT INTO sources (id, kind, display_name, config_json, enabled, default_claude_mode) "
        "VALUES ('synthetic:test', 'synthetic_test', 'Synthetic test source', '{}', 1, 'auto')"
    )
    await db.commit()
    thread_id = "vac-thread-1"
    await ensure_thread(db, thread_id, "synthetic:test", "th-vac")
    msg = IncomingMessage(
        source="synthetic:test",
        external_id="ext-1",
        thread_key="th-vac",
        author="maria",
        author_display="Maria",
        text="fixed it, all good now",
        ts=datetime.now(UTC),
    )
    await ingest_message(db, msg, thread_id)
    await db.commit()

    source_row = {
        "id": "synthetic:test",
        "kind": "synthetic_test",
        "config_json": "{}",
        "default_claude_mode": "auto",
    }
    from quietdesk.config import AppConfig

    config = AppConfig()

    async def fake_classify_thread(llm_client, cfg, thread_row, messages, clients_yaml, few_shot=()):
        return _classification(resolved_by_other=False, requires_user_decision=False)

    monkeypatch.setattr(main_module, "classify_thread", fake_classify_thread)

    class _NeverCalledBridge:
        async def start_session(self, *a, **kw):
            raise AssertionError("must not start a session for an auto-closed task")

    class _NeverCalledQueue:
        async def enqueue(self, *a, **kw):
            raise AssertionError("must not push a batch update to an auto-closed task")

    # First poll: creates the task (not resolved yet), with no project --
    # _maybe_auto_close_task must never fire here regardless of anything,
    # since a brand-new task has no project assigned yet.
    await main_module._classify_and_link_task(
        db,
        config,
        llm_client=object(),
        source_row=source_row,
        thread_id=thread_id,
        clients_yaml="",
        agent_bridge=None,
        queue=None,
    )
    # `db` (conftest.py) is already fixture-seeded with several other tasks
    # -- must look up the ONE just linked to this thread, not any bare
    # `SELECT * FROM tasks` row.
    task_row = await (
        await db.execute(
            "SELECT id, status FROM tasks WHERE id IN "
            "(SELECT task_id FROM task_threads WHERE thread_id = ?)",
            (thread_id,),
        )
    ).fetchone()
    task_id = task_row["id"]
    assert task_row["status"] == "open"

    # Assign + mute the project (as if the user set up vacation mode after
    # this task was already being tracked), then a second message arrives
    # and reclassification comes back resolved_by_other=True.
    await db.execute("UPDATE tasks SET project_id = ? WHERE id = ?", (project_id, task_id))
    await db.commit()

    async def fake_classify_thread_resolved(llm_client, cfg, thread_row, messages, clients_yaml, few_shot=()):
        return _classification(resolved_by_other=True, requires_user_decision=False)

    monkeypatch.setattr(main_module, "classify_thread", fake_classify_thread_resolved)

    follow_up = IncomingMessage(
        source="synthetic:test",
        external_id="ext-2",
        thread_key="th-vac",
        author="maria",
        author_display="Maria",
        text="all set, closing this out",
        ts=datetime.now(UTC) + timedelta(minutes=1),
    )
    await ingest_message(db, follow_up, thread_id)
    await db.commit()

    await main_module._classify_and_link_task(
        db,
        config,
        llm_client=object(),
        source_row=source_row,
        thread_id=thread_id,
        clients_yaml="",
        agent_bridge=_NeverCalledBridge(),
        queue=_NeverCalledQueue(),
    )

    closed_row = await (
        await db.execute(
            "SELECT status, auto_closed_reason, auto_closed_at FROM tasks WHERE id = ?", (task_id,)
        )
    ).fetchone()
    assert closed_row["status"] == "done"
    assert closed_row["auto_closed_reason"]
    assert closed_row["auto_closed_at"] is not None
