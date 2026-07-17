"""Tests for the write-only `~/ongoing/` folder projection (SPEC.md §8, v2).

Fully mocked/fast -- no LLM involved, this module only ever reads already-
classified `tasks`/`threads`/`messages` rows out of SQLite and writes plain
files.
"""

from __future__ import annotations

import pytest

from quietdesk.config import AppConfig
from quietdesk.storage import connect, ensure_thread, ingest_message
from quietdesk.sync.folders import sync_ongoing_folders
from quietdesk.models import IncomingMessage


@pytest.fixture
async def conn(tmp_path):
    c = await connect(tmp_path / "ongoing.db")
    await c.execute(
        "INSERT INTO sources (id, kind, display_name, config_json, enabled) "
        "VALUES ('slack:x', 'slack', 'Test Slack', '{}', 1)"
    )
    await c.commit()
    try:
        yield c
    finally:
        await c.close()


async def _make_task(conn, *, task_id, title, urgency, status="open"):
    await conn.execute(
        "INSERT INTO tasks (id, title, title_source, urgency, importance, environment, category, "
        "priority_source, priority_score, status) "
        "VALUES (?, ?, 'auto', ?, 2, 'prod', 'incident', 'auto', 100, ?)",
        (task_id, title, urgency, status),
    )
    await conn.commit()


async def _link_thread_with_message(conn, *, task_id, thread_id, source, thread_key, text):
    await ensure_thread(conn, thread_id, source, thread_key)
    await ingest_message(
        conn,
        IncomingMessage(
            source=source,
            external_id=f"{thread_id}-m1",
            thread_key=thread_key,
            author="alice",
            author_display="Alice",
            text=text,
            ts="2026-07-17T09:00:00Z",
            deep_link="https://example.com/msg/1",
        ),
        thread_id,
    )
    await conn.execute(
        "INSERT INTO task_threads (task_id, thread_id) VALUES (?, ?)", (task_id, thread_id)
    )
    await conn.commit()


@pytest.fixture
def config(tmp_path):
    cfg = AppConfig(data_dir=tmp_path / "quietdesk_data")
    cfg.ensure_dirs()
    return cfg


@pytest.mark.asyncio
async def test_sync_creates_one_folder_per_open_task_with_priority_prefix(conn, config):
    await _make_task(conn, task_id="task-1", title="Acme prod outage", urgency=3)
    await _link_thread_with_message(
        conn, task_id="task-1", thread_id="thread-1", source="slack:x",
        thread_key="c1:t1", text="server is down",
    )

    await sync_ongoing_folders(conn, config)

    ongoing_root = config.data_dir.parent / "ongoing"
    dirs = list(ongoing_root.iterdir())
    assert len(dirs) == 1
    task_dir = dirs[0]
    assert task_dir.name == "1-acme-prod-outage"  # urgency 3 -> tier "1"

    claude_md = (task_dir / "CLAUDE.md").read_text()
    assert "Acme prod outage" in claude_md
    assert "server is down" in claude_md
    assert "https://example.com/msg/1" in claude_md

    marker = (task_dir / ".task_id").read_text().strip()
    assert marker == "task-1"


@pytest.mark.asyncio
async def test_sync_is_idempotent_and_updates_content_on_new_messages(conn, config):
    await _make_task(conn, task_id="task-1", title="Some task", urgency=2)
    await _link_thread_with_message(
        conn, task_id="task-1", thread_id="thread-1", source="slack:x",
        thread_key="c1:t1", text="first message",
    )
    await sync_ongoing_folders(conn, config)

    await ingest_message(
        conn,
        IncomingMessage(
            source="slack:x",
            external_id="thread-1-m2",
            thread_key="c1:t1",
            author="bob",
            text="a follow-up message",
            ts="2026-07-17T09:05:00Z",
        ),
        "thread-1",
    )
    await conn.commit()

    await sync_ongoing_folders(conn, config)

    ongoing_root = config.data_dir.parent / "ongoing"
    dirs = list(ongoing_root.iterdir())
    assert len(dirs) == 1  # not duplicated
    claude_md = (dirs[0] / "CLAUDE.md").read_text()
    assert "first message" in claude_md
    assert "a follow-up message" in claude_md


@pytest.mark.asyncio
async def test_sync_removes_stale_folder_when_task_is_done(conn, config):
    await _make_task(conn, task_id="task-1", title="Will be closed", urgency=2)
    await _link_thread_with_message(
        conn, task_id="task-1", thread_id="thread-1", source="slack:x",
        thread_key="c1:t1", text="hello",
    )
    await sync_ongoing_folders(conn, config)
    ongoing_root = config.data_dir.parent / "ongoing"
    assert len(list(ongoing_root.iterdir())) == 1

    await conn.execute("UPDATE tasks SET status = 'done' WHERE id = 'task-1'")
    await conn.commit()

    await sync_ongoing_folders(conn, config)
    assert list(ongoing_root.iterdir()) == []


@pytest.mark.asyncio
async def test_sync_renames_folder_when_title_or_tier_changes(conn, config):
    await _make_task(conn, task_id="task-1", title="Original title", urgency=1)
    await _link_thread_with_message(
        conn, task_id="task-1", thread_id="thread-1", source="slack:x",
        thread_key="c1:t1", text="hello",
    )
    await sync_ongoing_folders(conn, config)
    ongoing_root = config.data_dir.parent / "ongoing"
    assert [d.name for d in ongoing_root.iterdir()] == ["3-original-title"]

    # title AND tier both change (urgency 1 -> 3)
    await conn.execute(
        "UPDATE tasks SET title = 'Renamed title', urgency = 3 WHERE id = 'task-1'"
    )
    await conn.commit()

    await sync_ongoing_folders(conn, config)
    dirs = [d.name for d in ongoing_root.iterdir()]
    assert dirs == ["1-renamed-title"]


@pytest.mark.asyncio
async def test_sync_never_reads_content_back_write_only(conn, config):
    """A user hand-edit of a synced CLAUDE.md must never be read back or
    preserved -- the whole point of "write-only" (SPEC.md §8)."""
    await _make_task(conn, task_id="task-1", title="Some task", urgency=2)
    await _link_thread_with_message(
        conn, task_id="task-1", thread_id="thread-1", source="slack:x",
        thread_key="c1:t1", text="original",
    )
    await sync_ongoing_folders(conn, config)
    ongoing_root = config.data_dir.parent / "ongoing"
    task_dir = next(ongoing_root.iterdir())
    (task_dir / "CLAUDE.md").write_text("USER HAND-EDITED THIS FILE, IGNORE ME")

    await sync_ongoing_folders(conn, config)

    claude_md = (task_dir / "CLAUDE.md").read_text()
    assert "USER HAND-EDITED" not in claude_md
    assert "original" in claude_md
