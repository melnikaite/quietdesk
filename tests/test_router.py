"""Tests for the reply/local_query/agent_task router (SPEC.md §5): prefix
override parsing and the LLM-backed decision path, including its
never-fail-silently fallback to agent_task.
"""

from __future__ import annotations

import pytest

from quietdesk.classify.router import apply_prefix_override, route
from quietdesk.config import AppConfig
from quietdesk.models import RouterIntent


def test_prefix_override_forces_local_query():
    intent, text = apply_prefix_override("/g what did Maria say?")
    assert intent == RouterIntent.local_query
    assert text == "what did Maria say?"


def test_prefix_override_forces_reply():
    intent, text = apply_prefix_override("/r tell her I'll check tomorrow")
    assert intent == RouterIntent.reply
    assert text == "tell her I'll check tomorrow"


def test_prefix_override_absent_returns_none_and_original_text():
    intent, text = apply_prefix_override("just a normal message")
    assert intent is None
    assert text == "just a normal message"


def test_prefix_override_does_not_misfire_mid_sentence():
    intent, _text = apply_prefix_override("check the /g flag in the config")
    assert intent is None


def test_prefix_override_bare_prefix_with_no_trailing_text():
    intent, text = apply_prefix_override("/g")
    assert intent == RouterIntent.local_query
    assert text == ""


def test_prefix_override_tolerates_leading_whitespace():
    intent, text = apply_prefix_override("   /r sounds good")
    assert intent == RouterIntent.reply
    assert text == "sounds good"


class _FakeLLMClient:
    def __init__(self, response: str):
        self._response = response
        self.called = False

    async def chat(self, messages, response_schema=None):
        self.called = True
        return self._response


@pytest.mark.asyncio
async def test_route_prefix_override_skips_the_llm_entirely():
    llm = _FakeLLMClient("should never be read")
    decision = await route(llm, AppConfig(), "/g summarize this thread", "some context")
    assert decision.intent == RouterIntent.local_query
    assert llm.called is False


@pytest.mark.asyncio
async def test_route_parses_a_valid_llm_response():
    llm = _FakeLLMClient('{"intent": "reply", "reasoning": "user wants to send a reply"}')
    decision = await route(llm, AppConfig(), "tell him yes", "some context")
    assert decision.intent == RouterIntent.reply


@pytest.mark.asyncio
async def test_route_defaults_to_agent_task_on_unparseable_response():
    llm = _FakeLLMClient("not json at all")
    decision = await route(llm, AppConfig(), "do something", "some context")
    assert decision.intent == RouterIntent.agent_task


@pytest.mark.asyncio
async def test_route_defaults_to_agent_task_on_invalid_intent_value():
    llm = _FakeLLMClient('{"intent": "banana"}')
    decision = await route(llm, AppConfig(), "do something", "some context")
    assert decision.intent == RouterIntent.agent_task


@pytest.mark.asyncio
async def test_route_defaults_to_agent_task_when_llm_raises():
    class _RaisingLLMClient:
        async def chat(self, messages, response_schema=None):
            raise RuntimeError("connection refused")

    decision = await route(_RaisingLLMClient(), AppConfig(), "do something", "some context")
    assert decision.intent == RouterIntent.agent_task
