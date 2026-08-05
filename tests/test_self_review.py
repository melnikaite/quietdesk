"""Tests for `classify.self_review.review_corrections` (SPEC.md §6 v2:
"a final agent that proposes prompt changes" -- proposes only, never
applies) and its `GET /api/self_review` / `POST /api/prompt_components`
approval-path wiring in web/app.py.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from quietdesk.classify.llm_client import LLMClient
from quietdesk.classify.self_review import review_corrections
from quietdesk.config import AppConfig
from quietdesk.storage import connect
from quietdesk.web.app import create_app
from scripts.generate_fixtures import main as generate_fixtures_main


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


@pytest.mark.asyncio
async def test_review_corrections_returns_no_proposals_with_no_corrections(tmp_path):
    db_path = tmp_path / "test.db"
    conn = await connect(db_path)
    proposals = await review_corrections(FakeLLMClient(PROPOSAL_JSON), AppConfig(), conn)
    await conn.close()
    assert proposals == []


@pytest.mark.asyncio
async def test_review_corrections_returns_proposals_from_seeded_fixture(tmp_path):
    """The fixture generator seeds a 'priority' correction -- review_corrections
    should find it and pass it to the (fake) model, which proposes based on it."""
    db_path = tmp_path / "test.db"
    await generate_fixtures_main(db_path, reset=True)
    conn = await connect(db_path)

    llm = FakeLLMClient(PROPOSAL_JSON)
    proposals = await review_corrections(llm, AppConfig(), conn)
    await conn.close()

    assert len(proposals) == 1
    assert proposals[0]["prompt_name"] == "classifier"
    assert proposals[0]["kind"] == "few_shot"
    assert "Acme" in proposals[0]["content"]
    # the prompt sent to the model must actually include the correction data.
    sent_prompt = llm.calls[0][0]["content"]
    assert "priority" in sent_prompt


@pytest.mark.asyncio
async def test_review_corrections_never_raises_on_unreachable_llm(tmp_path):
    db_path = tmp_path / "test.db"
    await generate_fixtures_main(db_path, reset=True)
    conn = await connect(db_path)
    proposals = await review_corrections(RaisingLLMClient(), AppConfig(), conn)
    await conn.close()
    assert proposals == []


@pytest.mark.asyncio
async def test_review_corrections_returns_empty_on_invalid_json(tmp_path):
    db_path = tmp_path / "test.db"
    await generate_fixtures_main(db_path, reset=True)
    conn = await connect(db_path)
    proposals = await review_corrections(FakeLLMClient("not json"), AppConfig(), conn)
    await conn.close()
    assert proposals == []


@pytest.mark.asyncio
async def test_review_corrections_never_applies_anything_itself(tmp_path):
    """The whole point of self-review: it must never insert into
    prompt_components on its own -- only return proposals for a human to
    approve via POST /api/prompt_components."""
    db_path = tmp_path / "test.db"
    await generate_fixtures_main(db_path, reset=True)
    conn = await connect(db_path)

    before_count = (
        await (await conn.execute("SELECT COUNT(*) FROM prompt_components")).fetchone()
    )[0]
    await review_corrections(FakeLLMClient(PROPOSAL_JSON), AppConfig(), conn)
    after_count = (
        await (await conn.execute("SELECT COUNT(*) FROM prompt_components")).fetchone()
    )[0]
    await conn.close()
    assert after_count == before_count


# --- web wiring: GET /api/self_review + POST /api/prompt_components ---------


@pytest.fixture()
def make_client(tmp_path: Path):
    opened: list[TestClient] = []

    def _factory(llm_client=None) -> TestClient:
        db_path = tmp_path / f"test-{len(opened)}.db"
        import asyncio

        asyncio.run(generate_fixtures_main(db_path, reset=True))
        config = AppConfig(data_dir=tmp_path)
        app = create_app(config, db_path, llm_client=llm_client)
        c = TestClient(app)
        c.__enter__()
        c.db_path = db_path
        opened.append(c)
        return c

    yield _factory
    for c in opened:
        c.__exit__(None, None, None)


def test_get_self_review_without_llm_client_is_an_honest_501(make_client):
    client = make_client(llm_client=None)
    resp = client.get("/api/self_review")
    assert resp.status_code == 501


def test_get_self_review_returns_proposals(make_client):
    client = make_client(llm_client=FakeLLMClient(PROPOSAL_JSON))
    resp = client.get("/api/self_review")
    assert resp.status_code == 200
    proposals = resp.json()
    assert len(proposals) == 1
    assert proposals[0]["content"] == "Acme threads are consistently raised to urgency=3."


def test_approving_a_proposal_via_post_prompt_components(make_client):
    """The end-to-end approval flow: GET /api/self_review then POST the
    accepted proposal to /api/prompt_components (SPEC.md §6)."""
    client = make_client(llm_client=FakeLLMClient(PROPOSAL_JSON))
    proposals = client.get("/api/self_review").json()
    proposal = proposals[0]

    resp = client.post(
        "/api/prompt_components",
        json={
            "prompt_name": proposal["prompt_name"],
            "kind": proposal["kind"],
            "content": proposal["content"],
        },
    )
    assert resp.status_code == 200
    new_id = resp.json()["id"]

    rows = client.get("/api/prompt_components").json()
    created = next(r for r in rows if r["id"] == new_id)
    assert created["enabled"] is True
    assert created["content"] == proposal["content"]


# --- live smoke test against the real LocalAI/local model server ------------


@pytest.mark.asyncio
async def test_review_corrections_live_against_the_local_model(tmp_path):
    config = AppConfig()
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as http_client:
        client = LLMClient(config, http_client)
        try:
            await client.preflight()
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"LocalAI not reachable for the live smoke test: {exc}")

        db_path = tmp_path / "live.db"
        await generate_fixtures_main(db_path, reset=True)
        conn = await connect(db_path)
        proposals = await review_corrections(client, config, conn)
        await conn.close()
        print(f"\nlive review_corrections proposals: {proposals}")
        # The fixture seeds exactly one 'priority' correction -- not enough
        # for a genuine multi-instance pattern, so a well-behaved model
        # should propose nothing; this asserts the call completes and
        # returns a well-typed list either way (never raises), without
        # over-asserting on a quantized model's judgment call.
        assert isinstance(proposals, list)
        for p in proposals:
            assert "prompt_name" in p and "content" in p
