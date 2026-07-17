"""Tests for quietdesk.service against a fixtures-seeded scratch DB.

No MCP transport involved here — these exercise the service layer directly,
the way both the (future) web UI and mcp/server.py's thin wrappers do.
"""

from __future__ import annotations

import json

import pytest

from quietdesk import service
from quietdesk.models import PluginManifest, ReactionSupport


class FakeSender:
    """Minimal in-memory Sender for source 'slack:enneo' only, used to
    exercise the "sender registered" branches without a real integration."""

    source_id = "slack:enneo"
    manifest = PluginManifest(
        name="fake-slack",
        version="0.0.1",
        protocol_version="1",
        reactions=ReactionSupport.any,
        read_cursor=True,
    )

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str | None]] = []
        self.read_marks: list[tuple[str, str]] = []
        self.added_reactions: list[tuple[str, str]] = []
        self.removed_reactions: list[tuple[str, str]] = []

    async def send_reply(self, thread_key, text, reply_to_external_id):
        self.sent.append((thread_key, text, reply_to_external_id))
        return "sent-ext-id-123"

    async def send_voice(self, thread_key, audio_path, reply_to_external_id):
        raise NotImplementedError

    async def add_reaction(self, message_external_id, emoji):
        self.added_reactions.append((message_external_id, emoji))

    async def remove_reaction(self, message_external_id, emoji):
        self.removed_reactions.append((message_external_id, emoji))

    async def mark_read(self, thread_key, up_to_external_id):
        self.read_marks.append((thread_key, up_to_external_id))


async def _task_id_by_title_substr(conn, substr: str) -> str:
    row = await (
        await conn.execute("SELECT id FROM tasks WHERE title LIKE ?", (f"%{substr}%",))
    ).fetchone()
    assert row is not None, f"no fixture task matching {substr!r}"
    return row["id"]


async def _first_thread_and_message(conn, task_id: str):
    thread_row = await (
        await conn.execute(
            "SELECT th.id, th.source, th.thread_key FROM threads th "
            "JOIN task_threads tt ON tt.thread_id = th.id WHERE tt.task_id = ? LIMIT 1",
            (task_id,),
        )
    ).fetchone()
    msg_row = await (
        await conn.execute(
            "SELECT id, external_id FROM messages WHERE thread_id = ? ORDER BY ts LIMIT 1",
            (thread_row["id"],),
        )
    ).fetchone()
    return thread_row, msg_row


# --- list_tasks / get_thread_context ---------------------------------------


async def test_list_tasks_default_open(db):
    tasks = await service.list_tasks(db)
    assert all(t["status"] == "open" for t in tasks)
    assert len(tasks) >= 1


async def test_list_tasks_filtered_by_source(db):
    tasks = await service.list_tasks(db, source="telegram:personal")
    assert tasks
    assert all(t["status"] == "open" for t in tasks)
    # cross-check against a direct join
    task_id = await _task_id_by_title_substr(db, "demo env access")
    assert any(t["id"] == task_id for t in tasks)


async def test_get_thread_context_has_messages(db):
    task_id = await _task_id_by_title_substr(db, "Acme: invoice import")
    ctx = await service.get_thread_context(db, task_id)
    assert ctx["task"]["id"] == task_id
    assert len(ctx["threads"]) == 1
    thread = ctx["threads"][0]
    assert len(thread["messages"]) == 4
    # the fixture put a 🙏 reaction on the last message
    assert thread["messages"][-1]["reactions"] == [{"emoji": "🙏", "author": "U_MARIA"}]


async def test_get_thread_context_unknown_task_raises(db):
    with pytest.raises(service.ServiceError):
        await service.get_thread_context(db, "task-does-not-exist")


# --- send_reply: no sender registered must fail gracefully, not crash -----


async def test_send_reply_no_sender_registered_fails_gracefully(db):
    task_id = await _task_id_by_title_substr(db, "Acme: invoice import")
    thread_row, msg_row = await _first_thread_and_message(db, task_id)

    outbox_id = await service.draft_reply(
        db, task_id, thread_row["id"], "on it", reply_to_external_id=msg_row["external_id"]
    )
    result = await service.send_reply(db, outbox_id, {})  # empty registry

    assert result["status"] == "failed"
    assert "no sender registered" in result["error"]

    row = await (
        await db.execute("SELECT status, sent_external_id FROM outbox WHERE id = ?", (outbox_id,))
    ).fetchone()
    assert row["status"] == "failed"
    assert row["sent_external_id"] is None


async def test_send_reply_with_registered_sender_succeeds(db):
    task_id = await _task_id_by_title_substr(db, "Acme: invoice import")
    thread_row, msg_row = await _first_thread_and_message(db, task_id)
    fake = FakeSender()

    outbox_id = await service.draft_reply(db, task_id, thread_row["id"], "on it")
    result = await service.send_reply(db, outbox_id, {"slack:enneo": fake})

    assert result["status"] == "sent"
    assert result["sent_external_id"] == "sent-ext-id-123"
    assert fake.sent == [(thread_row["thread_key"], "on it", None)]

    row = await (
        await db.execute("SELECT status, sent_external_id, sent_at FROM outbox WHERE id = ?", (outbox_id,))
    ).fetchone()
    assert row["status"] == "sent"
    assert row["sent_external_id"] == "sent-ext-id-123"
    assert row["sent_at"] is not None


async def test_send_reply_sender_raises_marks_failed_not_crash(db):
    task_id = await _task_id_by_title_substr(db, "Acme: invoice import")
    thread_row, _ = await _first_thread_and_message(db, task_id)

    class BoomSender(FakeSender):
        async def send_reply(self, thread_key, text, reply_to_external_id):
            raise RuntimeError("network is down")

    outbox_id = await service.draft_reply(db, task_id, thread_row["id"], "on it")
    result = await service.send_reply(db, outbox_id, {"slack:enneo": BoomSender()})

    assert result["status"] == "failed"
    assert "network is down" in result["error"]


# --- mark_read: genuinely separate from send_reply -------------------------


async def test_mark_read_is_independent_of_send_reply(db):
    task_id = await _task_id_by_title_substr(db, "Acme: invoice import")
    thread_row, msg_row = await _first_thread_and_message(db, task_id)

    # mark_read with no sender registered still updates the local cursor,
    # and does NOT require (or perform) any send_reply.
    result = await service.mark_read(db, task_id, thread_row["id"], msg_row["external_id"], {})
    assert result["status"] == "ok"
    assert result["source_cursor_updated"] is False

    cursor_row = await (
        await db.execute(
            "SELECT up_to_external_id FROM read_cursors WHERE source = ? AND thread_key = ?",
            (thread_row["source"], thread_row["thread_key"]),
        )
    ).fetchone()
    assert cursor_row["up_to_external_id"] == msg_row["external_id"]

    # no outbox row was created or touched by mark_read
    outbox_count = await (
        await db.execute("SELECT COUNT(*) AS n FROM outbox WHERE task_id = ?", (task_id,))
    ).fetchone()
    assert outbox_count["n"] == 0


async def test_mark_read_forwards_to_sender_with_read_cursor_capability(db):
    task_id = await _task_id_by_title_substr(db, "Acme: invoice import")
    thread_row, msg_row = await _first_thread_and_message(db, task_id)
    fake = FakeSender()  # manifest.read_cursor = True

    result = await service.mark_read(
        db, task_id, thread_row["id"], msg_row["external_id"], {"slack:enneo": fake}
    )
    assert result["source_cursor_updated"] is True
    assert fake.read_marks == [(thread_row["thread_key"], msg_row["external_id"])]


async def test_mark_read_does_not_forward_when_manifest_declares_no_read_cursor(db):
    task_id = await _task_id_by_title_substr(db, "Acme: invoice import")
    thread_row, msg_row = await _first_thread_and_message(db, task_id)
    fake = FakeSender()
    fake.manifest = PluginManifest(
        name="fake-slack", version="0.0.1", protocol_version="1", read_cursor=False
    )

    result = await service.mark_read(
        db, task_id, thread_row["id"], msg_row["external_id"], {"slack:enneo": fake}
    )
    assert result["source_cursor_updated"] is False
    assert fake.read_marks == []


# --- reactions ---------------------------------------------------------------


async def test_add_and_remove_reaction_local_mirror_without_sender(db):
    task_id = await _task_id_by_title_substr(db, "Acme: invoice import")
    _, msg_row = await _first_thread_and_message(db, task_id)

    result = await service.add_reaction(db, msg_row["id"], "+1", {})
    assert result == {"status": "ok", "forwarded_to_source": False}
    row = await (
        await db.execute(
            "SELECT COUNT(*) AS n FROM reactions WHERE message_id = ? AND emoji = ?",
            (msg_row["id"], "+1"),
        )
    ).fetchone()
    assert row["n"] == 1

    result = await service.remove_reaction(db, msg_row["id"], "+1", {})
    assert result == {"status": "ok", "forwarded_to_source": False}
    row = await (
        await db.execute(
            "SELECT COUNT(*) AS n FROM reactions WHERE message_id = ? AND emoji = ?",
            (msg_row["id"], "+1"),
        )
    ).fetchone()
    assert row["n"] == 0


async def test_add_reaction_forwards_to_registered_sender(db):
    task_id = await _task_id_by_title_substr(db, "Acme: invoice import")
    _, msg_row = await _first_thread_and_message(db, task_id)
    fake = FakeSender()

    result = await service.add_reaction(db, msg_row["id"], "tada", {"slack:enneo": fake})
    assert result["forwarded_to_source"] is True
    assert fake.added_reactions == [(msg_row["external_id"], "tada")]


# --- set_priority writes a corrections row ----------------------------------


async def test_set_priority_writes_corrections_row_and_sets_manual(db):
    task_id = await _task_id_by_title_substr(db, "#eng-updates")

    before = await (
        await db.execute("SELECT priority_source FROM tasks WHERE id = ?", (task_id,))
    ).fetchone()
    assert before["priority_source"] == "auto"

    await service.set_priority(
        db, task_id, urgency=3, importance=3, environment="prod", category="incident"
    )

    after = await (
        await db.execute(
            "SELECT urgency, importance, environment, category, priority_source FROM tasks WHERE id = ?",
            (task_id,),
        )
    ).fetchone()
    assert after["urgency"] == 3
    assert after["importance"] == 3
    assert after["environment"] == "prod"
    assert after["category"] == "incident"
    assert after["priority_source"] == "manual"

    corr = await (
        await db.execute(
            "SELECT kind, before_json, after_json FROM corrections WHERE kind = 'priority' AND task_id = ?",
            (task_id,),
        )
    ).fetchone()
    assert corr is not None
    before_json = json.loads(corr["before_json"])
    after_json = json.loads(corr["after_json"])
    assert before_json["priority_source"] == "auto"
    assert after_json["priority_source"] == "manual"
    assert after_json["urgency"] == 3


async def test_set_priority_unknown_task_raises(db):
    with pytest.raises(service.ServiceError):
        await service.set_priority(db, "nope", 1, 1, "unknown", "fyi")


# --- merge_tasks / split_task bookkeeping ------------------------------------


async def test_merge_tasks_repoints_threads_and_marks_others_done(db):
    keep_id = await _task_id_by_title_substr(db, "Acme: invoice import")
    other_id = await _task_id_by_title_substr(db, "#eng-updates")

    keep_threads_before = {
        r["thread_id"]
        for r in await (
            await db.execute("SELECT thread_id FROM task_threads WHERE task_id = ?", (keep_id,))
        ).fetchall()
    }
    other_threads = {
        r["thread_id"]
        for r in await (
            await db.execute("SELECT thread_id FROM task_threads WHERE task_id = ?", (other_id,))
        ).fetchall()
    }
    assert other_threads  # sanity: the fixture task has a thread

    await service.merge_tasks(db, [keep_id, other_id], keep_id)

    keep_threads_after = {
        r["thread_id"]
        for r in await (
            await db.execute("SELECT thread_id FROM task_threads WHERE task_id = ?", (keep_id,))
        ).fetchall()
    }
    assert keep_threads_after == keep_threads_before | other_threads

    other_task_threads = await (
        await db.execute("SELECT COUNT(*) AS n FROM task_threads WHERE task_id = ?", (other_id,))
    ).fetchone()
    assert other_task_threads["n"] == 0

    other_status = await (
        await db.execute("SELECT status FROM tasks WHERE id = ?", (other_id,))
    ).fetchone()
    assert other_status["status"] == "done"

    corr = await (
        await db.execute(
            "SELECT before_json, after_json FROM corrections WHERE kind = 'merge' AND task_id = ?",
            (keep_id,),
        )
    ).fetchone()
    assert corr is not None
    assert json.loads(corr["after_json"])["keep_task_id"] == keep_id


async def test_merge_tasks_rejects_an_unknown_task_id(db):
    keep_id = await _task_id_by_title_substr(db, "Acme: invoice import")

    with pytest.raises(service.ServiceError):
        await service.merge_tasks(db, [keep_id, "does-not-exist"], keep_id)

    # Must not have silently touched anything.
    still_open = await (
        await db.execute("SELECT status FROM tasks WHERE id = ?", (keep_id,))
    ).fetchone()
    assert still_open["status"] == "open"


async def test_split_task_creates_new_task_and_repoints_threads(db):
    task_id = await _task_id_by_title_substr(db, "Acme: invoice import")
    thread_row, _ = await _first_thread_and_message(db, task_id)

    new_task_id = await service.split_task(db, task_id, [thread_row["id"]], "Acme: split-out topic")
    assert new_task_id != task_id

    new_task = await (
        await db.execute("SELECT title, status FROM tasks WHERE id = ?", (new_task_id,))
    ).fetchone()
    assert new_task["title"] == "Acme: split-out topic"
    assert new_task["status"] == "open"

    old_link = await (
        await db.execute(
            "SELECT 1 FROM task_threads WHERE task_id = ? AND thread_id = ?",
            (task_id, thread_row["id"]),
        )
    ).fetchone()
    assert old_link is None

    new_link = await (
        await db.execute(
            "SELECT 1 FROM task_threads WHERE task_id = ? AND thread_id = ?",
            (new_task_id, thread_row["id"]),
        )
    ).fetchone()
    assert new_link is not None

    corr = await (
        await db.execute(
            "SELECT after_json FROM corrections WHERE kind = 'split' AND task_id = ?", (task_id,)
        )
    ).fetchone()
    assert corr is not None
    assert json.loads(corr["after_json"])["new_task_id"] == new_task_id


async def test_split_task_unlinked_thread_raises(db):
    task_id = await _task_id_by_title_substr(db, "Acme: invoice import")
    with pytest.raises(service.ServiceError):
        await service.split_task(db, task_id, ["thread-does-not-exist"], "x")


# --- misc task lifecycle ------------------------------------------------------


async def test_move_to_done(db):
    task_id = await _task_id_by_title_substr(db, "#eng-updates")
    await service.move_to_done(db, task_id)
    row = await (await db.execute("SELECT status FROM tasks WHERE id = ?", (task_id,))).fetchone()
    assert row["status"] == "done"


async def test_move_to_done_unknown_task_raises(db):
    with pytest.raises(service.ServiceError):
        await service.move_to_done(db, "nope")


async def test_add_manual_item_creates_standalone_task_and_preserves_notes(db):
    task_id = await service.add_manual_item(db, "Renew SSL cert", notes="expires in 30 days")

    row = await (
        await db.execute(
            "SELECT title, status, urgency, importance, environment, category FROM tasks WHERE id = ?",
            (task_id,),
        )
    ).fetchone()
    assert row["title"] == "Renew SSL cert"
    assert row["status"] == "open"
    assert (row["urgency"], row["importance"], row["environment"], row["category"]) == (
        2,
        2,
        "unknown",
        "fyi",
    )

    linked = await (
        await db.execute("SELECT COUNT(*) AS n FROM task_threads WHERE task_id = ?", (task_id,))
    ).fetchone()
    assert linked["n"] == 0

    corr = await (
        await db.execute(
            "SELECT after_json FROM corrections WHERE kind = 'manual_item' AND task_id = ?",
            (task_id,),
        )
    ).fetchone()
    assert corr is not None
    assert json.loads(corr["after_json"])["notes"] == "expires in 30 days"


async def test_remember_appends_timestamped_fact(tmp_path):
    memory_dir = tmp_path / "memory"
    await service.remember("reply to Maria in English, formal", memory_dir)
    await service.remember("client Acme is prod", memory_dir)

    notes = (memory_dir / "notes.md").read_text(encoding="utf-8")
    assert "reply to Maria in English, formal" in notes
    assert "client Acme is prod" in notes
    assert notes.count("- [") == 2
