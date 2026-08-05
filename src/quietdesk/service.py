"""Shared async service layer over the SQLite schema (storage.py).

Both the MCP server (`quietdesk.mcp.server`) and the web UI are meant to
call into this module so tool/route logic is never duplicated (SPEC.md
§11: "thin wrappers around the same service layer the UI uses").

Every function here takes an already-open `aiosqlite.Connection` as its
first argument (dependency-injected by the caller) rather than opening its
own — this module holds no global state and manages no connection
lifecycle itself.

Sender registry: `send_reply`, `mark_read`, `add_reaction`, and
`remove_reaction` all accept a `sender_registry: dict[str, Sender]` mapping
a `sources.id` value (e.g. "slack:enneo") to a live `Sender` implementation.
No live senders exist yet (they're a parallel stream, see
`outbox/senders.py`) — callers are expected to pass `{}` for now, and every
function here handles a missing registry entry gracefully (a clear
"failed"/error result), never a crash.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite

from quietdesk.models import Sender
from quietdesk.storage import mark_read_cursor

SenderRegistry = dict[str, Sender]


class ServiceError(Exception):
    """Raised for caller errors (unknown id, etc) — never for a missing
    Sender, which is a normal, handled condition, not an exception."""


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _task_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "title": row["title"],
        "title_source": row["title_source"],
        "urgency": row["urgency"],
        "importance": row["importance"],
        "environment": row["environment"],
        "category": row["category"],
        "clients_affected": json.loads(row["clients_affected_json"]),
        "priority_source": row["priority_source"],
        "priority_score": row["priority_score"],
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "claude_mode": row["claude_mode"],
        "claude_mode_source": row["claude_mode_source"],
        "project_id": row["project_id"],
        "project_source": row["project_source"],
        "requires_user_decision": bool(row["requires_user_decision"]),
        "auto_closed_reason": row["auto_closed_reason"],
        "auto_closed_at": row["auto_closed_at"],
    }


def _project_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "path": row["path"],
        "description": row["description"],
        "hints": json.loads(row["hints_json"]),
        "created_at": row["created_at"],
        "muted_until": row["muted_until"],
    }


# --- Reads ---------------------------------------------------------------


async def list_tasks(
    conn: aiosqlite.Connection, status: str | None = "open", source: str | None = None
) -> list[dict[str, Any]]:
    """List tasks, optionally filtered by `status` (pass None for all statuses)
    and/or by `source` (a `sources.id`, e.g. "slack:enneo"), sorted by
    priority then recency."""
    params: list[Any] = []
    if source is None:
        sql = "SELECT * FROM tasks"
        if status is not None:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY priority_score DESC, updated_at DESC"
    else:
        sql = (
            "SELECT DISTINCT t.* FROM tasks t "
            "JOIN task_threads tt ON tt.task_id = t.id "
            "JOIN threads th ON th.id = tt.thread_id "
            "WHERE th.source = ?"
        )
        params.append(source)
        if status is not None:
            sql += " AND t.status = ?"
            params.append(status)
        sql += " ORDER BY t.priority_score DESC, t.updated_at DESC"

    rows = await (await conn.execute(sql, params)).fetchall()
    return [_task_to_dict(r) for r in rows]


async def get_thread_context(conn: aiosqlite.Connection, task_id: str) -> dict[str, Any]:
    """Full context for one task: its fields plus every linked thread and
    the messages (with reactions) in each — enough for an agent to work the
    task without any further lookups."""
    task_row = await (
        await conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))
    ).fetchone()
    if task_row is None:
        raise ServiceError(f"task {task_id!r} not found")

    thread_rows = await (
        await conn.execute(
            "SELECT th.* FROM threads th "
            "JOIN task_threads tt ON tt.thread_id = th.id "
            "WHERE tt.task_id = ? ORDER BY th.last_message_at",
            (task_id,),
        )
    ).fetchall()

    threads = []
    for th in thread_rows:
        msg_rows = await (
            await conn.execute(
                "SELECT * FROM messages WHERE thread_id = ? ORDER BY ts", (th["id"],)
            )
        ).fetchall()
        messages = []
        for m in msg_rows:
            reaction_rows = await (
                await conn.execute(
                    "SELECT emoji, author FROM reactions WHERE message_id = ?", (m["id"],)
                )
            ).fetchall()
            messages.append(
                {
                    "id": m["id"],
                    "external_id": m["external_id"],
                    "author": m["author"],
                    "author_display": m["author_display"],
                    "text": m["text"],
                    "ts": m["ts"],
                    "edited_at": m["edited_at"],
                    "deep_link": m["deep_link"],
                    "reply_to_external_id": m["reply_to_external_id"],
                    "reactions": [
                        {"emoji": r["emoji"], "author": r["author"]} for r in reaction_rows
                    ],
                }
            )
        threads.append(
            {
                "id": th["id"],
                "source": th["source"],
                "thread_key": th["thread_key"],
                "title": th["title"],
                "title_source": th["title_source"],
                "summary": th["summary"],
                "last_message_at": th["last_message_at"],
                "messages": messages,
            }
        )

    return {"task": _task_to_dict(task_row), "threads": threads}


# --- Outbox (draft / send) ------------------------------------------------


async def draft_reply(
    conn: aiosqlite.Connection,
    task_id: str,
    thread_id: str,
    text: str,
    reply_to_external_id: str | None = None,
) -> str:
    """Write a reply draft to the outbox. Does NOT send it — `send_reply`
    is a separate, explicit step (SPEC.md: outbound only on explicit
    command, always through a preview)."""
    outbox_id = _new_id("outbox")
    await conn.execute(
        "INSERT INTO outbox (id, task_id, thread_id, kind, text, reply_to_external_id, status) "
        "VALUES (?, ?, ?, 'text', ?, ?, 'draft')",
        (outbox_id, task_id, thread_id, text, reply_to_external_id),
    )
    await conn.commit()
    return outbox_id


async def send_reply(
    conn: aiosqlite.Connection, outbox_id: str, sender_registry: SenderRegistry
) -> dict[str, Any]:
    """Send a drafted outbox reply via the `Sender` registered for its
    thread's source. If no sender is registered (the common case until the
    senders stream lands), the outbox row is marked 'failed' with a clear
    reason — this never raises for that case."""
    outbox_row = await (
        await conn.execute("SELECT * FROM outbox WHERE id = ?", (outbox_id,))
    ).fetchone()
    if outbox_row is None:
        raise ServiceError(f"outbox row {outbox_id!r} not found")

    thread_row = await (
        await conn.execute(
            "SELECT source, thread_key FROM threads WHERE id = ?", (outbox_row["thread_id"],)
        )
    ).fetchone()
    if thread_row is None:
        raise ServiceError(f"thread {outbox_row['thread_id']!r} not found")
    source = thread_row["source"]

    sender = sender_registry.get(source)
    if sender is None:
        error = f"no sender registered for source {source!r}; cannot send"
        await conn.execute("UPDATE outbox SET status = 'failed' WHERE id = ?", (outbox_id,))
        await conn.commit()
        return {"status": "failed", "error": error}

    try:
        sent_external_id = await sender.send_reply(
            thread_row["thread_key"], outbox_row["text"], outbox_row["reply_to_external_id"]
        )
    except Exception as exc:  # noqa: BLE001 - a sender failure must never crash the service
        await conn.execute("UPDATE outbox SET status = 'failed' WHERE id = ?", (outbox_id,))
        await conn.commit()
        return {"status": "failed", "error": f"sender.send_reply raised: {exc}"}

    now = _now()
    await conn.execute(
        "UPDATE outbox SET status = 'sent', sent_external_id = ?, sent_at = ? WHERE id = ?",
        (sent_external_id, now, outbox_id),
    )
    await conn.commit()
    return {"status": "sent", "sent_external_id": sent_external_id}


# --- Read cursor (deliberately separate from send_reply) ------------------


async def mark_read(
    conn: aiosqlite.Connection,
    task_id: str,
    thread_id: str,
    up_to_external_id: str,
    sender_registry: SenderRegistry,
) -> dict[str, Any]:
    """Explicit read-cursor call. Always updates the local `read_cursors`
    mirror; additionally forwards to the source itself only when a sender
    is registered for it AND that sender's manifest declares
    `read_cursor = True`. Deliberately a separate action from `send_reply` —
    never call this from inside send_reply, and never call it implicitly."""
    thread_row = await (
        await conn.execute(
            "SELECT source, thread_key FROM threads WHERE id = ?", (thread_id,)
        )
    ).fetchone()
    if thread_row is None:
        raise ServiceError(f"thread {thread_id!r} not found")
    linked = await (
        await conn.execute(
            "SELECT 1 FROM task_threads WHERE task_id = ? AND thread_id = ?",
            (task_id, thread_id),
        )
    ).fetchone()
    if linked is None:
        raise ServiceError(f"thread {thread_id!r} is not linked to task {task_id!r}")

    source = thread_row["source"]
    await mark_read_cursor(conn, source, thread_row["thread_key"], up_to_external_id)
    await conn.commit()

    sender = sender_registry.get(source)
    forwarded = False
    if sender is not None and getattr(sender, "manifest", None) and sender.manifest.read_cursor:
        await sender.mark_read(thread_row["thread_key"], up_to_external_id)
        forwarded = True

    return {"status": "ok", "source_cursor_updated": forwarded}


# --- Reactions -------------------------------------------------------------

LOCAL_REACTION_AUTHOR = "me"
"""Author tag used for reactions added/removed by the local user through
this service (as opposed to reactions ingested from a collector poll)."""


async def _message_row(conn: aiosqlite.Connection, message_id: int) -> aiosqlite.Row:
    row = await (
        await conn.execute(
            "SELECT id, source, external_id FROM messages WHERE id = ?", (message_id,)
        )
    ).fetchone()
    if row is None:
        raise ServiceError(f"message {message_id!r} not found")
    return row


async def add_reaction(
    conn: aiosqlite.Connection, message_id: int, emoji: str, sender_registry: SenderRegistry
) -> dict[str, Any]:
    """Record a reaction locally immediately (so the mirror reflects it
    regardless of registry availability), then forward it to the source if
    a sender is registered for it."""
    message = await _message_row(conn, message_id)
    await conn.execute(
        "INSERT INTO reactions (message_id, emoji, author) VALUES (?, ?, ?) "
        "ON CONFLICT (message_id, emoji, author) DO NOTHING",
        (message_id, emoji, LOCAL_REACTION_AUTHOR),
    )
    await conn.commit()

    sender = sender_registry.get(message["source"])
    forwarded = False
    if sender is not None:
        await sender.add_reaction(message["external_id"], emoji)
        forwarded = True
    return {"status": "ok", "forwarded_to_source": forwarded}


async def remove_reaction(
    conn: aiosqlite.Connection, message_id: int, emoji: str, sender_registry: SenderRegistry
) -> dict[str, Any]:
    """Mirror of `add_reaction`: removes the local record immediately, then
    forwards the removal to the source if a sender is registered."""
    message = await _message_row(conn, message_id)
    await conn.execute(
        "DELETE FROM reactions WHERE message_id = ? AND emoji = ? AND author = ?",
        (message_id, emoji, LOCAL_REACTION_AUTHOR),
    )
    await conn.commit()

    sender = sender_registry.get(message["source"])
    forwarded = False
    if sender is not None:
        await sender.remove_reaction(message["external_id"], emoji)
        forwarded = True
    return {"status": "ok", "forwarded_to_source": forwarded}


# --- Priority / corrections -------------------------------------------------


async def set_priority(
    conn: aiosqlite.Connection,
    task_id: str,
    urgency: int,
    importance: int,
    environment: str,
    category: str,
) -> None:
    """Manually set a task's priority-relevant fields. Sets
    `priority_source='manual'` so automatic reclassification never lowers or
    overrides it again (SPEC.md §4.6), and logs a `corrections` row."""
    before_row = await (
        await conn.execute(
            "SELECT urgency, importance, environment, category, priority_source "
            "FROM tasks WHERE id = ?",
            (task_id,),
        )
    ).fetchone()
    if before_row is None:
        raise ServiceError(f"task {task_id!r} not found")
    before = dict(before_row)

    await conn.execute(
        "UPDATE tasks SET urgency = ?, importance = ?, environment = ?, category = ?, "
        "priority_source = 'manual', updated_at = ? WHERE id = ?",
        (urgency, importance, environment, category, _now(), task_id),
    )
    after = {
        "urgency": urgency,
        "importance": importance,
        "environment": environment,
        "category": category,
        "priority_source": "manual",
    }
    await conn.execute(
        "INSERT INTO corrections (kind, task_id, before_json, after_json) "
        "VALUES ('priority', ?, ?, ?)",
        (task_id, json.dumps(before), json.dumps(after)),
    )
    await conn.commit()


# --- Merge / split -----------------------------------------------------------


async def merge_tasks(
    conn: aiosqlite.Connection, task_ids: list[str], keep_task_id: str
) -> None:
    """Re-point all `task_threads` rows from every task in `task_ids` other
    than `keep_task_id` onto `keep_task_id`, then mark those merged-away
    tasks `status='done'` (bookkeeping choice: they stay in the DB, findable
    by id/history, just no longer open — nothing references a task row that
    would need cascading deletes). Logs one `corrections` row (kind='merge')
    on `keep_task_id`."""
    if keep_task_id not in task_ids:
        raise ServiceError(f"keep_task_id {keep_task_id!r} must be one of task_ids")

    placeholders = ",".join("?" for _ in task_ids)
    existing = await (
        await conn.execute(f"SELECT id FROM tasks WHERE id IN ({placeholders})", task_ids)
    ).fetchall()
    missing = set(task_ids) - {r["id"] for r in existing}
    if missing:
        raise ServiceError(f"unknown task id(s): {sorted(missing)!r}")

    merged_away = [t for t in task_ids if t != keep_task_id]
    for old_id in merged_away:
        thread_rows = await (
            await conn.execute("SELECT thread_id FROM task_threads WHERE task_id = ?", (old_id,))
        ).fetchall()
        for row in thread_rows:
            await conn.execute(
                "INSERT INTO task_threads (task_id, thread_id) VALUES (?, ?) "
                "ON CONFLICT (task_id, thread_id) DO NOTHING",
                (keep_task_id, row["thread_id"]),
            )
        await conn.execute("DELETE FROM task_threads WHERE task_id = ?", (old_id,))
        await conn.execute(
            "UPDATE tasks SET status = 'done', updated_at = ? WHERE id = ?", (_now(), old_id)
        )

    await conn.execute(
        "INSERT INTO corrections (kind, task_id, before_json, after_json) "
        "VALUES ('merge', ?, ?, ?)",
        (
            keep_task_id,
            json.dumps({"task_ids": task_ids}),
            json.dumps({"keep_task_id": keep_task_id, "merged_away": merged_away}),
        ),
    )
    await conn.commit()


async def split_task(
    conn: aiosqlite.Connection,
    task_id: str,
    thread_ids_to_split_out: list[str],
    new_title: str,
) -> str:
    """Create a new task titled `new_title`, re-point the given
    `task_threads` rows from `task_id` onto it (the priority fields are
    copied from the original task as a starting point — reclassification
    will re-derive them for the new task same as any other), and log a
    `corrections` row (kind='split') on the original task. Returns the new
    task's id."""
    source_row = await (
        await conn.execute(
            "SELECT urgency, importance, environment, category, clients_affected_json "
            "FROM tasks WHERE id = ?",
            (task_id,),
        )
    ).fetchone()
    if source_row is None:
        raise ServiceError(f"task {task_id!r} not found")

    new_task_id = _new_id("task")
    await conn.execute(
        "INSERT INTO tasks (id, title, title_source, urgency, importance, environment, "
        "category, clients_affected_json, priority_source) "
        "VALUES (?, ?, 'manual', ?, ?, ?, ?, ?, 'auto')",
        (
            new_task_id,
            new_title,
            source_row["urgency"],
            source_row["importance"],
            source_row["environment"],
            source_row["category"],
            source_row["clients_affected_json"],
        ),
    )

    for thread_id in thread_ids_to_split_out:
        linked = await (
            await conn.execute(
                "SELECT 1 FROM task_threads WHERE task_id = ? AND thread_id = ?",
                (task_id, thread_id),
            )
        ).fetchone()
        if linked is None:
            raise ServiceError(f"thread {thread_id!r} is not linked to task {task_id!r}")
        await conn.execute(
            "DELETE FROM task_threads WHERE task_id = ? AND thread_id = ?", (task_id, thread_id)
        )
        await conn.execute(
            "INSERT INTO task_threads (task_id, thread_id) VALUES (?, ?) "
            "ON CONFLICT (task_id, thread_id) DO NOTHING",
            (new_task_id, thread_id),
        )

    await conn.execute(
        "INSERT INTO corrections (kind, task_id, before_json, after_json) "
        "VALUES ('split', ?, ?, ?)",
        (
            task_id,
            json.dumps({"task_id": task_id, "thread_ids": thread_ids_to_split_out}),
            json.dumps({"new_task_id": new_task_id, "thread_ids": thread_ids_to_split_out}),
        ),
    )
    await conn.commit()
    return new_task_id


# --- Cross-channel correlation (SPEC.md §4.9) --------------------------------
#
# `quietdesk.tasks.refs.record_thread_refs` writes `thread_refs` rows as
# messages are ingested; these two functions turn that into a *suggestion*
# the UI can show and act on -- never an automatic merge, matching the MVP
# grouping decision (1 thread = 1 task, SPEC.md §4.5).


async def _dismissed_partner_ids(conn: aiosqlite.Connection, task_id: str) -> set[str]:
    rows = await (
        await conn.execute(
            "SELECT before_json, after_json FROM corrections WHERE kind = 'related_dismissed' "
            "AND task_id = ?",
            (task_id,),
        )
    ).fetchall()
    dismissed: set[str] = set()
    for row in rows:
        pair = json.loads(row["after_json"]).get("pair", [])
        dismissed.update(p for p in pair if p != task_id)
    return dismissed


async def list_related_tasks(conn: aiosqlite.Connection, task_id: str) -> list[dict[str, Any]]:
    """Suggests other *open* tasks that may be about the same thing as
    `task_id`, based on `thread_refs` matches, excluding any pair already
    dismissed via `dismiss_related_suggestion`. Each suggestion aggregates
    every matched ref so the UI can show *why* it's suggested."""
    own_thread_rows = await (
        await conn.execute("SELECT thread_id FROM task_threads WHERE task_id = ?", (task_id,))
    ).fetchall()
    own_thread_ids = {r["thread_id"] for r in own_thread_rows}
    if not own_thread_ids:
        return []

    dismissed = await _dismissed_partner_ids(conn, task_id)
    placeholders = ",".join("?" for _ in own_thread_ids)
    own_ref_rows = await (
        await conn.execute(
            f"SELECT ref_type, ref_value FROM thread_refs WHERE thread_id IN ({placeholders})",
            list(own_thread_ids),
        )
    ).fetchall()

    matches: dict[str, list[dict[str, str]]] = {}

    async def _add_candidate_thread(other_thread_id: str, ref_type: str, ref_value: str) -> None:
        if other_thread_id in own_thread_ids:
            return
        task_row = await (
            await conn.execute(
                "SELECT t.id, t.title FROM tasks t "
                "JOIN task_threads tt ON tt.task_id = t.id "
                "WHERE tt.thread_id = ? AND t.status = 'open' AND t.id != ?",
                (other_thread_id, task_id),
            )
        ).fetchone()
        if task_row is None or task_row["id"] in dismissed:
            return
        matches.setdefault(task_row["id"], {"title": task_row["title"], "refs": []})
        matches[task_row["id"]]["refs"].append({"ref_type": ref_type, "ref_value": ref_value})

    for ref in own_ref_rows:
        if ref["ref_type"] == "self_thread_link":
            await _add_candidate_thread(ref["ref_value"], ref["ref_type"], ref["ref_value"])
            continue
        other_rows = await (
            await conn.execute(
                "SELECT thread_id FROM thread_refs WHERE ref_type = ? AND ref_value = ? "
                "AND ref_type != 'self_thread_link'",
                (ref["ref_type"], ref["ref_value"]),
            )
        ).fetchall()
        for other in other_rows:
            await _add_candidate_thread(other["thread_id"], ref["ref_type"], ref["ref_value"])

    return [
        {"task_id": tid, "title": info["title"], "matched_refs": info["refs"]}
        for tid, info in matches.items()
    ]


async def dismiss_related_suggestion(
    conn: aiosqlite.Connection, task_id: str, other_task_id: str
) -> None:
    """Records that this specific pair was reviewed and rejected, so
    `list_related_tasks` stops suggesting it -- logged as a `corrections` row
    (kind='related_dismissed') on both sides of the pair so the dismissal
    is found regardless of which task's suggestions are being listed."""
    pair = sorted([task_id, other_task_id])
    for tid in (task_id, other_task_id):
        await conn.execute(
            "INSERT INTO corrections (kind, task_id, before_json, after_json) "
            "VALUES ('related_dismissed', ?, '{}', ?)",
            (tid, json.dumps({"pair": pair})),
        )
    await conn.commit()


# --- Misc task lifecycle -----------------------------------------------------


async def move_to_done(conn: aiosqlite.Connection, task_id: str) -> None:
    result = await conn.execute(
        "UPDATE tasks SET status = 'done', updated_at = ? WHERE id = ?", (_now(), task_id)
    )
    if result.rowcount == 0:
        raise ServiceError(f"task {task_id!r} not found")
    await conn.commit()


async def auto_close_task(conn: aiosqlite.Connection, task_id: str, reason: str) -> None:
    """Vacation-mode conservative auto-close (CLAUDE.md, migration 0013) --
    a deliberately SEPARATE code path from `move_to_done`'s manual close, so
    the two are never conflated: this one always stamps
    `auto_closed_reason`/`auto_closed_at` alongside `status='done'`, giving
    the UI a visible, reversible trail ("Auto-closed: <reason>" + Reopen,
    see `reopen_task`) instead of a task silently disappearing while the
    user is away. Callers (see `main._maybe_auto_close_task`) are
    responsible for the actual auto-close *decision* -- this function only
    ever performs the write once that decision has already been made."""
    now = _now()
    result = await conn.execute(
        "UPDATE tasks SET status = 'done', auto_closed_reason = ?, auto_closed_at = ?, "
        "updated_at = ? WHERE id = ?",
        (reason, now, now, task_id),
    )
    if result.rowcount == 0:
        raise ServiceError(f"task {task_id!r} not found")
    await conn.commit()


async def reopen_task(conn: aiosqlite.Connection, task_id: str) -> None:
    """Moves a task back to `status='open'` and ALWAYS clears the auto-close
    audit trail (`auto_closed_reason`/`auto_closed_at`), regardless of how
    the task was closed -- a manually reopened auto-closed task must never
    retain a stale audit trail (CLAUDE.md)."""
    result = await conn.execute(
        "UPDATE tasks SET status = 'open', auto_closed_reason = NULL, auto_closed_at = NULL, "
        "updated_at = ? WHERE id = ?",
        (_now(), task_id),
    )
    if result.rowcount == 0:
        raise ServiceError(f"task {task_id!r} not found")
    await conn.commit()


async def list_auto_closed_tasks(conn: aiosqlite.Connection) -> list[dict[str, Any]]:
    """Tasks the vacation-mode auto-close ever touched (`auto_closed_reason
    IS NOT NULL`), most recently closed first -- regardless of current
    status, so a task the user already reopened by hand still shows up here
    as long as it's still marked `status='done'` again since (an already
    reopened task has these columns cleared, see `reopen_task`, and drops
    out naturally). Surfaces in Settings (SPEC.md's vacation-mode section)
    as the safety-net view for a task that was never opened via the normal
    Inbox (which only ever lists `status='open'` tasks, per
    `web.app._fetch_open_tasks`)."""
    rows = await (
        await conn.execute(
            "SELECT t.*, p.name AS project_name FROM tasks t "
            "LEFT JOIN projects p ON p.id = t.project_id "
            "WHERE t.auto_closed_reason IS NOT NULL "
            "ORDER BY t.auto_closed_at DESC"
        )
    ).fetchall()
    return [
        {
            "id": r["id"],
            "title": r["title"],
            "auto_closed_reason": r["auto_closed_reason"],
            "auto_closed_at": r["auto_closed_at"],
            "project_name": r["project_name"],
        }
        for r in rows
    ]


async def add_manual_item(conn: aiosqlite.Connection, title: str, notes: str = "") -> str:
    """Create a task not tied to any thread. Defaults to a neutral
    2/2/unknown/fyi priority (no urgency signal exists yet for a manually
    added item). The `tasks` table has no dedicated notes column (owned by
    a different stream's schema); if `notes` is non-empty it is preserved
    losslessly in a `corrections` row (kind='manual_item') rather than
    silently dropped or smuggled into the title field."""
    task_id = _new_id("task")
    await conn.execute(
        "INSERT INTO tasks (id, title, title_source, urgency, importance, environment, "
        "category, priority_source) VALUES (?, ?, 'manual', 2, 2, 'unknown', 'fyi', 'auto')",
        (task_id, title),
    )
    if notes:
        await conn.execute(
            "INSERT INTO corrections (kind, task_id, before_json, after_json) "
            "VALUES ('manual_item', ?, '{}', ?)",
            (task_id, json.dumps({"title": title, "notes": notes})),
        )
    await conn.commit()
    return task_id


# --- Memory ------------------------------------------------------------------


async def remember(fact: str, memory_dir: Path) -> None:
    """Append `fact` to a freeform running notes file under `memory_dir`
    (SPEC.md §10) — the layer Claude sessions read as context. A single
    `notes.md` is a fine MVP; no categorization beyond a timestamp."""
    memory_dir.mkdir(parents=True, exist_ok=True)
    notes_path = memory_dir / "notes.md"
    timestamp = _now()
    with notes_path.open("a", encoding="utf-8") as f:
        f.write(f"- [{timestamp}] {fact}\n")


# --- Claude participation mode (privacy) --------------------------------------
#
# Not every task's content should reach Claude (cloud). See
# `quietdesk.models.ClaudeMode` for the three modes. The local model may only
# ever *suggest* a mode change — these functions are the only path that
# actually changes it, and every change is manual + logged (there is no "the
# local model silently decided this is private" path).

VALID_CLAUDE_MODES = ("auto", "on_demand", "private")


async def set_claude_mode(conn: aiosqlite.Connection, task_id: str, mode: str) -> None:
    """Manually sets claude_mode; sticky (claude_mode_source='manual', like
    priority_source) and logs a correction. Used both for an explicit
    Settings/task toggle AND for the "yes, let Claude see this once"
    confirmation on a `private` task — both are legitimate manual choices,
    logged identically."""
    if mode not in VALID_CLAUDE_MODES:
        raise ServiceError(f"invalid claude_mode: {mode!r}")
    before = await (
        await conn.execute(
            "SELECT claude_mode, claude_mode_source FROM tasks WHERE id = ?", (task_id,)
        )
    ).fetchone()
    if before is None:
        raise ServiceError(f"task {task_id!r} not found")

    await conn.execute(
        "UPDATE tasks SET claude_mode = ?, claude_mode_source = 'manual', updated_at = ? WHERE id = ?",
        (mode, _now(), task_id),
    )
    await conn.execute(
        "INSERT INTO corrections (kind, task_id, before_json, after_json) VALUES ('claude_mode', ?, ?, ?)",
        (task_id, json.dumps(dict(before)), json.dumps({"claude_mode": mode, "claude_mode_source": "manual"})),
    )
    await conn.commit()


async def should_push_batch_update(conn: aiosqlite.Connection, task_id: str) -> bool:
    """Gate for the daemon's batch-update loop (not yet built — collectors
    are blocked on credentials): only `auto` tasks get an unsolicited push
    into a Claude session. `on_demand`/`private` tasks accumulate new
    messages silently until the user writes to them (or, for `private`,
    never send anything to Claude at all)."""
    row = await (
        await conn.execute("SELECT claude_mode FROM tasks WHERE id = ?", (task_id,))
    ).fetchone()
    return row is not None and row["claude_mode"] == "auto"


async def resolve_default_claude_mode(
    conn: aiosqlite.Connection, source_id: str, author_external_id: str | None = None
) -> str:
    """Used when a new task is created (future grouping step): a per-contact
    override wins, else the source's configured default, else the global
    fallback `on_demand`."""
    if author_external_id is not None:
        contact = await (
            await conn.execute(
                "SELECT claude_mode_override FROM contacts WHERE source = ? AND external_author_id = ?",
                (source_id, author_external_id),
            )
        ).fetchone()
        if contact is not None and contact["claude_mode_override"]:
            return contact["claude_mode_override"]

    source = await (
        await conn.execute("SELECT default_claude_mode FROM sources WHERE id = ?", (source_id,))
    ).fetchone()
    if source is not None:
        return source["default_claude_mode"]
    return "on_demand"


# --- Projects (session working directory) -------------------------------------
#
# A Claude session needs the actual project repo as its cwd, not a sterile
# sandbox. Resolution is layered by confidence: a deterministic ref/channel
# match (this module) > a local-model suggestion (classify.project_suggester,
# never auto-applied) > a manual pick > the sandbox fallback. Changing an
# already-sessioned task's project never silently moves the session — see
# `set_task_project`'s `session_restart_required` flag.


async def list_projects(conn: aiosqlite.Connection) -> list[dict[str, Any]]:
    rows = await (await conn.execute("SELECT * FROM projects ORDER BY name")).fetchall()
    return [_project_to_dict(r) for r in rows]


async def create_project(
    conn: aiosqlite.Connection,
    name: str,
    path: str,
    description: str = "",
    hints: dict[str, Any] | None = None,
) -> str:
    project_id = _new_id("project")
    await conn.execute(
        "INSERT INTO projects (id, name, path, description, hints_json) VALUES (?, ?, ?, ?, ?)",
        (project_id, name, path, description, json.dumps(hints or {})),
    )
    await conn.commit()
    return project_id


async def update_project(
    conn: aiosqlite.Connection,
    project_id: str,
    *,
    name: str | None = None,
    path: str | None = None,
    description: str | None = None,
    hints: dict[str, Any] | None = None,
) -> None:
    existing = await (
        await conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,))
    ).fetchone()
    if existing is None:
        raise ServiceError(f"project {project_id!r} not found")
    await conn.execute(
        "UPDATE projects SET name = ?, path = ?, description = ?, hints_json = ? WHERE id = ?",
        (
            name if name is not None else existing["name"],
            path if path is not None else existing["path"],
            description if description is not None else existing["description"],
            json.dumps(hints) if hints is not None else existing["hints_json"],
            project_id,
        ),
    )
    await conn.commit()


async def delete_project(conn: aiosqlite.Connection, project_id: str) -> None:
    """Unassigns any task pointing at this project (never cascades a
    delete onto tasks) before removing the project row."""
    await conn.execute("UPDATE tasks SET project_id = NULL WHERE project_id = ?", (project_id,))
    result = await conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
    if result.rowcount == 0:
        raise ServiceError(f"project {project_id!r} not found")
    await conn.commit()


async def mute_project(conn: aiosqlite.Connection, project_id: str, muted_until: str) -> None:
    """Vacation mode (CLAUDE.md, migration 0013): mutes notification-
    worthiness for this project's tasks until `muted_until` (an ISO 8601 UTC
    timestamp, as produced by the client's date-picker/quick-preset choice
    -- see `POST /api/projects/{id}/mute`) and, separately, is the gate
    `main._maybe_auto_close_task` checks before ever auto-closing a task. A
    dedicated action (not folded into `update_project`'s generic PATCH)
    because muting is a distinct decision from editing a project's
    name/path/hints, not just another field."""
    result = await conn.execute(
        "UPDATE projects SET muted_until = ? WHERE id = ?", (muted_until, project_id)
    )
    if result.rowcount == 0:
        raise ServiceError(f"project {project_id!r} not found")
    await conn.commit()


async def unmute_project(conn: aiosqlite.Connection, project_id: str) -> None:
    """Clears a project's mute early ("Unmute now") -- sets `muted_until`
    back to NULL rather than to some past timestamp, so it reads the exact
    same as "never muted"."""
    result = await conn.execute(
        "UPDATE projects SET muted_until = NULL WHERE id = ?", (project_id,)
    )
    if result.rowcount == 0:
        raise ServiceError(f"project {project_id!r} not found")
    await conn.commit()


async def set_task_project(
    conn: aiosqlite.Connection, task_id: str, project_id: str | None
) -> dict[str, Any]:
    """Manually assigns (or clears, with `None`) a task's project. Sticky
    (`project_source='manual'`), logs a correction. Never restarts a
    session itself — if one already exists with a different cwd than the
    new project's path, the caller must offer an explicit "restart session"
    action (see storage/agent wiring) and this only signals that it's
    needed via `session_restart_required`."""
    task = await (
        await conn.execute("SELECT project_id FROM tasks WHERE id = ?", (task_id,))
    ).fetchone()
    if task is None:
        raise ServiceError(f"task {task_id!r} not found")

    new_path = None
    if project_id is not None:
        project = await (
            await conn.execute("SELECT path FROM projects WHERE id = ?", (project_id,))
        ).fetchone()
        if project is None:
            raise ServiceError(f"project {project_id!r} not found")
        new_path = project["path"]

    await conn.execute(
        "UPDATE tasks SET project_id = ?, project_source = 'manual', updated_at = ? WHERE id = ?",
        (project_id, _now(), task_id),
    )
    await conn.execute(
        "INSERT INTO corrections (kind, task_id, before_json, after_json) VALUES ('project', ?, ?, ?)",
        (task_id, json.dumps({"project_id": task["project_id"]}), json.dumps({"project_id": project_id})),
    )
    await conn.commit()

    session = await (
        await conn.execute(
            "SELECT cwd FROM sessions WHERE task_id = ? AND active = 1", (task_id,)
        )
    ).fetchone()
    restart_required = session is not None and new_path is not None and session["cwd"] != new_path
    return {"status": "ok", "session_restart_required": restart_required}


async def archive_task_session(conn: aiosqlite.Connection, task_id: str) -> None:
    """Archives the task's current active session (sets active=0,
    archived_at=now) so a subsequent `AgentBridge.start_session` call for
    this task creates a fresh one — this is the actual "restart session in
    the new project" action a `session_restart_required` flag (from
    `set_task_project`) should trigger. Its `turns` history is untouched and
    stays findable; nothing here deletes anything. Raises if the task has
    no active session (nothing to restart)."""
    result = await conn.execute(
        "UPDATE sessions SET active = 0, archived_at = ? WHERE task_id = ? AND active = 1",
        (_now(), task_id),
    )
    if result.rowcount == 0:
        raise ServiceError(f"task {task_id!r} has no active session to restart")
    await conn.commit()


async def resolve_project_for_thread(conn: aiosqlite.Connection, thread_id: str) -> str | None:
    """Deterministic (no LLM) project match for one thread: a github_pr/
    github_issue/gitlab_mr/gitlab_issue ref (from `thread_refs`, SPEC.md's
    cross-channel correlation) whose owner/repo path appears in a project's
    `hints.repos`, or the thread's source id appearing in a project's
    `hints.channels`. First match wins. Returns `None` if nothing matches —
    that's the expected common case; a local-model suggestion or a manual
    pick are the fallbacks, this never guesses."""
    thread = await (
        await conn.execute("SELECT source FROM threads WHERE id = ?", (thread_id,))
    ).fetchone()
    if thread is None:
        return None

    projects = await list_projects(conn)

    ref_rows = await (
        await conn.execute(
            "SELECT ref_value FROM thread_refs WHERE thread_id = ? "
            "AND ref_type IN ('github_pr', 'github_issue', 'gitlab_mr', 'gitlab_issue')",
            (thread_id,),
        )
    ).fetchall()
    for ref in ref_rows:
        # ref_value: "github:owner/repo/pull/123" or "gitlab:group/sub/repo/merge_requests/7"
        segments = ref["ref_value"].split(":", 1)[1].split("/")
        repo_path = "/".join(segments[:-2]) if len(segments) > 2 else "/".join(segments)
        for project in projects:
            if repo_path in project["hints"].get("repos", []):
                return project["id"]

    for project in projects:
        if thread["source"] in project["hints"].get("channels", []):
            return project["id"]

    return None


# --- Settings (small key/value overrides) ------------------------------------
#
# Some user-editable settings (e.g. notification thresholds, SPEC.md §8)
# don't warrant a dedicated column and would otherwise only live in
# AppConfig/config.yaml (process-restart-only, not editable from the UI at
# runtime). This is a deliberately minimal key/value store -- not a generic
# settings framework -- with values JSON-encoded so any scalar/dict can be
# stored under one key.


async def get_setting(conn: aiosqlite.Connection, key: str, default: Any = None) -> Any:
    row = await (
        await conn.execute("SELECT value FROM settings WHERE key = ?", (key,))
    ).fetchone()
    if row is None:
        return default
    return json.loads(row["value"])


async def set_setting(conn: aiosqlite.Connection, key: str, value: Any) -> None:
    await conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, json.dumps(value)),
    )
    await conn.commit()
