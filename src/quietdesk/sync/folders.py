"""`~/ongoing` write-only file projection (SPEC.md §8, v2).

For each open task, mirrors its context into a plain directory of markdown
files under ``{data_dir}/../ongoing/`` — a way to skim/grep open work from a
terminal or another tool without touching the web UI. This is **write-only
by design** (a decision already made before this module existed, restated
here so it isn't accidentally undone): nothing in this module ever reads
these files back, watches them for changes, or treats their content as
input. If a user edits a file under `~/ongoing/`, that edit is invisible to
the app and will be silently overwritten (or the whole directory deleted and
recreated) on the next sync — this is the accepted tradeoff for "possibly...
secondary" per SPEC.md, not a bug to fix later.

Layout
------
One directory per open task: ``{tier}-{slug}/`` where `tier` is `1` (urgency
3, most urgent), `2` (urgency 2), or `3` (urgency 1) and `slug` is a
lowercase, hyphenated version of the task title. Each directory contains one
file, `CLAUDE.md`, fully regenerated on every sync (not incrementally
appended) from the task's current DB state — every linked thread's messages,
in chronological order, plus the task's status/priority fields and each
message's deep link. Regenerating in full rather than tracking an
append-cursor is a deliberate simplification: the content is entirely
derived from the DB, so a full rewrite and an incremental append converge on
the same end state, and a full rewrite can't accumulate append-only bugs
(duplicated lines, a missed message) over a long-running daemon process.

A hidden `.task_id` marker file records which task a directory belongs to,
so a rename (title edited, or urgency tier changed, both of which change the
expected directory name) is detected as "this task's old directory no longer
matches" and the stale directory is removed before writing the fresh one —
still write-only in spirit: the *content* is never read back as input, only
this one marker is read to detect staleness.
"""

from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path
from typing import Any

import aiosqlite

from quietdesk.config import AppConfig

logger = logging.getLogger(__name__)

_URGENCY_TIER = {3: "1", 2: "2", 1: "3"}
_MARKER_NAME = ".task_id"


def _slugify(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")
    return slug or "untitled"


def _folder_name(task_row: Any) -> str:
    tier = _URGENCY_TIER.get(task_row["urgency"], "2")
    return f"{tier}-{_slugify(task_row['title'])}"


def _ongoing_root(config: AppConfig) -> Path:
    return config.data_dir.parent / "ongoing"


async def _render_claude_md(conn: aiosqlite.Connection, task_row: Any) -> str:
    thread_rows = await (
        await conn.execute(
            "SELECT th.* FROM threads th "
            "JOIN task_threads tt ON tt.thread_id = th.id "
            "WHERE tt.task_id = ? ORDER BY th.last_message_at",
            (task_row["id"],),
        )
    ).fetchall()

    lines = [
        f"# {task_row['title']}",
        "",
        f"- status: {task_row['status']}",
        f"- urgency: {task_row['urgency']} / importance: {task_row['importance']}",
        f"- environment: {task_row['environment']} / category: {task_row['category']}",
        f"- task id: {task_row['id']}",
        "",
        "This file is regenerated automatically and is write-only — edits here",
        "are never read back by the quietdesk daemon (SPEC.md §8).",
        "",
    ]

    for thread_row in thread_rows:
        lines.append(f"## {thread_row['title'] or thread_row['thread_key']} ({thread_row['source']})")
        lines.append("")
        msg_rows = await (
            await conn.execute(
                "SELECT * FROM messages WHERE thread_id = ? ORDER BY ts", (thread_row["id"],)
            )
        ).fetchall()
        for m in msg_rows:
            author = m["author_display"] or m["author"]
            link = f" — {m['deep_link']}" if m["deep_link"] else ""
            lines.append(f"- [{m['ts']}] {author}: {m['text']}{link}")
        lines.append("")

    return "\n".join(lines) + "\n"


def _read_marker(task_dir: Path) -> str | None:
    marker = task_dir / _MARKER_NAME
    if not marker.exists():
        return None
    try:
        return marker.read_text().strip()
    except OSError:
        return None


async def sync_ongoing_folders(conn: aiosqlite.Connection, config: AppConfig) -> None:
    """Refresh the `~/ongoing/` projection for every open task.

    Safe to call repeatedly (e.g. once per daemon poll iteration) — always
    converges to "one directory per currently-open task, named by its
    current tier/title, containing today's rendered CLAUDE.md". Never
    raises for an individual task's rendering failure; logs and continues so
    one bad task can't break the whole sync (mirrors the poll loop's own
    per-source isolation).
    """
    root = _ongoing_root(config)
    root.mkdir(parents=True, exist_ok=True)

    task_rows = await (
        await conn.execute("SELECT * FROM tasks WHERE status = 'open'")
    ).fetchall()
    expected_by_task_id = {row["id"]: _folder_name(row) for row in task_rows}

    # Remove directories that no longer match any open task's current
    # expected name (task done, or renamed/re-tiered since the last sync).
    for existing_dir in root.iterdir():
        if not existing_dir.is_dir():
            continue
        task_id = _read_marker(existing_dir)
        if task_id is None:
            continue  # not one of ours (or predates the marker) — leave alone
        if expected_by_task_id.get(task_id) != existing_dir.name:
            shutil.rmtree(existing_dir, ignore_errors=True)

    for task_row in task_rows:
        try:
            await _sync_one_task(conn, root, task_row)
        except Exception:  # noqa: BLE001 - one task's folder must never break the sync
            logger.exception("failed to sync ongoing folder for task %s", task_row["id"])


async def _sync_one_task(conn: aiosqlite.Connection, root: Path, task_row: Any) -> None:
    task_dir = root / _folder_name(task_row)
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / _MARKER_NAME).write_text(task_row["id"])
    content = await _render_claude_md(conn, task_row)
    (task_dir / "CLAUDE.md").write_text(content)
