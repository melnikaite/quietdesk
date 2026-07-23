"""SQLite connection, migrations, and idempotent ingestion helpers.

Ingestion (message/reaction upserts) lives here rather than per-collector
because the dedup and reaction-diff semantics are a shared contract, not a
per-source concern: every collector re-polls a rolling window (SPEC.md §3),
and it's this layer's job to turn that into "what's actually new".
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

from quietdesk.models import IncomingMessage

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


async def connect(db_path: Path) -> aiosqlite.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(db_path)
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA journal_mode=WAL")
    await conn.execute("PRAGMA foreign_keys=ON")
    await migrate(conn)
    return conn


async def migrate(conn: aiosqlite.Connection) -> None:
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    row = await (await conn.execute("SELECT value FROM meta WHERE key = 'schema_version'")).fetchone()
    current = int(row["value"]) if row else 0

    migrations = sorted(MIGRATIONS_DIR.glob("*.sql"))
    for path in migrations:
        version = int(path.name.split("_", 1)[0])
        if version <= current:
            continue
        await conn.executescript(path.read_text())
        await conn.execute(
            "INSERT INTO meta (key, value) VALUES ('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(version),),
        )
        await conn.commit()


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


async def ensure_thread(
    conn: aiosqlite.Connection, thread_id: str, source: str, thread_key: str
) -> None:
    await conn.execute(
        """
        INSERT INTO threads (id, source, thread_key, created_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (source, thread_key) DO NOTHING
        """,
        (thread_id, source, thread_key, _now()),
    )


async def ingest_message(
    conn: aiosqlite.Connection, message: IncomingMessage, thread_id: str
) -> int:
    """Insert-or-update a message and diff its reactions against what's on record.

    Returns the message's row id. Safe to call repeatedly with the same
    external_id (e.g. on every re-poll of the rolling window) — content,
    edited_at, and reactions are refreshed; seen_in_ui is left untouched.
    """
    await conn.execute(
        """
        INSERT INTO messages (
            source, external_id, thread_id, author, author_display, text, ts,
            edited_at, deep_link, reply_to_external_id, attachments_json, raw_json,
            mentions_me, from_me
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (source, external_id) DO UPDATE SET
            text = excluded.text,
            edited_at = excluded.edited_at,
            attachments_json = excluded.attachments_json,
            raw_json = excluded.raw_json,
            mentions_me = excluded.mentions_me,
            from_me = excluded.from_me
        """,
        (
            message.source,
            message.external_id,
            thread_id,
            message.author,
            message.author_display,
            message.text,
            message.ts.isoformat(),
            message.edited_at.isoformat() if message.edited_at else None,
            message.deep_link,
            message.reply_to_external_id,
            json.dumps([a.model_dump() for a in message.attachments]),
            json.dumps(message.raw),
            message.mentions_me.value if message.mentions_me else None,
            None if message.from_me is None else int(message.from_me),
        ),
    )
    row = await (
        await conn.execute(
            "SELECT id FROM messages WHERE source = ? AND external_id = ?",
            (message.source, message.external_id),
        )
    ).fetchone()
    message_id = row["id"]

    for reaction in message.reactions:
        for author in reaction.authors or [""]:
            await conn.execute(
                """
                INSERT INTO reactions (message_id, emoji, author)
                VALUES (?, ?, ?)
                ON CONFLICT (message_id, emoji, author) DO NOTHING
                """,
                (message_id, reaction.emoji, author),
            )

    return message_id


async def mark_read_cursor(
    conn: aiosqlite.Connection, source: str, thread_key: str, up_to_external_id: str
) -> None:
    await conn.execute(
        """
        INSERT INTO read_cursors (source, thread_key, up_to_external_id, marked_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (source, thread_key) DO UPDATE SET
            up_to_external_id = excluded.up_to_external_id,
            marked_at = excluded.marked_at
        """,
        (source, thread_key, up_to_external_id, _now()),
    )


async def get_contact_display_name(
    conn: aiosqlite.Connection, source: str, external_author_id: str
) -> str | None:
    """Cache-read half of collector mention-text resolution: a display name
    already on record in `contacts` for this (source, external_author_id)
    pair, or `None` if it hasn't been resolved yet (a cache miss, not an
    error) -- callers fall back to a source-API lookup and `upsert_contact`
    in that case."""
    row = await (
        await conn.execute(
            "SELECT display_name FROM contacts WHERE source = ? AND external_author_id = ?",
            (source, external_author_id),
        )
    ).fetchone()
    return row["display_name"] if row and row["display_name"] else None


async def upsert_contact(
    conn: aiosqlite.Connection, source: str, external_author_id: str, display_name: str
) -> None:
    """Cache a resolved display name for a (source, external_author_id)
    pair so the next mention of the same person doesn't need another
    source-API round trip. Collector-facing counterpart of
    `get_contact_display_name`; does not commit -- callers share the
    ingestion connection/transaction, same convention as `ingest_message`."""
    await conn.execute(
        """
        INSERT INTO contacts (id, source, external_author_id, display_name)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (source, external_author_id) DO UPDATE SET
            display_name = excluded.display_name
        """,
        (f"contact-{uuid.uuid4().hex[:8]}", source, external_author_id, display_name),
    )


async def invalidate_source_identity(conn: aiosqlite.Connection, source_id: str) -> None:
    """Resets `sources.identity_json` back to `'{}'` (its column default,
    read by `main._parse_identity_envelope` as "no cache, re-resolve") --
    call this whenever a source's credentials change (a token/account
    rotation almost always means a DIFFERENT `whoami()` identity). Today's
    Settings UI has no "edit an existing source's credentials" action yet
    (`PATCH /api/sources/{id}` only ever touches `enabled`/
    `default_claude_mode`/`default_project_id`; `POST /api/sources` only
    creates a new row and 409s on a duplicate id) -- this exists ready for
    whenever a credential-rotation/reconnect flow is added, so that day-one
    implementation doesn't also have to remember the identity-cache
    implication. Does not commit -- callers share the caller's own
    transaction, same convention as `upsert_contact`."""
    await conn.execute("UPDATE sources SET identity_json = '{}' WHERE id = ?", (source_id,))
