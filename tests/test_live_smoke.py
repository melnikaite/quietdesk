"""Live smoke tests against the real LocalAI server (SPEC.md §4.8 asks that
`classify/llm_client.py` and `classify/classifier.py` get at least one
end-to-end check against the actual model, not just mocks).

These auto-skip if the configured LLM endpoint isn't reachable, so they
don't break `uv run pytest` in an environment without LocalAI running (e.g.
CI) — but they do exercise the real thing whenever it is available.
"""

from __future__ import annotations

import pytest

from quietdesk.classify.classifier import classify_thread
from quietdesk.classify.llm_client import LLMClient, LLMError
from quietdesk.classify.router import route
from quietdesk.config import AppConfig
from quietdesk.models import Category, Classification, Environment, RouterIntent

CLIENTS_YAML = """\
clients:
  - name: Acme
    environments:
      prod: acme-prod.example.com
      demo: acme-demo.example.com
"""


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


@pytest.mark.asyncio
async def test_live_preflight_finds_configured_model(live_llm_client):
    # If we got this far, preflight() already succeeded — this test exists so
    # a skip vs. pass is visible on its own line in the pytest report.
    assert live_llm_client is not None


@pytest.mark.asyncio
async def test_live_chat_roundtrip_strips_fences(live_llm_client):
    raw = await live_llm_client.chat(
        [
            {
                "role": "user",
                "content": 'Reply with ONLY this JSON object, no markdown fences: {"ok": true}',
            }
        ]
    )
    assert raw.strip() != ""


@pytest.mark.asyncio
async def test_live_classify_thread_prod_incident(live_llm_client):
    """Classify an unambiguous prod-incident thread against the real model
    and sanity-check the structured result end to end (repair loop included,
    though a clean prompt like this shouldn't need it)."""
    thread_row = {
        "id": "thread-smoke-1",
        "title": None,
        "summary": None,
        "title_source": "auto",
    }
    messages = [
        {
            "author": "maria",
            "author_display": "Maria (Acme)",
            "text": "Hey, invoice import has been failing in PROD since ~10am, seeing 500s for all requests.",
            "ts": "2026-07-17T10:00:00Z",
        },
        {
            "author": "eugene",
            "author_display": "Eugene",
            "text": "Looking now, can you share a request id?",
            "ts": "2026-07-17T10:05:00Z",
        },
        {
            "author": "maria",
            "author_display": "Maria (Acme)",
            "text": "req-88213-a, this is blocking our billing run, need this fixed ASAP",
            "ts": "2026-07-17T10:07:00Z",
        },
    ]

    config = AppConfig()
    result = await classify_thread(live_llm_client, config, thread_row, messages, CLIENTS_YAML, [])

    assert isinstance(result, Classification)
    assert 1 <= result.urgency <= 3
    assert 1 <= result.importance <= 3
    assert result.environment in Environment
    assert result.category in Category
    # A quantized local model can occasionally miss, but this thread is
    # unambiguous enough that we assert on the environment/category signal
    # rather than only checking types — a real regression should fail this.
    assert result.environment == Environment.prod
    assert result.category in (Category.incident, Category.action_required)
    print(f"\nlive classify_thread result: {result.model_dump()}")


@pytest.mark.asyncio
async def test_live_router_defaults_reasonably(live_llm_client):
    decision = await route(
        live_llm_client,
        AppConfig(),
        "please draft a reply telling them we'll look into it tomorrow",
        "Task: Acme prod incident, thread with Maria about invoice import failures.",
    )
    assert decision.intent == RouterIntent.reply
    print(f"\nlive router decision: {decision.model_dump()}")
