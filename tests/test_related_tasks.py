"""Tests for service.list_related_tasks / dismiss_related_suggestion
(SPEC.md §4.9): suggestion-only cross-channel correlation built on top of
quietdesk.tasks.refs.record_thread_refs."""

from __future__ import annotations

import pytest

from quietdesk import service
from quietdesk.storage import ensure_thread
from quietdesk.tasks.refs import record_thread_refs


async def _make_task(db, task_id: str, thread_id: str, source: str, thread_key: str, *, status="open") -> None:
    await ensure_thread(db, thread_id, source, thread_key)
    await db.execute(
        "INSERT INTO tasks (id, title, status) VALUES (?, ?, ?)", (task_id, task_id, status)
    )
    await db.execute("INSERT INTO task_threads (task_id, thread_id) VALUES (?, ?)", (task_id, thread_id))
    await db.commit()


@pytest.mark.asyncio
async def test_tasks_sharing_an_external_ref_are_related_symmetrically(db):
    await _make_task(db, "task-a", "thread-a", "slack:enneo", "Ca:1")
    await _make_task(db, "task-b", "thread-b", "mail:gmail:eugene", "msg-b")

    pr_text = "please review https://github.com/enneo/assistant/pull/42"
    await record_thread_refs(db, "thread-a", pr_text)
    await record_thread_refs(db, "thread-b", pr_text)

    related_to_a = await service.list_related_tasks(db, "task-a")
    assert [r["task_id"] for r in related_to_a] == ["task-b"]
    assert related_to_a[0]["matched_refs"] == [
        {"ref_type": "github_pr", "ref_value": "github:enneo/assistant/pull/42"}
    ]

    related_to_b = await service.list_related_tasks(db, "task-b")
    assert [r["task_id"] for r in related_to_b] == ["task-a"]


@pytest.mark.asyncio
async def test_self_thread_link_suggestion_is_directional(db):
    await _make_task(db, "task-thread", "thread-main", "slack:enneo", "Cmain:1")
    await _make_task(db, "task-dm", "thread-dm", "slack:enneo", "DM1:1")

    # Seed the "root" message in thread-main so the permalink resolves.
    from datetime import UTC, datetime

    from quietdesk.models import IncomingMessage
    from quietdesk.storage import ingest_message

    await ingest_message(
        db,
        IncomingMessage(
            source="slack:enneo",
            external_id="Cmain:1700000000.000100",
            thread_key="Cmain:1",
            author="u1",
            text="root",
            ts=datetime.now(UTC),
        ),
        "thread-main",
    )

    # A DM linking back into thread-main -> task-dm suggests task-thread.
    await record_thread_refs(
        db, "thread-dm", "reply here please https://myteam.slack.com/archives/Cmain/p1700000000000100"
    )

    related_to_dm = await service.list_related_tasks(db, "task-dm")
    assert [r["task_id"] for r in related_to_dm] == ["task-thread"]

    # But thread-main never linked back to thread-dm, so the reverse
    # direction has nothing to suggest.
    related_to_thread = await service.list_related_tasks(db, "task-thread")
    assert related_to_thread == []


@pytest.mark.asyncio
async def test_dismissing_a_suggestion_removes_it_from_both_sides(db):
    await _make_task(db, "task-a", "thread-a", "slack:enneo", "Ca:1")
    await _make_task(db, "task-b", "thread-b", "mail:gmail:eugene", "msg-b")
    pr_text = "https://github.com/enneo/assistant/pull/42"
    await record_thread_refs(db, "thread-a", pr_text)
    await record_thread_refs(db, "thread-b", pr_text)

    await service.dismiss_related_suggestion(db, "task-a", "task-b")

    assert await service.list_related_tasks(db, "task-a") == []
    assert await service.list_related_tasks(db, "task-b") == []


@pytest.mark.asyncio
async def test_done_tasks_are_never_suggested(db):
    await _make_task(db, "task-a", "thread-a", "slack:enneo", "Ca:1")
    await _make_task(db, "task-b", "thread-b", "mail:gmail:eugene", "msg-b", status="done")
    pr_text = "https://github.com/enneo/assistant/pull/42"
    await record_thread_refs(db, "thread-a", pr_text)
    await record_thread_refs(db, "thread-b", pr_text)

    assert await service.list_related_tasks(db, "task-a") == []


@pytest.mark.asyncio
async def test_task_with_no_refs_has_no_suggestions(db):
    await _make_task(db, "task-a", "thread-a", "slack:enneo", "Ca:1")
    assert await service.list_related_tasks(db, "task-a") == []
