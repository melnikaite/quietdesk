"""Self-review v2 (SPEC.md §6: "weekly self-review agent proposing prompt
changes for approval" -- the on-demand core plus a scheduled trigger,
wired in main.py's daemon poll loop via `config.daemon.self_review_interval_seconds`).

Looks for a pattern across recent manual corrections (priority raises,
claude_mode changes) and proposes candidate `prompt_components` additions.
Exactly like every other self-learning surface in this codebase (the router,
the project suggester, few-shot from corrections): the local model only ever
*proposes* -- it never inserts into `prompt_components` itself. A human (or
whatever's driving the UI/MCP client) reviews the proposals and explicitly
approves each one via `POST /api/prompt_components`.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import aiosqlite

from quietdesk.classify.llm_client import LLMClient, parse_json_response, sanitize_input_text
from quietdesk.config import AppConfig

logger = logging.getLogger(__name__)

RECENT_CORRECTIONS_LIMIT = 50
"""A simple recency window rather than a persisted "last reviewed" checkpoint
-- good enough for this v2, manually-triggered feature; a scheduled
background job (SPEC.md's later "weekly self-review") is explicitly out of
scope for this stream and can add a checkpoint if/when it lands."""

REVIEW_KINDS = ("priority", "claude_mode")
"""The two correction kinds with a clear before/after on a task that a
pattern-search is actually meaningful for (SPEC.md §6 examples: "the user
has raised priority on 4 different Acme threads")."""

_INSTRUCTIONS = """\
You review a list of manual corrections a user made to their personal work
inbox assistant's automatic classifications, grouped by kind. Look for a
clear PATTERN across MULTIPLE corrections of the same kind that suggests a
reusable rule -- for example "the user raised priority on several threads
from the same client/sender" or "the user always sets claude_mode=private
for messages from a specific contact". For each pattern you find with
genuine multi-instance support, output one proposal for a candidate prompt
component to add. Output ONLY a JSON object of this exact form:

{"proposals": [{"prompt_name": "classifier", "kind": "few_shot", "content":
"<the proposed example or rule, as plain text>", "reasoning": "<why, citing
the pattern you saw>", "based_on_correction_ids": [<int>, ...]}, ...]}

"kind" must be "few_shot" or "prior". If no clear multi-instance pattern
exists, output {"proposals": []}. Never propose anything based on a single
correction, and never invent a shared pattern across corrections that don't
actually share a common thread (same sender/client/channel/topic). Output
ONLY the JSON object -- no markdown code fences, no explanation.\
"""


def _format_correction(row: aiosqlite.Row) -> str:
    return (
        f"- id={row['id']} kind={row['kind']} task_id={row['task_id']} "
        f"before={sanitize_input_text(row['before_json'])} "
        f"after={sanitize_input_text(row['after_json'])} at={row['created_at']}"
    )


def build_self_review_prompt(corrections: list[aiosqlite.Row]) -> str:
    lines = "\n".join(_format_correction(r) for r in corrections)
    return f"{_INSTRUCTIONS}\n\n--- Recent corrections ---\n{lines}\n--- End corrections ---\n"


async def review_corrections(
    llm_client: LLMClient, config: AppConfig, conn: aiosqlite.Connection
) -> list[dict[str, Any]]:
    """Fetch the most recent `priority`/`claude_mode` corrections and ask
    the local model to propose `prompt_components` additions for genuine
    multi-instance patterns.

    Never applies anything -- returns proposals of the shape
    `{"prompt_name", "kind", "content", "reasoning", "based_on_correction_ids"}`
    for a human to review and POST to `/api/prompt_components` themselves.
    On any LLM failure (or no corrections to review, or an unusable
    response), returns an empty list rather than raising -- matching the
    router/project-suggester pattern: a broken local model degrades to "no
    suggestions", never a crash.
    """
    placeholders = ",".join("?" for _ in REVIEW_KINDS)
    rows = await (
        await conn.execute(
            f"SELECT * FROM corrections WHERE kind IN ({placeholders}) "
            f"ORDER BY id DESC LIMIT ?",
            (*REVIEW_KINDS, RECENT_CORRECTIONS_LIMIT),
        )
    ).fetchall()
    if not rows:
        return []

    prompt = build_self_review_prompt(rows)
    try:
        raw = await llm_client.chat([{"role": "user", "content": prompt}])
        data = parse_json_response(raw)
        proposals = data.get("proposals", [])
    except Exception as exc:  # noqa: BLE001 - never let a broken/unreachable LLM raise here
        logger.warning("self-review failed, returning no proposals: %s", exc)
        return []

    if not isinstance(proposals, list):
        return []
    return [p for p in proposals if isinstance(p, dict)]


async def persist_proposals(conn: aiosqlite.Connection, proposals: list[dict[str, Any]]) -> None:
    """Inserts each proposal into `self_review_proposals` (status='pending')
    so a scheduled run's findings survive a daemon restart -- unlike
    `review_corrections`'s own return value, which is transient. Never
    touches `prompt_components` itself; approval is still the existing
    explicit `POST /api/prompt_components` step (SPEC.md §6)."""
    if not proposals:
        return
    for p in proposals:
        await conn.execute(
            "INSERT INTO self_review_proposals "
            "(prompt_name, kind, content, reasoning, based_on_correction_ids_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                p.get("prompt_name", ""),
                p.get("kind", ""),
                p.get("content", ""),
                p.get("reasoning"),
                json.dumps(p.get("based_on_correction_ids", [])),
            ),
        )
    await conn.commit()


async def run_and_persist_self_review(
    llm_client: LLMClient, config: AppConfig, conn: aiosqlite.Connection
) -> list[dict[str, Any]]:
    """`review_corrections` plus persistence (see `persist_proposals`) --
    used by both the scheduled daemon trigger and the on-demand
    `run_self_review` MCP tool, so every self-review run (however
    triggered) shows up in `list_pending_proposals` across a restart."""
    proposals = await review_corrections(llm_client, config, conn)
    await persist_proposals(conn, proposals)
    return proposals


async def list_pending_proposals(conn: aiosqlite.Connection) -> list[dict[str, Any]]:
    """Persisted proposals still awaiting a human decision, most recent
    first -- what a UI/MCP client would show as "self-review found N
    suggestions" across restarts."""
    rows = await (
        await conn.execute(
            "SELECT id, prompt_name, kind, content, reasoning, "
            "based_on_correction_ids_json, status, created_at "
            "FROM self_review_proposals WHERE status = 'pending' ORDER BY id DESC"
        )
    ).fetchall()
    return [
        {
            "id": r["id"],
            "prompt_name": r["prompt_name"],
            "kind": r["kind"],
            "content": r["content"],
            "reasoning": r["reasoning"],
            "based_on_correction_ids": json.loads(r["based_on_correction_ids_json"]),
            "status": r["status"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]
