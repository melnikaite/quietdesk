"""Entry point: wires storage, the agent layer, and the web UI together --
and, as of this stream, the actual collector-poll -> ingest -> classify ->
task pipeline (SPEC.md's I1 "live collectors -> classifier pipeline"
milestone).

Until now every other stream (classification, routing, the web UI, the
agent layer) had only ever been exercised against hand-seeded fixtures
(`scripts/generate_fixtures.py`) — nothing had ever actually run a
collector's `poll()`, grouped its output into threads, classified a thread
for real, or created a task from that classification. No live collector
credentials exist yet (Slack/Telegram/mail tokens are still pending), so
this can't be proven against a real external service — instead it's proven
against `quietdesk.collectors.synthetic_test.SyntheticTestCollector`, a
fake, in-memory, no-network collector that's loaded through the exact same
`quietdesk.plugins.loader` mechanism a real one would be (see
`tests/test_pipeline_integration.py`, which drives this against the real
LocalAI classifier).

Three new pieces feed into `_amain`:
- `poll_and_ingest_source` / `daemon_poll_loop`: the actual pipeline (ingest,
  group by thread, classify or reclassify, create/update a task, push a
  debounced batch update into the task's Claude session when
  `claude_mode='auto'`).
- `quietdesk.plugins.loader`: SPEC.md §12's dynamic plugin loader — built-in
  collectors (`src/quietdesk/collectors/*.plugin.yaml`) and future
  `~/.quietdesk/plugins/*/*.plugin.yaml` user plugins load through the
  identical code path.
- `quietdesk.sync.folders.sync_ongoing_folders`: the write-only `~/ongoing/`
  projection (SPEC.md §8, v2), off by default
  (`config.daemon.ongoing_folder_enabled`).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite
import uvicorn

from quietdesk.agent.bridge import ClaudeAgentBridge
from quietdesk.agent.permissions import PermissionGate
from quietdesk.agent.queue import PersistedSessionQueue
from quietdesk.classify.classifier import (
    classify_thread,
    fetch_few_shot_components,
    resolve_title_update,
)
from quietdesk.classify.llm_client import LLMClient, LLMError
from quietdesk.classify.self_review import run_and_persist_self_review
from quietdesk.config import AppConfig, load_config
from quietdesk.models import (
    AgentBridge,
    Collector,
    IncomingMessage,
    PermissionMode,
    PluginManifest,
    SourceIdentity,
)
from quietdesk.plugins.loader import build_sender_registry, discover_manifests, instantiate_collector
from quietdesk.service import (
    auto_close_task,
    get_setting,
    resolve_default_claude_mode,
    set_setting,
    should_push_batch_update,
)
from quietdesk.storage import connect, ensure_thread, ingest_message
from quietdesk.sync.folders import sync_ongoing_folders
from quietdesk.tasks.priority import apply_classification, compute_priority_score
from quietdesk.tasks.refs import record_thread_refs
from quietdesk.web.app import create_app

logger = logging.getLogger(__name__)

BUILTIN_COLLECTORS_DIR = Path(__file__).parent / "collectors"


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _parse_ts(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


# Per-source identity (models.SourceIdentity, via a collector's optional
# `whoami()`) practically only changes when that source's credentials are
# rotated to a different account -- which already invalidates the cache
# explicitly (see web/app.py's source-update/OAuth-finalize handling). This
# TTL is just a cheap safety net against a resolved `display_name` drifting
# (someone renaming themselves) without ever refreshing -- not a sign
# identity is expected to change on its own, so a long interval is correct.
_IDENTITY_TTL = timedelta(days=7)


def _parse_identity_envelope(raw: str) -> tuple[SourceIdentity | None, datetime | None]:
    """Parses `sources.identity_json` (see `_persist_identity`) into
    `(identity, resolved_at)` -- both `None` for an empty/unresolved cache
    (`'{}'`, the column default) or a malformed one (logged, never raised:
    a corrupt cache must never take down polling for this or any other
    source, same as every other per-source failure mode here)."""
    if not raw or raw == "{}":
        return None, None
    try:
        envelope = json.loads(raw)
        identity = SourceIdentity.model_validate(envelope["identity"])
        resolved_at = _parse_ts(envelope["resolved_at"])
    except Exception:  # noqa: BLE001 - a corrupt cache is treated as absent, not fatal
        logger.warning("corrupt sources.identity_json, will re-resolve", exc_info=True)
        return None, None
    return identity, resolved_at


async def _persist_identity(
    conn: aiosqlite.Connection,
    source_id: str,
    identity: SourceIdentity,
    previous: SourceIdentity | None,
) -> None:
    """Writes a freshly-`whoami()`'d identity into `sources.identity_json`
    (envelope: `{"identity": ..., "resolved_at": ...}`, read back by
    `_parse_identity_envelope`) so the next poll's collector is constructed
    with it pre-seeded instead of re-resolving from the source's API. If
    `previous` is a DIFFERENT identity (not just a TTL-expired copy of the
    same one), that's very likely this source's credentials having been
    rotated to a different account -- surfaced loudly in the log (CLAUDE.md:
    nothing should change silently) rather than swapped in without a trace;
    still updates the cache either way, since a permanently-stale identity
    would be worse than a surfaced-but-applied change."""
    if previous is not None and previous.external_id != identity.external_id:
        logger.warning(
            "source %s: whoami() identity changed (was %r/%r, now %r/%r) -- "
            "if these credentials were rotated to a different account, "
            "mentions_me/from_me on messages collected under the old "
            "identity remain as computed at the time",
            source_id,
            previous.external_id,
            previous.display_name,
            identity.external_id,
            identity.display_name,
        )
    envelope = {"identity": identity.model_dump(), "resolved_at": _now()}
    await conn.execute(
        "UPDATE sources SET identity_json = ? WHERE id = ?",
        (json.dumps(envelope), source_id),
    )
    await conn.commit()


def _load_clients_yaml(config: AppConfig) -> str:
    """SPEC.md §4 point 3: a static client->environment mapping fed to the
    local model as classification context. Read lazily (once per poll iteration, not
    cached across the daemon's lifetime — it's a small file, and a user
    editing it shouldn't require a restart). Unset or missing both resolve
    to "" rather than raising — classification must keep working with no
    clients.yaml configured."""
    path = config.classification.clients_yaml_path
    if path is None:
        return ""
    resolved = Path(path).expanduser()
    if not resolved.exists():
        return ""
    try:
        return resolved.read_text()
    except OSError:
        logger.warning("failed to read clients_yaml_path=%s", resolved, exc_info=True)
        return ""


# --- Ingestion -> classification -> task pipeline (SPEC.md §4) --------------


async def _ensure_thread_id(conn: aiosqlite.Connection, source: str, thread_key: str) -> str:
    """`storage.ensure_thread`'s `ON CONFLICT (source, thread_key) DO NOTHING`
    means the id passed in is only actually stored the first time this pair
    is seen — always look the real id back up rather than assume ours won."""
    await ensure_thread(conn, _new_id("thread"), source, thread_key)
    row = await (
        await conn.execute(
            "SELECT id FROM threads WHERE source = ? AND thread_key = ?", (source, thread_key)
        )
    ).fetchone()
    assert row is not None, f"ensure_thread did not create/find a row for ({source!r}, {thread_key!r})"
    return row["id"]


async def poll_and_ingest_source(
    conn: aiosqlite.Connection,
    config: AppConfig,
    llm_client: LLMClient,
    source_row: Any,
    manifest: PluginManifest,
    collector: Collector,
    *,
    agent_bridge: AgentBridge | None = None,
    queue: PersistedSessionQueue | None = None,
    clients_yaml: str = "",
) -> None:
    """One poll of one source: ingest new/changed messages, group them into
    threads, and (re)classify every thread that was touched.

    `source_row` needs `id`, `kind`, `config_json`, and `default_claude_mode`
    (a `sources` table row, or an equivalent mapping/dict in tests).
    `agent_bridge`/`queue` are optional — when either is None, the
    batch-update push step is simply skipped, so this function alone is
    testable purely for its ingestion/(re)classification behavior without
    any daemon session plumbing.

    Grouping is by `(message.source, message.thread_key)` only — collectors
    (e.g. `SlackCollector`) already do their own time-gap pseudo-thread
    segmentation internally and hand back a final `thread_key` per message,
    so this layer does not re-segment.
    """
    messages = await collector.poll()
    if not messages:
        return

    grouped: dict[tuple[str, str], list[IncomingMessage]] = {}
    for message in messages:
        grouped.setdefault((message.source, message.thread_key), []).append(message)

    touched_thread_ids: list[str] = []
    for (source, thread_key), thread_messages in grouped.items():
        thread_id = await _ensure_thread_id(conn, source, thread_key)
        for message in sorted(thread_messages, key=lambda m: m.ts):
            await ingest_message(conn, message, thread_id)
            await record_thread_refs(conn, thread_id, message.text)
        await conn.execute(
            "UPDATE threads SET last_message_at = "
            "(SELECT MAX(ts) FROM messages WHERE thread_id = ?) WHERE id = ?",
            (thread_id, thread_id),
        )
        touched_thread_ids.append(thread_id)
    await conn.commit()

    for thread_id in touched_thread_ids:
        try:
            await _classify_and_link_task(
                conn,
                config,
                llm_client,
                source_row,
                thread_id,
                clients_yaml,
                agent_bridge=agent_bridge,
                queue=queue,
            )
        except Exception:  # noqa: BLE001 - a classification failure must not lose already-ingested messages
            logger.exception(
                "classification/task update failed for thread=%s (source=%s); "
                "messages were still ingested successfully",
                thread_id,
                source_row["id"],
            )


async def _thread_fingerprint(conn: aiosqlite.Connection, thread_id: str) -> str:
    """A cheap "has anything actually changed" signal for one thread:
    message count + latest ts/edited_at + reaction count. Deliberately NOT
    just `threads.last_message_at` -- a reaction added to an OLD message
    doesn't change that message's `ts`, and SPEC.md's "a reaction is a
    reclassification trigger too" must still fire in that case; the
    reaction count term makes sure it does."""
    row = await (
        await conn.execute(
            """
            SELECT COUNT(*) AS msg_count,
                   MAX(COALESCE(edited_at, ts)) AS latest_activity,
                   (SELECT COUNT(*) FROM reactions r
                    JOIN messages m2 ON m2.id = r.message_id
                    WHERE m2.thread_id = ?) AS reaction_count
            FROM messages WHERE thread_id = ?
            """,
            (thread_id, thread_id),
        )
    ).fetchone()
    return f"{row['msg_count']}:{row['latest_activity']}:{row['reaction_count']}"


async def _classify_and_link_task(
    conn: aiosqlite.Connection,
    config: AppConfig,
    llm_client: LLMClient,
    source_row: Any,
    thread_id: str,
    clients_yaml: str,
    *,
    agent_bridge: AgentBridge | None,
    queue: PersistedSessionQueue | None,
) -> None:
    thread_row = await (
        await conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,))
    ).fetchone()
    message_rows = await (
        await conn.execute("SELECT * FROM messages WHERE thread_id = ? ORDER BY ts", (thread_id,))
    ).fetchall()
    if not message_rows:
        return

    task_link = await (
        await conn.execute("SELECT task_id FROM task_threads WHERE thread_id = ?", (thread_id,))
    ).fetchone()

    fingerprint = await _thread_fingerprint(conn, thread_id)
    if task_link is not None and fingerprint == thread_row["last_classified_fingerprint"]:
        # A thread that already has a task, whose content/reactions haven't
        # changed since it was last classified -- nothing new for the local
        # model to say, and nothing that could have raised urgency or warranted a
        # batch push either. First-time classification (task_link is None)
        # always proceeds regardless of any stale/None fingerprint.
        return

    few_shot = await fetch_few_shot_components(conn)
    classification = await classify_thread(
        llm_client, config, thread_row, message_rows, clients_yaml, few_shot
    )
    await conn.execute(
        "UPDATE threads SET last_classified_fingerprint = ? WHERE id = ?", (fingerprint, thread_id)
    )

    title_update = resolve_title_update(thread_row, classification)
    if title_update is not None:
        await conn.execute("UPDATE threads SET title = ? WHERE id = ?", (title_update, thread_id))
    await conn.commit()

    if task_link is None:
        task_id = await _create_task_for_thread(conn, source_row, thread_id, message_rows[0], classification)
        # A brand-new task's first classification has no "before" urgency to
        # compare against; urgency==3 on creation is treated the same as a
        # reclassification that just raised it there, so it isn't held back
        # by the debounce on the very first batch update either.
        urgency_raised_to_max = classification.urgency == 3
    else:
        task_id = task_link["task_id"]
        urgency_raised_to_max = await _reclassify_task(conn, task_id, classification)

    if await _maybe_auto_close_task(conn, task_id, classification):
        # The task is done -- no batch update to push, and nothing further
        # for this thread this poll (CLAUDE.md: an auto-close must be
        # visible/reversible, never silent, but it also isn't a reason to
        # bother a just-closed task's Claude session with a batch turn).
        return

    if agent_bridge is not None and queue is not None:
        await _maybe_push_batch_update(
            conn, config, task_id, thread_id, agent_bridge, queue, urgency_raised_to_max
        )


async def _create_task_for_thread(
    conn: aiosqlite.Connection,
    source_row: Any,
    thread_id: str,
    first_message_row: Any,
    classification: Any,
) -> str:
    task_id = _new_id("task")
    priority_score = compute_priority_score(
        classification.urgency, classification.importance, classification.environment
    )
    claude_mode = await resolve_default_claude_mode(
        conn, source_row["id"], first_message_row["author"]
    )
    await conn.execute(
        "INSERT INTO tasks (id, title, title_source, urgency, importance, environment, category, "
        "clients_affected_json, priority_source, priority_score, claude_mode, requires_user_decision) "
        "VALUES (?, ?, 'auto', ?, ?, ?, ?, ?, 'auto', ?, ?, ?)",
        (
            task_id,
            classification.title,
            classification.urgency,
            classification.importance,
            classification.environment.value,
            classification.category.value,
            json.dumps(classification.clients_affected),
            priority_score,
            claude_mode,
            int(classification.requires_user_decision),
        ),
    )
    await conn.execute(
        "INSERT INTO task_threads (task_id, thread_id) VALUES (?, ?)", (task_id, thread_id)
    )
    await conn.commit()
    return task_id


async def _reclassify_task(conn: aiosqlite.Connection, task_id: str, classification: Any) -> bool:
    """Applies `tasks.priority.apply_classification`'s write rules (manual
    priority is fully sticky; auto priority only ever raises) and returns
    whether this reclassification just raised urgency to the maximum (3) —
    the one case that skips the batch-update debounce."""
    existing = await (await conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))).fetchone()
    before_urgency = existing["urgency"]
    updates = apply_classification(existing, classification)
    # requires_user_decision is refreshed from every classification
    # regardless of priority_source stickiness -- CLAUDE.md/SPEC.md's
    # vacation-mode notification gating needs the LATEST "does this need
    # you personally" signal, not one frozen the moment a human manually
    # set the priority (unrelated concerns: priority stickiness is about
    # urgency/importance/environment/category ranking, not this).
    updates["requires_user_decision"] = int(classification.requires_user_decision)
    set_clause = ", ".join(f"{col} = ?" for col in updates)
    await conn.execute(
        f"UPDATE tasks SET {set_clause}, updated_at = ? WHERE id = ?",
        (*updates.values(), _now(), task_id),
    )
    await conn.commit()
    after_urgency = updates.get("urgency", before_urgency)
    return after_urgency == 3 and before_urgency != 3


def _is_muted(muted_until: str | None, now: datetime) -> bool:
    """Whether a `projects.muted_until` value is currently in effect (vacation
    mode, SPEC.md) -- `None` (never muted, or already-cleared) is never
    muted; a past timestamp (an expired mute) is never muted either. The
    one-line predicate both `main._project_muted` (gates conservative
    auto-close) and `web.app._task_signatures` (gates the SSE
    notification feed) need -- mirrored in both modules rather than shared
    via import, same as `_parse_ts`: the web layer must not depend on the
    daemon entry point.

    `web.app.MuteProjectRequest` validates `muted_until` before it's ever
    written, so a malformed value shouldn't reach here in practice -- this
    is defense in depth, not the primary guard: unlike every other
    per-source/per-task failure in the daemon loop, an uncaught
    `ValueError` here (inside `_classify_and_link_task`) would take down
    the ENTIRE poll iteration, not just the one affected project, so a
    corrupt value must degrade to "not muted" rather than propagate."""
    if muted_until is None:
        return False
    try:
        return _parse_ts(muted_until) > now
    except ValueError:
        logger.warning("corrupt muted_until value %r, treating as not muted", muted_until)
        return False


async def _project_muted(conn: aiosqlite.Connection, task_id: str) -> bool:
    """Whether the task's assigned project (if any) is currently muted. A
    task with no project, or whose project has never been muted / whose
    mute has already expired, is never considered muted."""
    row = await (
        await conn.execute(
            "SELECT p.muted_until FROM tasks t LEFT JOIN projects p ON p.id = t.project_id "
            "WHERE t.id = ?",
            (task_id,),
        )
    ).fetchone()
    if row is None:
        return False
    return _is_muted(row["muted_until"], datetime.now(UTC))


async def _maybe_auto_close_task(conn: aiosqlite.Connection, task_id: str, classification: Any) -> bool:
    """Vacation-mode conservative auto-close (CLAUDE.md): a task is
    auto-closed only when ALL of these hold --

    - `classification.resolved_by_other` is True (someone other than the
      local user appears to have handled/resolved the thread),
    - `classification.requires_user_decision` is False -- a HARD override:
      a thread that explicitly needs the local user's own decision is
      NEVER auto-closed, no matter how "resolved" it otherwise looks,
    - the task's assigned project is currently muted (`_project_muted`) --
      auto-close is scoped to vacation mode ONLY, never a general
      "the classifier thinks this is done" feature; a task with no project,
      or an unmuted one, is never auto-closed by this path.

    Returns whether the task was actually auto-closed (the caller uses this
    to skip the batch-update push -- nothing left to push to a task that
    was just marked done)."""
    if not classification.resolved_by_other or classification.requires_user_decision:
        return False
    if not await _project_muted(conn, task_id):
        return False

    reason = (
        f"resolved by someone else while you were away "
        f"(category: {classification.category.value})"
    )
    await auto_close_task(conn, task_id, reason)
    logger.info("auto-closed task=%s (vacation mode): %s", task_id, reason)
    return True


async def _resolve_session_cwd(conn: aiosqlite.Connection, config: AppConfig, task_id: str) -> str:
    """SPEC.md §7.2: a task's assigned project path if it has one, else the
    sandbox fallback `~/.quietdesk/sessions/{task_id}/`."""
    row = await (
        await conn.execute(
            "SELECT p.path AS project_path FROM tasks t "
            "LEFT JOIN projects p ON p.id = t.project_id WHERE t.id = ?",
            (task_id,),
        )
    ).fetchone()
    if row is not None and row["project_path"]:
        return row["project_path"]
    return str(config.data_dir / "sessions" / task_id)


async def _maybe_push_batch_update(
    conn: aiosqlite.Connection,
    config: AppConfig,
    task_id: str,
    thread_id: str,
    agent_bridge: AgentBridge,
    queue: PersistedSessionQueue,
    urgency_raised_to_max: bool,
) -> None:
    """Debounce bookkeeping (SPEC.md §7: "Debounced (default 5 minutes),
    except an immediate push when reclassification raises urgency to
    maximum"): compares the touched thread's `last_message_at` against the
    task's `last_batch_pushed_at` (migration 0010) — only pushes when
    there's genuinely new message activity in this thread since the last
    push, AND either enough time has elapsed or `urgency_raised_to_max`
    bypasses the wait entirely. `last_batch_pushed_at IS NULL` (never
    pushed) always pushes immediately — nothing to debounce against yet.
    """
    if not await should_push_batch_update(conn, task_id):
        return

    task_row = await (await conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))).fetchone()
    thread_row = await (await conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,))).fetchone()

    last_message_at = thread_row["last_message_at"]
    last_pushed_at = task_row["last_batch_pushed_at"]

    if last_pushed_at is not None:
        if last_message_at is None or _parse_ts(last_message_at) <= _parse_ts(last_pushed_at):
            return  # nothing new in this thread since the last push
        if not urgency_raised_to_max:
            debounce = timedelta(seconds=config.daemon.batch_debounce_seconds)
            if datetime.now(UTC) - _parse_ts(last_pushed_at) < debounce:
                return

    count_row = await (
        await conn.execute(
            "SELECT COUNT(*) AS c FROM messages WHERE thread_id = ? AND (? IS NULL OR ts > ?)",
            (thread_id, last_pushed_at, last_pushed_at),
        )
    ).fetchone()
    new_count = count_row["c"]
    if new_count == 0:
        return

    cwd = await _resolve_session_cwd(conn, config, task_id)
    session_id = await agent_bridge.start_session(task_id, cwd)
    thread_title = thread_row["title"] or thread_row["thread_key"]
    prompt = (
        f"{new_count} new message(s) arrived in thread \"{thread_title}\" "
        f"(task: \"{task_row['title']}\"). Review the new messages and handle as appropriate."
    )
    await queue.enqueue(session_id, prompt, "sonnet", PermissionMode.headless, origin="daemon_batch")

    await conn.execute("UPDATE tasks SET last_batch_pushed_at = ? WHERE id = ?", (_now(), task_id))
    await conn.commit()


LAST_SELF_REVIEW_SETTING_KEY = "last_self_review_at"
"""`settings` key/value row (migration 0008) holding the wall-clock time the
scheduled self-review last actually ran -- survives a daemon restart, same
role `tasks.last_batch_pushed_at` plays for `_maybe_push_batch_update`."""


async def _maybe_run_scheduled_self_review(
    conn: aiosqlite.Connection, config: AppConfig, llm_client: LLMClient
) -> None:
    """SPEC.md §6 "weekly self-review agent": runs
    `classify.self_review.run_and_persist_self_review` at most once every
    `config.daemon.self_review_interval_seconds`, gated the same way
    `_maybe_push_batch_update` gates on `last_batch_pushed_at` -- a
    persisted checkpoint (`settings.last_self_review_at`) compared against
    wall-clock time, so the interval survives a daemon restart rather than
    resetting to "never run" on every process start.

    `self_review_interval_seconds` is `None`/`0` by default (disabled,
    matching `ongoing_folder_enabled`'s opt-in-by-default-off convention) --
    on-demand self-review (the MCP tool / HTTP route) is unaffected either
    way.
    """
    interval = config.daemon.self_review_interval_seconds
    if not interval:
        return

    last_run_at = await get_setting(conn, LAST_SELF_REVIEW_SETTING_KEY)
    if last_run_at is not None:
        elapsed = datetime.now(UTC) - _parse_ts(last_run_at)
        if elapsed < timedelta(seconds=interval):
            return

    try:
        proposals = await run_and_persist_self_review(llm_client, config, conn)
        if proposals:
            logger.info("scheduled self-review found %d proposal(s)", len(proposals))
    except Exception:  # noqa: BLE001 - a broken/unreachable LLM must never crash the poll loop
        logger.exception("scheduled self-review failed")
    finally:
        # Advance the checkpoint even on failure -- otherwise an unreachable
        # LLM would retry every single poll tick forever instead of waiting
        # out the configured interval like a healthy run would.
        await set_setting(conn, LAST_SELF_REVIEW_SETTING_KEY, _now())


# --- Daemon poll loop --------------------------------------------------------


async def _poll_once(
    conn: aiosqlite.Connection,
    config: AppConfig,
    llm_client: LLMClient,
    agent_bridge: AgentBridge,
    queue: PersistedSessionQueue,
) -> None:
    """One iteration: discover plugin manifests, instantiate + poll every
    enabled source, then (optionally) refresh the `~/ongoing/` projection
    and (optionally, separately gated) run a scheduled self-review pass.

    A source that fails to instantiate or poll is recorded as `status =
    'error'` on its `sources` row and skipped — it must never take down
    polling for the other sources (SPEC.md's plugin loader requirement).
    """
    manifests = discover_manifests([BUILTIN_COLLECTORS_DIR, config.plugins_dir])
    manifest_by_kind = {manifest.name: manifest for _, manifest in manifests}
    clients_yaml = _load_clients_yaml(config)

    source_rows = await (await conn.execute("SELECT * FROM sources WHERE enabled = 1")).fetchall()

    for source_row in source_rows:
        manifest = manifest_by_kind.get(source_row["kind"])
        if manifest is None:
            logger.warning(
                "no plugin manifest found for source kind=%r (id=%r); skipping poll this round",
                source_row["kind"],
                source_row["id"],
            )
            continue

        cached_identity, resolved_at = (
            _parse_identity_envelope(source_row["identity_json"]) if manifest.identity else (None, None)
        )
        identity_is_fresh = (
            cached_identity is not None
            and resolved_at is not None
            and (datetime.now(UTC) - resolved_at) <= _IDENTITY_TTL
        )

        try:
            collector = instantiate_collector(
                manifest,
                dict(source_row),
                conn=conn,
                identity=cached_identity if identity_is_fresh else None,
            )
        except Exception as exc:  # noqa: BLE001 - one bad source must never take down the loop
            logger.error("failed to instantiate collector for source %s: %s", source_row["id"], exc)
            await conn.execute(
                "UPDATE sources SET status = 'error', last_error = ? WHERE id = ?",
                (str(exc), source_row["id"]),
            )
            await conn.commit()
            continue

        # Resolve+persist identity once per source lifetime (or once every
        # `_IDENTITY_TTL`), rather than letting the freshly-instantiated
        # collector re-resolve it via a live API call every single poll --
        # `sources.identity_json` is exactly the persistent cache this is
        # for (see `_parse_identity_envelope`/`_persist_identity`). A
        # `whoami()` failure here is non-fatal: this poll's mention/
        # authorship signals just stay ungrounded (None), same as any
        # collector that doesn't support `identity` at all -- it must never
        # take down polling for this or any other source.
        if manifest.identity and not identity_is_fresh and hasattr(collector, "whoami"):
            try:
                resolved_identity = await collector.whoami()
            except Exception as exc:  # noqa: BLE001 - see docstring above
                logger.warning("source %s: whoami() failed this poll: %s", source_row["id"], exc)
            else:
                await _persist_identity(conn, source_row["id"], resolved_identity, previous=cached_identity)

        try:
            await poll_and_ingest_source(
                conn,
                config,
                llm_client,
                source_row,
                manifest,
                collector,
                agent_bridge=agent_bridge,
                queue=queue,
                clients_yaml=clients_yaml,
            )
            await conn.execute(
                "UPDATE sources SET status = 'ok', last_error = NULL, last_polled_at = ? WHERE id = ?",
                (_now(), source_row["id"]),
            )
            await conn.commit()
        except Exception as exc:  # noqa: BLE001 - ditto: one source's poll failure must not sink the rest
            logger.exception("poll_and_ingest_source failed for source %s", source_row["id"])
            await conn.execute(
                "UPDATE sources SET status = 'error', last_error = ? WHERE id = ?",
                (str(exc), source_row["id"]),
            )
            await conn.commit()

    if config.daemon.ongoing_folder_enabled:
        try:
            await sync_ongoing_folders(conn, config)
        except Exception:  # noqa: BLE001 - the ongoing-folder projection is best-effort
            logger.exception("sync_ongoing_folders failed")

    await _maybe_run_scheduled_self_review(conn, config, llm_client)


async def daemon_poll_loop(
    conn: aiosqlite.Connection,
    config: AppConfig,
    llm_client: LLMClient,
    agent_bridge: AgentBridge,
    queue: PersistedSessionQueue,
) -> None:
    """Runs `_poll_once` forever, `config.daemon.poll_interval_seconds` apart,
    until cancelled. Every iteration is wrapped in a broad try/except — a
    poll loop must never crash the daemon process, ever (per-source failures
    are already isolated inside `_poll_once`; this is defense against
    anything that slips past that, e.g. a bug in this loop's own
    bookkeeping or a transient DB error)."""
    while True:
        try:
            await _poll_once(conn, config, llm_client, agent_bridge, queue)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - see docstring
            logger.exception("daemon_poll_loop iteration failed")
        await asyncio.sleep(config.daemon.poll_interval_seconds)


async def _amain(config: AppConfig) -> None:
    config.ensure_dirs()

    # Dedicated connection for the bridge/queue, separate from the one
    # web.app.create_app's own lifespan opens for request handlers. Both
    # point at the same WAL-mode SQLite file — the standard
    # multiple-connections-per-file SQLite pattern, not a bug; storage.migrate()
    # is idempotent so it's harmless that both connections apply it on open.
    conn = await connect(config.db_path)

    llm_client = LLMClient(config)
    try:
        await llm_client.preflight()
    except LLMError:
        logger.warning(
            "LocalAI preflight failed at startup (%s) — classification/routing calls "
            "will fail until it's reachable; the web UI itself still starts.",
            config.llm.base_url,
            exc_info=True,
        )

    bridge = ClaudeAgentBridge(conn, PermissionGate())
    queue = PersistedSessionQueue(conn, bridge, config)
    recovered = await queue.start()
    if recovered:
        logger.info("recovered %d turn(s) stuck 'running' from a previous crash", recovered)

    poll_task = asyncio.create_task(daemon_poll_loop(conn, config, llm_client, bridge, queue))

    # Built once at startup, not per-request: a source's Sender doesn't
    # change without a config edit, and rebuilding it on every reaction/reply
    # would mean an extra plugin-load + collector-construction per call.
    # Empty (no live credentials configured) resolves to `{}`, and
    # `service.py`'s send_reply/mark_read/add_reaction/remove_reaction
    # already handle a missing registry entry gracefully (SPEC.md §11) --
    # this is real wiring, not a stub, it just has nothing to populate it
    # with yet.
    sender_registry = await build_sender_registry(
        conn, config, [BUILTIN_COLLECTORS_DIR, config.plugins_dir]
    )
    if sender_registry:
        logger.info("loaded senders for sources: %s", sorted(sender_registry))

    app = create_app(
        config,
        config.db_path,
        agent_bridge=bridge,
        turn_queue=queue,
        llm_client=llm_client,
        sender_registry=sender_registry,
    )

    server = uvicorn.Server(
        uvicorn.Config(app, host=config.server.host, port=config.server.port, log_level="info")
    )
    try:
        await server.serve()
    finally:
        poll_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await poll_task
        await llm_client.aclose()
        await conn.close()


def run() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_amain(load_config()))


if __name__ == "__main__":
    run()
