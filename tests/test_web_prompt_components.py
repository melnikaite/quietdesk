"""Tests for the Prompt inspector endpoints (SPEC.md §6):
GET/PATCH/DELETE /api/prompt_components, POST /api/prompt_components,
GET /api/prompt_components/preview, POST /api/prompt_components/replay.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from quietdesk.classify.llm_client import LLMClient
from quietdesk.config import AppConfig
from quietdesk.web.app import create_app
from scripts.generate_fixtures import main as generate_fixtures_main


class FakeLLMClient:
    """Returns a canned Classification JSON for every classify_thread call."""

    def __init__(self, response: str | None = None):
        self._response = response or json.dumps(
            {
                "title": "fake title",
                "urgency": 2,
                "importance": 2,
                "clients_affected": [],
                "environment": "unknown",
                "category": "fyi",
            }
        )
        self.calls: list[list[dict]] = []

    async def chat(self, messages, response_schema=None) -> str:
        self.calls.append(messages)
        return self._response


@pytest.fixture()
def make_client(tmp_path: Path):
    import asyncio

    opened: list[TestClient] = []

    def _factory(llm_client=None) -> TestClient:
        db_path = tmp_path / f"test-{len(opened)}.db"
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


# --- CRUD ---------------------------------------------------------------


def test_get_prompt_components_lists_fixture_rows(make_client):
    client = make_client()
    resp = client.get("/api/prompt_components")
    assert resp.status_code == 200
    rows = resp.json()
    # the fixture generator seeds 2 prompt_components rows (a 'base' and a
    # 'few_shot' example tied to a correction).
    assert len(rows) == 2
    assert all(row["prompt_name"] == "classifier" for row in rows)
    kinds = {row["kind"] for row in rows}
    assert kinds == {"base", "few_shot"}


def test_get_prompt_components_filters_by_prompt_name(make_client):
    client = make_client()
    resp = client.get("/api/prompt_components", params={"prompt_name": "router"})
    assert resp.status_code == 200
    assert resp.json() == []


def test_post_prompt_component_creates_enabled_row(make_client):
    client = make_client()
    resp = client.post(
        "/api/prompt_components",
        json={"prompt_name": "classifier", "kind": "prior", "content": "Acme is always prod."},
    )
    assert resp.status_code == 200
    new_id = resp.json()["id"]

    rows = client.get("/api/prompt_components").json()
    created = next(r for r in rows if r["id"] == new_id)
    assert created["enabled"] is True
    assert created["content"] == "Acme is always prod."
    assert created["source_correction_id"] is None


def test_patch_prompt_component_toggles_enabled(make_client):
    client = make_client()
    rows = client.get("/api/prompt_components").json()
    component_id = rows[0]["id"]

    resp = client.patch(f"/api/prompt_components/{component_id}", json={"enabled": False})
    assert resp.status_code == 200
    assert resp.json()["enabled"] is False

    rows_after = client.get("/api/prompt_components").json()
    assert next(r for r in rows_after if r["id"] == component_id)["enabled"] is False


def test_patch_prompt_component_404s_for_unknown_id(make_client):
    client = make_client()
    resp = client.patch("/api/prompt_components/999999", json={"enabled": False})
    assert resp.status_code == 404


def test_delete_prompt_component_removes_it(make_client):
    client = make_client()
    rows = client.get("/api/prompt_components").json()
    component_id = rows[0]["id"]

    resp = client.delete(f"/api/prompt_components/{component_id}")
    assert resp.status_code == 200

    rows_after = client.get("/api/prompt_components").json()
    assert all(r["id"] != component_id for r in rows_after)


def test_delete_prompt_component_404s_for_unknown_id(make_client):
    client = make_client()
    resp = client.delete("/api/prompt_components/999999")
    assert resp.status_code == 404


# --- preview --------------------------------------------------------------


def test_preview_assembles_a_live_prompt_including_few_shot(make_client):
    client = make_client()
    resp = client.get("/api/prompt_components/preview", params={"prompt_name": "classifier"})
    assert resp.status_code == 200
    text = resp.json()["prompt_text"]
    assert "--- Thread ---" in text
    # the fixture's enabled few_shot component should be appended verbatim.
    assert "Legal/contract emails" in text
    assert "Learned corrections" in text


def test_preview_disables_appending_when_component_toggled_off(make_client):
    client = make_client()
    rows = client.get("/api/prompt_components").json()
    few_shot = next(r for r in rows if r["kind"] == "few_shot")
    client.patch(f"/api/prompt_components/{few_shot['id']}", json={"enabled": False})

    resp = client.get("/api/prompt_components/preview", params={"prompt_name": "classifier"})
    text = resp.json()["prompt_text"]
    assert "Legal/contract emails" not in text


def test_preview_is_honest_for_unsupported_prompt_name(make_client):
    client = make_client()
    resp = client.get("/api/prompt_components/preview", params={"prompt_name": "router"})
    assert resp.status_code == 200
    assert "not implemented" in resp.json()["prompt_text"]


# --- replay -----------------------------------------------------------------


def test_replay_without_llm_client_is_an_honest_501(make_client):
    client = make_client(llm_client=None)
    resp = client.post("/api/prompt_components/replay", json={})
    assert resp.status_code == 501


def test_replay_defaults_to_last_20_threads_and_reports_no_change(make_client):
    fake = FakeLLMClient()
    client = make_client(llm_client=fake)

    resp = client.post("/api/prompt_components/replay", json={})
    assert resp.status_code == 200
    results = resp.json()
    assert len(results) >= 1  # fixture seeds 5 threads
    for r in results:
        assert r["before"] == r["after"]
        assert r["changed"] is False
    # two classify_thread calls (before/after) per thread since the
    # component set didn't actually change.
    assert len(fake.calls) == len(results) * 2


def test_replay_with_explicit_thread_ids_and_disabled_components_can_show_a_diff(make_client):
    responses = iter(
        [
            json.dumps(
                {
                    "title": "before",
                    "urgency": 3,
                    "importance": 3,
                    "clients_affected": ["Acme"],
                    "environment": "prod",
                    "category": "incident",
                }
            ),
            json.dumps(
                {
                    "title": "after",
                    "urgency": 1,
                    "importance": 1,
                    "clients_affected": [],
                    "environment": "unknown",
                    "category": "fyi",
                }
            ),
        ]
    )

    class SequencedLLMClient:
        async def chat(self, messages, response_schema=None):
            return next(responses)

    client = make_client(llm_client=SequencedLLMClient())
    rows = client.get("/api/prompt_components").json()
    few_shot = next(r for r in rows if r["kind"] == "few_shot")

    task = client.get("/api/tasks").json()[0]
    detail = client.get(f"/api/tasks/{task['id']}").json()
    thread_id = detail["threads"][0]["id"]

    resp = client.post(
        "/api/prompt_components/replay",
        json={
            "prompt_name": "classifier",
            "thread_ids": [thread_id],
            "disabled_component_ids": [few_shot["id"]],
        },
    )
    assert resp.status_code == 200
    results = resp.json()
    assert len(results) == 1
    assert results[0]["thread_id"] == thread_id
    assert results[0]["changed"] is True
    assert results[0]["before"]["title"] == "before"
    assert results[0]["after"]["title"] == "after"


def test_replay_skips_unknown_thread_ids(make_client):
    client = make_client(llm_client=FakeLLMClient())
    resp = client.post(
        "/api/prompt_components/replay",
        json={"thread_ids": ["does-not-exist"]},
    )
    assert resp.status_code == 200
    assert resp.json() == []


# --- live smoke test against the real LocalAI/local model server ------------


def test_preview_and_replay_live_against_the_local_model(tmp_path):
    """SPEC.md §6 asks for at least one live check of the replay path (not
    just mocks). This replays against a small handful (2) of the fixture's
    threads -- not the full 20 -- to keep wall-clock cost reasonable; the
    actual timing observed is reported in the synthesis notes.

    Deliberately synchronous (not `async def`): starlette's `TestClient`
    drives the ASGI app from its own background event loop, so an
    `LLMClient`'s `httpx.AsyncClient` must never be exercised from a
    *different* event loop (e.g. a pytest-asyncio loop) first -- that binds
    internal anyio locks to the wrong loop and blows up on the second use.
    The reachability probe below therefore uses plain sync `httpx`, and the
    real `LLMClient` passed to `create_app` is never touched until it's
    used from inside the `TestClient` context.
    """
    import asyncio

    import httpx as sync_httpx

    config = AppConfig()
    try:
        resp = sync_httpx.get(f"{config.llm.base_url}/models", timeout=5.0)
        resp.raise_for_status()
        model_ids = {m.get("id") for m in resp.json().get("data", [])}
        if config.llm.model not in model_ids:
            pytest.skip(f"LocalAI reachable but model {config.llm.model!r} not loaded")
    except sync_httpx.HTTPError as exc:
        pytest.skip(f"LocalAI not reachable for the live smoke test: {exc}")

    db_path = tmp_path / "live.db"
    asyncio.run(generate_fixtures_main(db_path, reset=True))
    config = AppConfig(data_dir=tmp_path)
    llm_client = LLMClient(config)

    app = create_app(config, db_path, llm_client=llm_client)
    with TestClient(app) as client:
        preview_resp = client.get(
            "/api/prompt_components/preview", params={"prompt_name": "classifier"}
        )
        assert preview_resp.status_code == 200
        assert "--- Thread ---" in preview_resp.json()["prompt_text"]

        detail_rows = client.get("/api/tasks").json()
        thread_ids = []
        for task in detail_rows[:2]:
            detail = client.get(f"/api/tasks/{task['id']}").json()
            thread_ids.append(detail["threads"][0]["id"])

        start = time.monotonic()
        replay_resp = client.post(
            "/api/prompt_components/replay",
            json={"prompt_name": "classifier", "thread_ids": thread_ids},
        )
        elapsed = time.monotonic() - start
        print(f"\nlive replay over {len(thread_ids)} threads took {elapsed:.1f}s")

        assert replay_resp.status_code == 200
        results = replay_resp.json()
        assert len(results) == len(thread_ids)
        for r in results:
            assert set(r["before"].keys()) >= {
                "title",
                "urgency",
                "importance",
                "environment",
                "category",
            }
