"""MCP server exposing the shared service layer as tools (SPEC.md §11, §12).

One tool per `quietdesk.service` function. Every tool is a thin wrapper:
parse MCP inputs, open/manage its own DB connection, call into
`quietdesk.service`, format a result — no business logic lives here, so the
web UI (a separate stream) and this server never duplicate tool logic.

Transport: stdio is the primary target (what Claude Code/Desktop actually
connect over) and is fully wired up via `build_server(...).run("stdio")`.
The installed `mcp` package's `FastMCP` also exposes `run("streamable-http")`
/ `run("sse")` and `streamable_http_app()` with no extra plumbing needed on
our side, so HTTP is available via `--transport streamable-http` too; it
just hasn't been smoke-tested end-to-end here (see module docstring in the
test suite / final report for the stdio-first rationale).

Sender registry: no live `Sender` implementations exist yet (Slack/Telegram/
mail senders are being built in a parallel stream, see
`quietdesk/outbox/senders.py`). `build_server` accepts an optional
`sender_registry: dict[str, Sender]` (keyed by `sources.id`, e.g.
"slack:enneo"); when omitted it defaults to `{}`, and `service.py` already
handles a missing entry gracefully (a 'failed' result, never a crash).
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from quietdesk import service
from quietdesk.classify.compose import compose_reply, fetch_style_corpus, fetch_thread_context
from quietdesk.classify.llm_client import LLMClient
from quietdesk.classify.self_review import list_pending_proposals, run_and_persist_self_review
from quietdesk.config import AppConfig, load_config
from quietdesk.models import Sender
from quietdesk.plugins.loader import build_sender_registry
from quietdesk.storage import connect

SenderRegistry = dict[str, Sender]

BUILTIN_COLLECTORS_DIR = Path(__file__).resolve().parent.parent / "collectors"


def build_server(
    db_path: Path,
    memory_dir: Path,
    sender_registry: SenderRegistry | None = None,
    *,
    name: str = "quietdesk",
    host: str = "127.0.0.1",
    port: int = 8000,
) -> FastMCP:
    """Build (but do not run) the FastMCP server. Kept as a factory rather
    than a module-level singleton so tests can point it at a scratch DB.

    `host`/`port` only matter for the `sse`/`streamable-http` transports
    (stdio ignores them) -- exposed here rather than hardcoded so the
    `streamable-http` transport is actually usable/testable on a real port,
    not just the FastMCP default."""
    mcp = FastMCP(name, host=host, port=port)
    registry: SenderRegistry = sender_registry if sender_registry is not None else {}

    @mcp.tool()
    async def list_tasks(
        status: str | None = "open", source: str | None = None
    ) -> list[dict[str, Any]]:
        """List tasks. `status` defaults to 'open' (pass null for all
        statuses); `source` optionally filters to one sources.id (e.g.
        'slack:enneo')."""
        conn = await connect(db_path)
        try:
            return await service.list_tasks(conn, status=status, source=source)
        finally:
            await conn.close()

    @mcp.tool()
    async def get_thread_context(task_id: str) -> dict[str, Any]:
        """Full context for one task: its fields plus every linked thread
        and the messages (with reactions) in each."""
        conn = await connect(db_path)
        try:
            return await service.get_thread_context(conn, task_id)
        except service.ServiceError as exc:
            return {"error": str(exc)}
        finally:
            await conn.close()

    @mcp.tool()
    async def draft_reply(
        task_id: str,
        thread_id: str,
        text: str,
        reply_to_external_id: str | None = None,
        compose: bool = False,
    ) -> dict[str, Any]:
        """Write a reply draft to the outbox. Does NOT send it — call
        send_reply separately, and only as a result of an explicit user
        command.

        `compose=False` (default, backward compatible): `text` is written
        verbatim, exactly as before. `compose=True`: `text` is instead
        treated as a rough intent/bullet points, and the local LLM composes
        a polished draft in the user's own voice from it plus this thread's
        recent context and a style corpus of the user's own past sent
        messages on this channel (see `classify/compose.py`). Either way
        the result is still only ever a `status='draft'` outbox row --
        send_reply is still required to actually send it."""
        conn = await connect(db_path)
        try:
            draft_text = text
            if compose:
                config = load_config()
                thread_context = await fetch_thread_context(conn, thread_id)
                style_corpus = await fetch_style_corpus(conn, thread_id)
                async with LLMClient(config) as llm_client:
                    draft_text = await compose_reply(
                        llm_client, config, text, thread_context, style_corpus
                    )
            outbox_id = await service.draft_reply(
                conn, task_id, thread_id, draft_text, reply_to_external_id
            )
            return {"outbox_id": outbox_id, "status": "draft", "composed": compose}
        finally:
            await conn.close()

    @mcp.tool()
    async def send_reply(outbox_id: str) -> dict[str, Any]:
        """Send a previously drafted outbox reply via the Sender registered
        for its source. Only ever call this as the direct result of an
        explicit user command — never bundle with drafting or mark_read."""
        conn = await connect(db_path)
        try:
            return await service.send_reply(conn, outbox_id, registry)
        except service.ServiceError as exc:
            return {"status": "failed", "error": str(exc)}
        finally:
            await conn.close()

    @mcp.tool()
    async def mark_read(task_id: str, thread_id: str, up_to_external_id: str) -> dict[str, Any]:
        """Explicit read-cursor call, deliberately separate from
        send_reply — never call this automatically after sending a reply."""
        conn = await connect(db_path)
        try:
            return await service.mark_read(conn, task_id, thread_id, up_to_external_id, registry)
        except service.ServiceError as exc:
            return {"status": "failed", "error": str(exc)}
        finally:
            await conn.close()

    @mcp.tool()
    async def add_reaction(message_id: int, emoji: str) -> dict[str, Any]:
        """Add a reaction to a message; recorded locally immediately and
        forwarded to the source if a sender is registered for it."""
        conn = await connect(db_path)
        try:
            return await service.add_reaction(conn, message_id, emoji, registry)
        except service.ServiceError as exc:
            return {"status": "failed", "error": str(exc)}
        finally:
            await conn.close()

    @mcp.tool()
    async def remove_reaction(message_id: int, emoji: str) -> dict[str, Any]:
        """Remove a reaction; mirrors add_reaction's registry lookup."""
        conn = await connect(db_path)
        try:
            return await service.remove_reaction(conn, message_id, emoji, registry)
        except service.ServiceError as exc:
            return {"status": "failed", "error": str(exc)}
        finally:
            await conn.close()

    @mcp.tool()
    async def set_priority(
        task_id: str, urgency: int, importance: int, environment: str, category: str
    ) -> dict[str, Any]:
        """Manually set a task's priority fields; sets
        priority_source='manual' (automatic reclassification will never
        override it again) and logs a correction."""
        conn = await connect(db_path)
        try:
            await service.set_priority(conn, task_id, urgency, importance, environment, category)
            return {"status": "ok"}
        except service.ServiceError as exc:
            return {"status": "failed", "error": str(exc)}
        finally:
            await conn.close()

    @mcp.tool()
    async def merge_tasks(task_ids: list[str], keep_task_id: str) -> dict[str, Any]:
        """Merge several tasks into one; re-points their threads onto
        keep_task_id and marks the others done."""
        conn = await connect(db_path)
        try:
            await service.merge_tasks(conn, task_ids, keep_task_id)
            return {"status": "ok", "keep_task_id": keep_task_id}
        except service.ServiceError as exc:
            return {"status": "failed", "error": str(exc)}
        finally:
            await conn.close()

    @mcp.tool()
    async def split_task(
        task_id: str, thread_ids_to_split_out: list[str], new_title: str
    ) -> dict[str, Any]:
        """Split some of a task's threads out into a new task; returns the
        new task's id."""
        conn = await connect(db_path)
        try:
            new_task_id = await service.split_task(
                conn, task_id, thread_ids_to_split_out, new_title
            )
            return {"status": "ok", "new_task_id": new_task_id}
        except service.ServiceError as exc:
            return {"status": "failed", "error": str(exc)}
        finally:
            await conn.close()

    @mcp.tool()
    async def list_related_tasks(task_id: str) -> list[dict[str, Any]]:
        """Suggests other open tasks that may be about the same thing as
        task_id (SPEC.md §4.9: shared PR/ticket/meeting links, or a message
        that deep-links back into an already-ingested thread). Never
        auto-merges — use merge_tasks yourself if a suggestion is right, or
        dismiss_related_suggestion if it's a false positive."""
        conn = await connect(db_path)
        try:
            return await service.list_related_tasks(conn, task_id)
        finally:
            await conn.close()

    @mcp.tool()
    async def dismiss_related_suggestion(task_id: str, other_task_id: str) -> dict[str, Any]:
        """Marks a related-task suggestion as reviewed and rejected so it
        stops appearing for either task."""
        conn = await connect(db_path)
        try:
            await service.dismiss_related_suggestion(conn, task_id, other_task_id)
            return {"status": "ok"}
        finally:
            await conn.close()

    @mcp.tool()
    async def move_to_done(task_id: str) -> dict[str, Any]:
        """Mark a task done."""
        conn = await connect(db_path)
        try:
            await service.move_to_done(conn, task_id)
            return {"status": "ok"}
        except service.ServiceError as exc:
            return {"status": "failed", "error": str(exc)}
        finally:
            await conn.close()

    @mcp.tool()
    async def add_manual_item(title: str, notes: str = "") -> dict[str, Any]:
        """Create a standalone task not tied to any thread."""
        conn = await connect(db_path)
        try:
            task_id = await service.add_manual_item(conn, title, notes)
            return {"task_id": task_id, "status": "ok"}
        finally:
            await conn.close()

    @mcp.tool()
    async def remember(fact: str) -> dict[str, Any]:
        """Append a fact to the freeform memory layer under ~/.quietdesk/memory
        that Claude sessions read as context (SPEC.md §10)."""
        await service.remember(fact, memory_dir)
        return {"status": "ok"}

    @mcp.tool()
    async def set_claude_mode(task_id: str, mode: str) -> dict[str, Any]:
        """Manually set a task's claude_mode (auto|on_demand|private, SPEC.md
        privacy: not everything should reach the cloud). Sticky
        (claude_mode_source='manual') and logs a correction -- the local model
        may only ever suggest a mode change, never apply one itself; this tool
        is the actual, explicit change."""
        conn = await connect(db_path)
        try:
            await service.set_claude_mode(conn, task_id, mode)
            return {"status": "ok"}
        except service.ServiceError as exc:
            return {"status": "failed", "error": str(exc)}
        finally:
            await conn.close()

    @mcp.tool()
    async def list_projects() -> list[dict[str, Any]]:
        """List all configured projects (candidate cwds for Claude sessions,
        SPEC.md §7.x "Projects")."""
        conn = await connect(db_path)
        try:
            return await service.list_projects(conn)
        finally:
            await conn.close()

    @mcp.tool()
    async def create_project(
        name: str, path: str, description: str = "", hints: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Register a new project: a real repo path plus optional matching
        hints ({"repos": [...], "channels": [...]}) used by
        resolve_project_for_thread/the local-model suggester."""
        conn = await connect(db_path)
        try:
            project_id = await service.create_project(conn, name, path, description, hints)
            return {"id": project_id, "status": "ok"}
        finally:
            await conn.close()

    @mcp.tool()
    async def update_project(
        project_id: str,
        name: str | None = None,
        path: str | None = None,
        description: str | None = None,
        hints: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Update a project's fields; only the given (non-None) fields change."""
        conn = await connect(db_path)
        try:
            await service.update_project(
                conn, project_id, name=name, path=path, description=description, hints=hints
            )
            return {"status": "ok"}
        except service.ServiceError as exc:
            return {"status": "failed", "error": str(exc)}
        finally:
            await conn.close()

    @mcp.tool()
    async def delete_project(project_id: str) -> dict[str, Any]:
        """Delete a project; unassigns (never cascades a delete onto) any
        task pointing at it."""
        conn = await connect(db_path)
        try:
            await service.delete_project(conn, project_id)
            return {"status": "ok"}
        except service.ServiceError as exc:
            return {"status": "failed", "error": str(exc)}
        finally:
            await conn.close()

    @mcp.tool()
    async def set_task_project(task_id: str, project_id: str | None = None) -> dict[str, Any]:
        """Assign (or clear, with project_id=None) a task's project; sticky,
        logs a correction. If the task already has an active session whose
        cwd differs from the new project's path, the result's
        session_restart_required=True flags that restart_session should be
        called next -- this never restarts a session by itself."""
        conn = await connect(db_path)
        try:
            return await service.set_task_project(conn, task_id, project_id)
        except service.ServiceError as exc:
            return {"status": "failed", "error": str(exc)}
        finally:
            await conn.close()

    @mcp.tool()
    async def restart_session(task_id: str) -> dict[str, Any]:
        """Archive a task's current active session so the next turn creates a
        fresh one (e.g. after moving the task to a new project's cwd). Only
        archives -- creating the new session happens naturally on the next
        turn, not here."""
        conn = await connect(db_path)
        try:
            await service.archive_task_session(conn, task_id)
            return {"status": "ok"}
        except service.ServiceError as exc:
            return {"status": "failed", "error": str(exc)}
        finally:
            await conn.close()

    @mcp.tool()
    async def list_prompt_components(prompt_name: str | None = None) -> list[dict[str, Any]]:
        """List `prompt_components` rows (SPEC.md §6 prompt transparency:
        every automatically-added component -- a few-shot example, a prior --
        is its own inspectable row), optionally filtered to one `prompt_name`
        (e.g. 'classifier')."""
        conn = await connect(db_path)
        try:
            sql = (
                "SELECT id, prompt_name, kind, content, source_correction_id, enabled, "
                "version, created_at FROM prompt_components"
            )
            params: list[Any] = []
            if prompt_name is not None:
                sql += " WHERE prompt_name = ?"
                params.append(prompt_name)
            sql += " ORDER BY id"
            rows = await (await conn.execute(sql, params)).fetchall()
            return [{**dict(r), "enabled": bool(r["enabled"])} for r in rows]
        finally:
            await conn.close()

    @mcp.tool()
    async def set_prompt_component_enabled(component_id: int, enabled: bool) -> dict[str, Any]:
        """Toggle a `prompt_components` row's enabled flag (SPEC.md §6:
        "a toggle to disable it") -- never deletes it."""
        conn = await connect(db_path)
        try:
            result = await conn.execute(
                "UPDATE prompt_components SET enabled = ? WHERE id = ?",
                (int(enabled), component_id),
            )
            if result.rowcount == 0:
                return {"status": "failed", "error": f"prompt component {component_id!r} not found"}
            await conn.commit()
            return {"status": "ok", "id": component_id, "enabled": enabled}
        finally:
            await conn.close()

    @mcp.tool()
    async def run_self_review() -> list[dict[str, Any]]:
        """Run the self-review agent (SPEC.md §6) over recent priority/
        claude_mode corrections and return candidate `prompt_components`
        proposals for a human to review -- never applies anything itself;
        approve a proposal with a direct `prompt_components` insert (the
        web layer's `POST /api/prompt_components` is the approval path in
        this stream). Also persists each proposal into
        `self_review_proposals` (see `list_self_review_proposals`) so this
        on-demand run's findings show up the same way a scheduled run's
        would (`config.daemon.self_review_interval_seconds`)."""
        config = load_config()
        conn = await connect(db_path)
        try:
            async with LLMClient(config) as llm_client:
                return await run_and_persist_self_review(llm_client, config, conn)
        finally:
            await conn.close()

    @mcp.tool()
    async def list_self_review_proposals() -> list[dict[str, Any]]:
        """List persisted, still-pending self-review proposals (SPEC.md §6)
        -- from both scheduled runs (`daemon.self_review_interval_seconds`)
        and on-demand `run_self_review` calls -- most recent first. Approve
        one via a direct `prompt_components` insert
        (`POST /api/prompt_components` / `list_prompt_components`'s sibling
        create path)."""
        conn = await connect(db_path)
        try:
            return await list_pending_proposals(conn)
        finally:
            await conn.close()

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser(description="quietdesk MCP server (SPEC.md §11)")
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default="stdio",
        help="stdio is what Claude Code/Desktop connect over; sse/streamable-http are also "
        "available from the underlying mcp package but are unverified here (follow-up).",
    )
    parser.add_argument("--db", type=Path, default=None, help="override the configured db path")
    parser.add_argument(
        "--memory-dir", type=Path, default=None, help="override the configured memory dir"
    )
    parser.add_argument(
        "--host", default="127.0.0.1", help="only used by the sse/streamable-http transports"
    )
    parser.add_argument(
        "--port", type=int, default=8000, help="only used by the sse/streamable-http transports"
    )
    args = parser.parse_args()

    config = load_config()
    db_path = args.db or config.db_path
    memory_dir = args.memory_dir or config.memory_dir

    # `build_server`/`FastMCP.run` are synchronous entry points, so the one
    # async step here (building the sender registry -- same shared helper
    # `main.py`'s web/daemon process uses, see `plugins/loader.py`) runs in
    # its own short-lived event loop before we hand off to `.run()`.
    sender_registry = asyncio.run(_build_sender_registry(db_path, config))

    server = build_server(db_path, memory_dir, sender_registry, host=args.host, port=args.port)
    server.run(transport=args.transport)


async def _build_sender_registry(db_path: Path, config: AppConfig) -> SenderRegistry:
    conn = await connect(db_path)
    try:
        return await build_sender_registry(
            conn, config, [BUILTIN_COLLECTORS_DIR, config.plugins_dir]
        )
    finally:
        await conn.close()


if __name__ == "__main__":
    main()
