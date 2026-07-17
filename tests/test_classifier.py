"""Tests for classify_thread's repair loop, title stickiness, and the
few-shot-components query, mocking the LLM client (a live smoke test lives
in test_live_smoke.py).
"""

from __future__ import annotations

import pytest

from quietdesk.classify import classifier as classifier_module
from quietdesk.classify.classifier import (
    classify_thread,
    fetch_few_shot_components,
    resolve_title_update,
)
from quietdesk.config import AppConfig
from quietdesk.models import Category, Classification, Environment
from quietdesk.storage import connect


class _FakeLLMClient:
    def __init__(self, responses: list[str]):
        self._responses = list(responses)
        self.calls: list[list[dict]] = []

    async def chat(self, messages, response_schema=None):
        self.calls.append(messages)
        return self._responses.pop(0)


def _thread_row(**overrides):
    row = {"id": "thread-1", "title": "Some thread", "summary": None, "title_source": "auto"}
    row.update(overrides)
    return row


def _messages():
    return [
        {
            "author": "alice",
            "author_display": "Alice",
            "text": "server down in prod for Acme",
            "ts": "2026-07-17T10:00:00",
        },
        {
            "author": "eugene",
            "author_display": "Eugene",
            "text": "looking now",
            "ts": "2026-07-17T10:05:00",
        },
    ]


VALID_RESPONSE = (
    '{"title": "Acme prod outage", "urgency": 3, "importance": 3, '
    '"environment": "prod", "category": "incident", "clients_affected": ["Acme"]}'
)


@pytest.mark.asyncio
async def test_classify_thread_repairs_invalid_json_then_succeeds():
    llm = _FakeLLMClient(["not valid json at all", VALID_RESPONSE])
    config = AppConfig()

    result = await classify_thread(llm, config, _thread_row(), _messages(), "clients: []", [])

    assert isinstance(result, Classification)
    assert result.title == "Acme prod outage"
    assert result.urgency == 3
    assert result.category == Category.incident
    assert result.clients_affected == ["Acme"]
    assert len(llm.calls) == 2
    # The retry prompt must include the validation-error text (the repair loop's core contract).
    retry_prompt = llm.calls[1][-1]["content"]
    assert "invalid" in retry_prompt.lower()


@pytest.mark.asyncio
async def test_classify_thread_repairs_a_schema_violation_not_just_bad_json():
    # Valid JSON, but urgency is out of range (1-3) — must also trigger the repair loop.
    llm = _FakeLLMClient(
        ['{"title": "x", "urgency": 9, "importance": 2, "environment": "prod", "category": "incident"}', VALID_RESPONSE]
    )
    config = AppConfig()

    result = await classify_thread(llm, config, _thread_row(), _messages(), "clients: []", [])
    assert result.urgency == 3
    assert len(llm.calls) == 2


@pytest.mark.asyncio
async def test_classify_thread_falls_back_to_safe_default_after_exhausting_repairs():
    before = classifier_module.repair_failure_count
    llm = _FakeLLMClient(["nope", "still nope", "nope again"])
    config = AppConfig()  # default repair_attempts=2 -> 1 initial + 2 retries = 3 calls

    result = await classify_thread(llm, config, _thread_row(title="My Thread"), _messages(), "clients: []", [])

    assert result.category == Category.unknown
    assert result.urgency == 2
    assert result.importance == 2
    assert result.environment == Environment.unknown
    assert result.clients_affected == []
    assert result.title == "My Thread"
    assert len(llm.calls) == 3
    assert classifier_module.repair_failure_count == before + 1


@pytest.mark.asyncio
async def test_classify_thread_fallback_title_when_thread_untitled():
    llm = _FakeLLMClient(["nope", "nope", "nope"])
    config = AppConfig()

    result = await classify_thread(llm, config, _thread_row(title=None), _messages(), "clients: []", [])
    assert result.title == "Untitled"


@pytest.mark.asyncio
async def test_classify_thread_appends_few_shot_components_to_prompt():
    llm = _FakeLLMClient([VALID_RESPONSE])
    config = AppConfig()

    await classify_thread(
        llm, config, _thread_row(), _messages(), "clients: []", ["Legal emails from X run hotter than the model default."]
    )

    prompt = llm.calls[0][-1]["content"]
    assert "Legal emails from X run hotter" in prompt


def test_resolve_title_update_applies_when_auto():
    classification = Classification(
        title="New title", urgency=1, importance=1, environment=Environment.demo, category=Category.fyi
    )
    assert resolve_title_update(_thread_row(title_source="auto"), classification) == "New title"


def test_resolve_title_update_is_sticky_when_manual():
    classification = Classification(
        title="New title", urgency=1, importance=1, environment=Environment.demo, category=Category.fyi
    )
    row = _thread_row(title_source="manual", title="Kept by user")
    assert resolve_title_update(row, classification) is None


@pytest.mark.asyncio
async def test_fetch_few_shot_components_filters_by_prompt_name_and_enabled(tmp_path):
    conn = await connect(tmp_path / "test.db")
    await conn.execute(
        "INSERT INTO prompt_components (prompt_name, kind, content, enabled) "
        "VALUES ('classifier', 'few_shot', 'example one', 1)"
    )
    await conn.execute(
        "INSERT INTO prompt_components (prompt_name, kind, content, enabled) "
        "VALUES ('classifier', 'prior', 'a sender prior', 1)"
    )
    await conn.execute(
        "INSERT INTO prompt_components (prompt_name, kind, content, enabled) "
        "VALUES ('classifier', 'few_shot', 'disabled example', 0)"
    )
    await conn.execute(
        "INSERT INTO prompt_components (prompt_name, kind, content, enabled) "
        "VALUES ('router', 'few_shot', 'wrong prompt name', 1)"
    )
    await conn.commit()

    components = await fetch_few_shot_components(conn, "classifier")
    assert components == ["example one", "a sender prior"]

    await conn.close()
