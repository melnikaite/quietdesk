"""Tests for the scheduled self-review trigger (SPEC.md §6): `main.py`'s
`_maybe_run_scheduled_self_review`, gated by
`config.daemon.self_review_interval_seconds` and a persisted
`settings.last_self_review_at` checkpoint, plus the underlying
`classify.self_review.run_and_persist_self_review` / `list_pending_proposals`
persistence this stream adds around the previously-transient
`review_corrections`.

Timing is controlled the same way `tests/test_pipeline_integration.py`
controls `last_batch_pushed_at`/`last_message_at`: by writing an explicit
past timestamp directly into the DB rather than mocking `datetime.now` or
sleeping in real time.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from quietdesk.classify.llm_client import LLMClient
from quietdesk.classify.self_review import list_pending_proposals, run_and_persist_self_review
from quietdesk.config import AppConfig
from quietdesk.main import LAST_SELF_REVIEW_SETTING_KEY, _maybe_run_scheduled_self_review
from quietdesk.service import get_setting, set_setting
from quietdesk.storage import connect
from scripts.generate_fixtures import main as generate_fixtures_main

PROPOSAL_JSON = json.dumps(
    {
        "proposals": [
            {
                "prompt_name": "classifier",
                "kind": "few_shot",
                "content": "Acme threads are consistently raised to urgency=3.",
                "reasoning": "4 corrections raised priority on Acme threads",
                "based_on_correction_ids": [1, 2, 3, 4],
            }
        ]
    }
)


class FakeLLMClient:
    def __init__(self, response: str):
        self._response = response
        self.calls: list[list[dict]] = []

    async def chat(self, messages, **kwargs) -> str:
        self.calls.append(messages)
        return self._response


class RaisingLLMClient:
    async def chat(self, messages, **kwargs) -> str:
        raise httpx.ConnectError("connection refused")


def _iso_seconds_ago(seconds: int) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@pytest.fixture
async def seeded_conn(tmp_path):
    db_path = tmp_path / "scheduled_self_review.db"
    await generate_fixtures_main(db_path, reset=True)
    conn = await connect(db_path)
    try:
        yield conn
    finally:
        await conn.close()


# --- persistence around review_corrections (classify/self_review.py) --------


@pytest.mark.asyncio
async def test_run_and_persist_self_review_persists_proposals(seeded_conn):
    llm = FakeLLMClient(PROPOSAL_JSON)
    proposals = await run_and_persist_self_review(llm, AppConfig(), seeded_conn)
    assert len(proposals) == 1

    pending = await list_pending_proposals(seeded_conn)
    assert len(pending) == 1
    assert pending[0]["content"] == "Acme threads are consistently raised to urgency=3."
    assert pending[0]["status"] == "pending"
    assert pending[0]["based_on_correction_ids"] == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_run_and_persist_self_review_persists_nothing_on_no_proposals(seeded_conn):
    llm = FakeLLMClient(json.dumps({"proposals": []}))
    proposals = await run_and_persist_self_review(llm, AppConfig(), seeded_conn)
    assert proposals == []
    assert await list_pending_proposals(seeded_conn) == []


# --- interval gating (main.py's _maybe_run_scheduled_self_review) -----------


@pytest.mark.asyncio
async def test_scheduled_self_review_disabled_by_default_does_nothing(seeded_conn):
    config = AppConfig()
    assert config.daemon.self_review_interval_seconds in (None, 0)
    llm = FakeLLMClient(PROPOSAL_JSON)

    await _maybe_run_scheduled_self_review(seeded_conn, config, llm)

    assert llm.calls == []
    assert await list_pending_proposals(seeded_conn) == []
    assert await get_setting(seeded_conn, LAST_SELF_REVIEW_SETTING_KEY) is None


@pytest.mark.asyncio
async def test_scheduled_self_review_runs_on_first_call_with_no_checkpoint(seeded_conn):
    config = AppConfig(daemon={"self_review_interval_seconds": 300})
    llm = FakeLLMClient(PROPOSAL_JSON)

    await _maybe_run_scheduled_self_review(seeded_conn, config, llm)

    assert len(llm.calls) == 1
    assert len(await list_pending_proposals(seeded_conn)) == 1
    assert await get_setting(seeded_conn, LAST_SELF_REVIEW_SETTING_KEY) is not None


@pytest.mark.asyncio
async def test_scheduled_self_review_skips_when_interval_not_yet_elapsed(seeded_conn):
    config = AppConfig(daemon={"self_review_interval_seconds": 300})
    llm = FakeLLMClient(PROPOSAL_JSON)

    # Checkpoint set 10s ago, interval is 300s -- nowhere near due.
    await set_setting(seeded_conn, LAST_SELF_REVIEW_SETTING_KEY, _iso_seconds_ago(10))

    await _maybe_run_scheduled_self_review(seeded_conn, config, llm)

    assert llm.calls == []
    assert await list_pending_proposals(seeded_conn) == []


@pytest.mark.asyncio
async def test_scheduled_self_review_runs_again_once_interval_has_elapsed(seeded_conn):
    config = AppConfig(daemon={"self_review_interval_seconds": 5})
    llm = FakeLLMClient(PROPOSAL_JSON)

    # Checkpoint set 60s ago, interval is only 5s -- well past due.
    await set_setting(seeded_conn, LAST_SELF_REVIEW_SETTING_KEY, _iso_seconds_ago(60))

    await _maybe_run_scheduled_self_review(seeded_conn, config, llm)

    assert len(llm.calls) == 1
    assert len(await list_pending_proposals(seeded_conn)) == 1
    # Checkpoint must have advanced to (approximately) now, not stayed at
    # the old past timestamp.
    new_checkpoint = await get_setting(seeded_conn, LAST_SELF_REVIEW_SETTING_KEY)
    assert new_checkpoint is not None
    elapsed_since_new_checkpoint = datetime.now(UTC) - datetime.strptime(
        new_checkpoint, "%Y-%m-%dT%H:%M:%S.%fZ"
    ).replace(tzinfo=UTC)
    assert elapsed_since_new_checkpoint < timedelta(seconds=30)


@pytest.mark.asyncio
async def test_scheduled_self_review_advances_checkpoint_even_on_llm_failure(seeded_conn):
    """An unreachable LLM must not cause this to retry every poll tick
    forever -- the checkpoint still advances, so it waits out the next full
    interval like a healthy run would (main.py's docstring rationale)."""
    config = AppConfig(daemon={"self_review_interval_seconds": 5})
    await set_setting(seeded_conn, LAST_SELF_REVIEW_SETTING_KEY, _iso_seconds_ago(60))

    await _maybe_run_scheduled_self_review(seeded_conn, config, RaisingLLMClient())

    assert await list_pending_proposals(seeded_conn) == []
    assert await get_setting(seeded_conn, LAST_SELF_REVIEW_SETTING_KEY) is not None


# --- live smoke test against the real LocalAI/local model server ------------


@pytest.mark.asyncio
async def test_scheduled_self_review_live_against_the_local_model(seeded_conn):
    config = AppConfig(daemon={"self_review_interval_seconds": 1})
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as http_client:
        client = LLMClient(config, http_client)
        try:
            await client.preflight()
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"LocalAI not reachable for the live smoke test: {exc}")

        await _maybe_run_scheduled_self_review(seeded_conn, config, client)
        pending = await list_pending_proposals(seeded_conn)
        print(f"\nlive scheduled self-review pending proposals: {pending}")
        assert isinstance(pending, list)
        assert await get_setting(seeded_conn, LAST_SELF_REVIEW_SETTING_KEY) is not None
