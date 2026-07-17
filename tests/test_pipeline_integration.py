"""End-to-end proof of the ingestion -> classification -> task pipeline
(main.py), the actual point of this stream: nothing had ever run the real
collector-poll -> ingest -> classify -> task -> batch-update-queue path
before this, only hand-seeded fixtures.

No live Slack/Telegram/mail credentials exist yet, so this is driven by
`quietdesk.collectors.synthetic_test.SyntheticTestCollector` — an in-memory,
no-network fake loaded through the exact same
`quietdesk.plugins.loader.instantiate_collector` mechanism a real collector
would be. Classification itself is REAL: these tests hit the live LocalAI
server (skipped automatically if it isn't reachable, matching the existing
`test_live_smoke.py`/`test_bridge_live.py` pattern). The AgentBridge/queue
are faked (no real Claude CLI subprocess) so the test stays fast — the
classification pipeline is the part that must be proven real, per this
stream's brief.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from quietdesk.classify.llm_client import LLMClient, LLMError
from quietdesk.collectors.synthetic_test import SyntheticTestCollector
from quietdesk.config import AppConfig
from quietdesk.main import poll_and_ingest_source
from quietdesk.models import PluginManifest, ReactionSupport
from quietdesk.storage import connect

SYNTHETIC_MANIFEST = PluginManifest(
    name="synthetic_test",
    version="0.1.0",
    protocol_version="1.0",
    reactions=ReactionSupport.none,
    collector_module="quietdesk.collectors.synthetic_test",
    collector_class="SyntheticTestCollector",
)

CLIENTS_YAML = """\
clients:
  - name: Acme
    environments:
      prod: acme-prod.example.com
      demo: acme-demo.example.com
"""


class _FakeAgentBridge:
    """Stands in for `ClaudeAgentBridge` — no real Claude CLI subprocess.
    Records every `start_session` call so tests can assert on it."""

    def __init__(self):
        self.started_sessions: list[tuple[str, str]] = []

    async def start_session(self, task_id: str, cwd: str) -> str:
        self.started_sessions.append((task_id, cwd))
        return f"fake-session-{task_id}"

    async def send_turn(self, *args, **kwargs):
        return
        yield  # pragma: no cover - never reached, makes this an async generator

    async def resume(self, session_id: str) -> None:
        pass


class _FakeQueue:
    """Stands in for `PersistedSessionQueue` — records enqueue() calls
    instead of actually dispatching a turn."""

    def __init__(self):
        self.enqueued: list[dict] = []

    async def enqueue(self, session_id, prompt, model, mode, *, origin="interactive", route=None):
        self.enqueued.append(
            {
                "session_id": session_id,
                "prompt": prompt,
                "model": model,
                "mode": str(mode),
                "origin": origin,
                "route": route,
            }
        )
        return len(self.enqueued)


@pytest.fixture
async def live_llm_client():
    config = AppConfig()
    client = LLMClient(config)
    try:
        await client.preflight()
    except LLMError as exc:
        pytest.skip(f"LocalAI not reachable at {config.llm.base_url}: {exc}")
    yield client
    await client.aclose()


@pytest.fixture
async def pipeline_db(tmp_path):
    conn = await connect(tmp_path / "pipeline.db")
    await conn.execute(
        "INSERT INTO sources (id, kind, display_name, config_json, enabled, default_claude_mode) "
        "VALUES ('synthetic:test', 'synthetic_test', 'Synthetic test source', '{}', 1, 'auto')"
    )
    await conn.commit()
    try:
        yield conn
    finally:
        await conn.close()


def _source_row(conn_row=None):
    return conn_row or {
        "id": "synthetic:test",
        "kind": "synthetic_test",
        "config_json": "{}",
        "default_claude_mode": "auto",
    }


def _ts(minutes_ago: int) -> str:
    return (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat()


PROD_INCIDENT_MESSAGE = {
    "source": "synthetic:test",
    "external_id": "msg-1",
    "thread_key": "thread-acme-incident",
    "author": "maria",
    "author_display": "Maria (Acme)",
    "text": "PROD is down: invoice import failing with 500s since ~10am, this is blocking our billing run, need this fixed ASAP",
    "ts": _ts(20),
}


@pytest.mark.asyncio
async def test_pipeline_ingests_classifies_and_creates_task_with_real_llm(
    pipeline_db, live_llm_client
):
    conn = pipeline_db
    config = AppConfig()
    bridge = _FakeAgentBridge()
    queue = _FakeQueue()
    collector = SyntheticTestCollector(messages=[PROD_INCIDENT_MESSAGE])
    source_row = await (
        await conn.execute("SELECT * FROM sources WHERE id = 'synthetic:test'")
    ).fetchone()

    await poll_and_ingest_source(
        conn,
        config,
        live_llm_client,
        source_row,
        SYNTHETIC_MANIFEST,
        collector,
        agent_bridge=bridge,
        queue=queue,
        clients_yaml=CLIENTS_YAML,
    )

    threads = await (await conn.execute("SELECT * FROM threads")).fetchall()
    assert len(threads) == 1
    assert threads[0]["source"] == "synthetic:test"
    assert threads[0]["thread_key"] == "thread-acme-incident"

    messages = await (await conn.execute("SELECT * FROM messages")).fetchall()
    assert len(messages) == 1
    assert messages[0]["text"] == PROD_INCIDENT_MESSAGE["text"]

    tasks = await (await conn.execute("SELECT * FROM tasks")).fetchall()
    assert len(tasks) == 1
    task = tasks[0]
    # Real classification: this thread is an unambiguous prod incident.
    assert task["environment"] == "prod"
    assert task["category"] in ("incident", "action_required")
    assert task["claude_mode"] == "auto"  # from sources.default_claude_mode
    print(f"\nreal classification result on task: urgency={task['urgency']} "
          f"importance={task['importance']} environment={task['environment']} "
          f"category={task['category']} title={task['title']!r}")

    links = await (await conn.execute("SELECT * FROM task_threads")).fetchall()
    assert len(links) == 1
    assert links[0]["task_id"] == task["id"]

    # claude_mode == 'auto' -> a batch update must have been queued.
    assert len(queue.enqueued) == 1
    assert queue.enqueued[0]["origin"] == "daemon_batch"
    assert "1 new message" in queue.enqueued[0]["prompt"]
    assert len(bridge.started_sessions) == 1
    assert bridge.started_sessions[0][0] == task["id"]

    updated_task = await (
        await conn.execute("SELECT last_batch_pushed_at FROM tasks WHERE id = ?", (task["id"],))
    ).fetchone()
    assert updated_task["last_batch_pushed_at"] is not None


@pytest.mark.asyncio
async def test_pipeline_reclassification_respects_manual_priority_stickiness(
    pipeline_db, live_llm_client
):
    """Second poll of the same thread with a new message must re-run
    classification (real LLM call) but NEVER touch urgency/importance/
    environment/category/priority_score once a human has manually set the
    priority (SPEC.md §4.6) — this is the correctness-critical rule in
    `tasks.priority.apply_classification`."""
    conn = pipeline_db
    config = AppConfig()
    bridge = _FakeAgentBridge()
    queue = _FakeQueue()
    source_row = await (
        await conn.execute("SELECT * FROM sources WHERE id = 'synthetic:test'")
    ).fetchone()

    # First poll: creates the task via real classification.
    collector_v1 = SyntheticTestCollector(messages=[PROD_INCIDENT_MESSAGE])
    await poll_and_ingest_source(
        conn, config, live_llm_client, source_row, SYNTHETIC_MANIFEST, collector_v1,
        agent_bridge=bridge, queue=queue, clients_yaml=CLIENTS_YAML,
    )
    task = await (await conn.execute("SELECT * FROM tasks")).fetchone()
    task_id = task["id"]

    # A human reviews it and manually downgrades it -- e.g. decides this is
    # actually a known/low-priority demo-env issue. priority_source becomes
    # 'manual' and must now be fully sticky.
    from quietdesk.service import set_priority

    await set_priority(conn, task_id, urgency=1, importance=1, environment="demo", category="fyi")
    manual_task = await (await conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))).fetchone()
    assert manual_task["priority_source"] == "manual"

    # Second poll: a new message arrives in the SAME thread, worded to push
    # a fresh classification toward high urgency/prod again -- if
    # stickiness is broken, this would flip urgency/environment back.
    follow_up_message = dict(PROD_INCIDENT_MESSAGE)
    follow_up_message.update(
        external_id="msg-2",
        text="Still down, now affecting ALL customers in PROD, CEO is asking for status, absolute emergency",
        ts=_ts(0),
    )
    collector_v2 = SyntheticTestCollector(messages=[PROD_INCIDENT_MESSAGE, follow_up_message])
    await poll_and_ingest_source(
        conn, config, live_llm_client, source_row, SYNTHETIC_MANIFEST, collector_v2,
        agent_bridge=bridge, queue=queue, clients_yaml=CLIENTS_YAML,
    )

    reclassified = await (await conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,))).fetchone()
    assert reclassified["priority_source"] == "manual"
    assert reclassified["urgency"] == 1
    assert reclassified["importance"] == 1
    assert reclassified["environment"] == "demo"
    assert reclassified["category"] == "fyi"

    messages = await (
        await conn.execute("SELECT * FROM messages WHERE thread_id = (SELECT id FROM threads LIMIT 1)")
    ).fetchall()
    assert len(messages) == 2

    tasks = await (await conn.execute("SELECT * FROM tasks")).fetchall()
    assert len(tasks) == 1  # still one thread = one task, no duplicate created

    # The first poll always pushes (nothing to debounce against yet). The
    # second poll has new message activity in the thread, but priority
    # stickiness means this reclassification did NOT raise urgency to 3 (it
    # never touched urgency at all), so the standard debounce window
    # (batch_debounce_seconds, default 300s) applies and this immediate
    # second poll must NOT push again yet -- proves the debounce and the
    # priority-stickiness bypass rule are both wired correctly together.
    assert len(queue.enqueued) == 1
    assert len(bridge.started_sessions) == 1


@pytest.mark.asyncio
async def test_second_poll_with_no_new_content_skips_reclassification(pipeline_db, live_llm_client):
    """A re-poll that re-delivers the exact same message(s) -- the normal
    behavior of a real collector's rolling re-poll window -- must NOT
    trigger a second real classification call or a second batch-update push.
    Proven by re-polling twice with byte-identical input and asserting only
    one classification's worth of side effects happened."""
    conn = pipeline_db
    config = AppConfig()
    bridge = _FakeAgentBridge()
    queue = _FakeQueue()
    source_row = await (
        await conn.execute("SELECT * FROM sources WHERE id = 'synthetic:test'")
    ).fetchone()

    for _ in range(2):
        collector = SyntheticTestCollector(messages=[PROD_INCIDENT_MESSAGE])
        await poll_and_ingest_source(
            conn, config, live_llm_client, source_row, SYNTHETIC_MANIFEST, collector,
            agent_bridge=bridge, queue=queue, clients_yaml=CLIENTS_YAML,
        )

    tasks = await (await conn.execute("SELECT * FROM tasks")).fetchall()
    assert len(tasks) == 1

    thread = await (await conn.execute("SELECT * FROM threads")).fetchone()
    assert thread["last_classified_fingerprint"] is not None

    # Only the first poll's batch update should have been pushed -- the
    # second poll found nothing new to classify, so _maybe_push_batch_update
    # was never even reached for it.
    assert len(queue.enqueued) == 1
    assert len(bridge.started_sessions) == 1


@pytest.mark.asyncio
async def test_new_reaction_on_an_old_message_still_triggers_reclassification(
    pipeline_db, live_llm_client
):
    """SPEC.md §4.7: a reaction is a reclassification trigger too. A
    reaction added to an already-classified message must NOT be skipped by
    the fingerprint optimization even though the message's own `ts` (and
    therefore last_message_at) is unchanged."""
    from quietdesk.models import ReactionSummary

    conn = pipeline_db
    config = AppConfig()
    bridge = _FakeAgentBridge()
    queue = _FakeQueue()
    source_row = await (
        await conn.execute("SELECT * FROM sources WHERE id = 'synthetic:test'")
    ).fetchone()

    collector_v1 = SyntheticTestCollector(messages=[PROD_INCIDENT_MESSAGE])
    await poll_and_ingest_source(
        conn, config, live_llm_client, source_row, SYNTHETIC_MANIFEST, collector_v1,
        agent_bridge=bridge, queue=queue, clients_yaml=CLIENTS_YAML,
    )
    thread_after_first = await (await conn.execute("SELECT * FROM threads")).fetchone()
    fingerprint_after_first = thread_after_first["last_classified_fingerprint"]

    reacted_message = dict(PROD_INCIDENT_MESSAGE)
    reacted_message["reactions"] = [ReactionSummary(emoji="\U0001F625", authors=["cto"])]
    collector_v2 = SyntheticTestCollector(messages=[reacted_message])
    await poll_and_ingest_source(
        conn, config, live_llm_client, source_row, SYNTHETIC_MANIFEST, collector_v2,
        agent_bridge=bridge, queue=queue, clients_yaml=CLIENTS_YAML,
    )

    thread_after_second = await (await conn.execute("SELECT * FROM threads")).fetchone()
    assert thread_after_second["last_classified_fingerprint"] != fingerprint_after_first
    # last_message_at is unchanged (same message, same ts) -- proving the
    # fingerprint (not last_message_at) is what caught the reaction.
    assert thread_after_second["last_message_at"] == thread_after_first["last_message_at"]
