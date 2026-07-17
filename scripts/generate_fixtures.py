#!/usr/bin/env python3
"""Populate a database with plausible multi-source data for streams that
don't want to wait on live collectors (web UI, Claude layer, MCP server).

Usage:
    uv run python scripts/generate_fixtures.py [--db PATH] [--reset]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from quietdesk.models import Attachment, IncomingMessage, ReactionSummary
from quietdesk.storage import connect, ensure_thread, ingest_message

DEFAULT_DB = Path.home() / ".quietdesk" / "quietdesk.db"


def ago(minutes: int) -> datetime:
    return datetime.now(UTC) - timedelta(minutes=minutes)


async def main(db_path: Path, reset: bool) -> None:
    if reset:
        # WAL mode (storage.connect) keeps -wal/-shm sidecars alongside the
        # main file; unlinking only the main file leaves stale sidecars that
        # can surface as "disk I/O error" if reset is run against a path a
        # server still has open. Remove all three.
        for suffix in ("", "-wal", "-shm"):
            sidecar = db_path.with_name(db_path.name + suffix)
            if sidecar.exists():
                sidecar.unlink()

    conn = await connect(db_path)

    await conn.executescript(
        """
        DELETE FROM corrections; DELETE FROM prompt_components; DELETE FROM contacts;
        DELETE FROM outbox; DELETE FROM turn_queue; DELETE FROM turns; DELETE FROM sessions;
        DELETE FROM task_threads; DELETE FROM tasks; DELETE FROM reactions;
        DELETE FROM read_cursors; DELETE FROM messages; DELETE FROM threads; DELETE FROM sources;
        """
    )

    await conn.executemany(
        "INSERT INTO sources (id, kind, display_name, status) VALUES (?, ?, ?, 'ok')",
        [
            ("slack:enneo", "slack", "Slack — Enneo"),
            ("telegram:personal", "telegram", "Telegram"),
            ("mail:gmail:eugene", "mail_imap", "Gmail — eugene@"),
            ("mail:graph:enneo", "mail_graph", "Outlook — Enneo"),
        ],
    )

    await conn.executemany(
        "INSERT INTO contacts (id, source, external_author_id, display_name, language, tone) VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("c1", "slack:enneo", "U_MARIA", "Maria (Acme)", "en", "formal"),
            ("c2", "telegram:personal", "ivan_tg", "Ivan", "ru", "informal"),
        ],
    )

    tasks = []

    # 1. Prod incident, Slack thread, reacted-to reply, escalated priority.
    tasks.append(
        await _make_task(
            conn,
            title="Acme: invoice import failing in prod",
            urgency=3, importance=3, environment="prod", category="incident",
            clients_affected=["Acme"], priority_source="auto",
            source="slack:enneo", thread_key="C0ACME/1721200000.000100",
            messages=[
                ("U_MARIA", "Maria (Acme)", "Hey, invoice import has been failing since ~10am, seeing 500s", ago(90)),
                ("u_eugene", "Eugene", "Looking now, can you share a request id?", ago(85)),
                ("U_MARIA", "Maria (Acme)", "req-88213-a", ago(80)),
                ("u_eugene", "Eugene", "Found it — bad currency code from your export, patching validation", ago(20)),
            ],
            reactions_on_last=[ReactionSummary(emoji="🙏", authors=["U_MARIA"])],
            claude_mode="auto",  # already has a live session (see below) — demonstrates the auto mode
        )
    )

    # 2. FYI, non-threaded Slack channel segment (time-gap segmentation).
    tasks.append(
        await _make_task(
            conn,
            title="#eng-updates: Q3 infra migration notes",
            urgency=1, importance=1, environment="unknown", category="fyi",
            clients_affected=[], priority_source="auto",
            source="slack:enneo", thread_key="C0ENG/seg-2026-07-17T09",
            messages=[
                ("u_devops", "DevOps", "FYI migrating the staging cluster this weekend, no action needed", ago(600)),
            ],
        )
    )

    # 3. Telegram, action_required, demo client.
    tasks.append(
        await _make_task(
            conn,
            title="Ivan: demo env access request",
            urgency=2, importance=2, environment="demo", category="action_required",
            clients_affected=["Beta Corp"], priority_source="auto",
            source="telegram:personal", thread_key="tg:ivan_tg",
            messages=[
                ("ivan_tg", "Ivan", "Привет! Можешь дать доступ к demo для Beta Corp?", ago(45)),
            ],
        )
    )

    # 4. Gmail question, priority manually raised by the user (must stick).
    tasks.append(
        await _make_task(
            conn,
            title="Contract renewal question from legal",
            urgency=3, importance=2, environment="unknown", category="question",
            clients_affected=[], priority_source="manual",
            source="mail:gmail:eugene", thread_key="msg-id:<abc123@legal.example>",
            messages=[
                ("legal@example.com", "Legal", "Quick question on the renewal clause before we sign", ago(1200)),
            ],
        )
    )

    # 5. Voice message thread (transcript feeds classification/UI).
    tasks.append(
        await _make_task(
            conn,
            title="Client voice note: pricing follow-up",
            urgency=2, importance=2, environment="demo", category="question",
            clients_affected=["Beta Corp"], priority_source="auto",
            source="telegram:personal", thread_key="tg:beta_client",
            messages=[
                (
                    "beta_client", "Beta Corp contact",
                    "[voice] Hi, following up on the pricing question from last week, can we hop on a call?",
                    ago(30),
                ),
            ],
            attachments_on_first=[
                Attachment(kind="audio", local_path="/dev/null", mime_type="audio/ogg")
            ],
        )
    )

    session_task = tasks[0]
    session_id = f"sess-{uuid.uuid4().hex[:8]}"
    await conn.execute(
        "INSERT INTO sessions (task_id, session_id, cwd) VALUES (?, ?, ?)",
        (session_task, session_id, str(Path.home() / ".quietdesk" / "sessions" / session_task)),
    )
    await conn.executemany(
        "INSERT INTO turns (session_id, role, origin, route, content, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        [
            (session_id, "user", "daemon_batch", None,
             "3 new messages arrived in this thread: Maria reported invoice import 500s.",
             ago(85).isoformat()),
            (session_id, "assistant", "daemon_batch", None,
             "Looks like a currency-code validation issue on Acme's export. Want me to check the logs?",
             ago(84).isoformat()),
            (session_id, "user", "interactive", "agent_task",
             "Yes, pull the last hour of logs for req-88213-a",
             ago(21).isoformat()),
        ],
    )
    await conn.execute(
        "INSERT INTO turn_queue (session_id, prompt, model, mode, status, started_at, finished_at) "
        "VALUES (?, ?, 'sonnet', 'interactive', 'done', ?, ?)",
        (session_id, "Yes, pull the last hour of logs for req-88213-a", ago(21).isoformat(), ago(20).isoformat()),
    )

    await conn.execute(
        "INSERT INTO prompt_components (prompt_name, kind, content, enabled, version) "
        "VALUES ('classifier', 'base', 'Classify the thread below into urgency/importance/environment/category/title...', 1, 1)"
    )
    corr_cursor = await conn.execute(
        "INSERT INTO corrections (kind, task_id, before_json, after_json) VALUES ('priority', ?, ?, ?)",
        (tasks[3], json.dumps({"priority_source": "auto", "urgency": 2}), json.dumps({"priority_source": "manual", "urgency": 3})),
    )
    await conn.execute(
        "INSERT INTO prompt_components (prompt_name, kind, content, source_correction_id, enabled, version) "
        "VALUES ('classifier', 'few_shot', 'Legal/contract emails from this sender tend to be higher urgency than the model default.', ?, 1, 1)",
        (corr_cursor.lastrowid,),
    )

    await conn.commit()
    await conn.close()
    print(f"Fixtures loaded into {db_path} ({len(tasks)} tasks)")


async def _make_task(
    conn,
    *,
    title: str,
    urgency: int,
    importance: int,
    environment: str,
    category: str,
    clients_affected: list[str],
    priority_source: str,
    source: str,
    thread_key: str,
    messages: list[tuple[str, str, str, datetime]],
    reactions_on_last: list[ReactionSummary] | None = None,
    attachments_on_first: list[Attachment] | None = None,
    claude_mode: str = "on_demand",
) -> str:
    task_id = f"task-{uuid.uuid4().hex[:8]}"
    thread_id = f"thread-{uuid.uuid4().hex[:8]}"

    await ensure_thread(conn, thread_id, source, thread_key)
    await conn.execute(
        "UPDATE threads SET title = ?, last_message_at = ? WHERE id = ?",
        (title, messages[-1][3].isoformat(), thread_id),
    )

    for i, (author, author_display, text, ts) in enumerate(messages):
        is_last = i == len(messages) - 1
        is_first = i == 0
        msg = IncomingMessage(
            source=source,
            external_id=f"{thread_key}#{i}",
            thread_key=thread_key,
            author=author,
            author_display=author_display,
            text=text,
            ts=ts,
            attachments=attachments_on_first if (is_first and attachments_on_first) else [],
            reactions=reactions_on_last if (is_last and reactions_on_last) else [],
        )
        await ingest_message(conn, msg, thread_id)

    await conn.execute(
        "INSERT INTO tasks (id, title, urgency, importance, environment, category, "
        "clients_affected_json, priority_source, claude_mode) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (task_id, title, urgency, importance, environment, category,
         json.dumps(clients_affected), priority_source, claude_mode),
    )
    await conn.execute(
        "INSERT INTO task_threads (task_id, thread_id) VALUES (?, ?)", (task_id, thread_id)
    )
    return task_id


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--reset", action="store_true", help="delete the DB file first")
    args = parser.parse_args()
    asyncio.run(main(args.db, args.reset))
