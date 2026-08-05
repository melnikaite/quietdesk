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


# --- vacation mode: resolved_by_other / requires_user_decision (SPEC.md §7.3) --


@pytest.mark.asyncio
async def test_classify_thread_defaults_vacation_fields_when_model_omits_them():
    # VALID_RESPONSE has no resolved_by_other/requires_user_decision keys at
    # all -- must default to the safe False/False, never crash the repair loop.
    llm = _FakeLLMClient([VALID_RESPONSE])
    config = AppConfig()

    result = await classify_thread(llm, config, _thread_row(), _messages(), "clients: []", [])
    assert result.resolved_by_other is False
    assert result.requires_user_decision is False


RESOLVED_BY_OTHER_RESPONSE = (
    '{"title": "x", "urgency": 1, "importance": 1, "environment": "demo", "category": "fyi", '
    '"resolved_by_other": true, "requires_user_decision": false}'
)


@pytest.mark.asyncio
async def test_classify_thread_parses_resolved_by_other_true():
    llm = _FakeLLMClient([RESOLVED_BY_OTHER_RESPONSE])
    config = AppConfig()

    result = await classify_thread(llm, config, _thread_row(), _messages(), "clients: []", [])
    assert result.resolved_by_other is True
    assert result.requires_user_decision is False


REQUIRES_DECISION_RESPONSE = (
    '{"title": "x", "urgency": 2, "importance": 2, "environment": "prod", "category": "question", '
    '"resolved_by_other": true, "requires_user_decision": true}'
)


@pytest.mark.asyncio
async def test_classify_thread_requires_user_decision_true_even_alongside_resolved_by_other():
    # The repair loop/schema layer has no opinion on the override rule
    # (that's main._maybe_auto_close_task's job) -- it just needs to parse
    # both booleans faithfully so that logic has real data to work with.
    llm = _FakeLLMClient([REQUIRES_DECISION_RESPONSE])
    config = AppConfig()

    result = await classify_thread(llm, config, _thread_row(), _messages(), "clients: []", [])
    assert result.resolved_by_other is True
    assert result.requires_user_decision is True


@pytest.mark.asyncio
async def test_classify_thread_repairs_invalid_type_for_requires_user_decision():
    bad_type_response = (
        '{"title": "x", "urgency": 1, "importance": 1, "environment": "demo", "category": "fyi", '
        '"requires_user_decision": 42}'
    )
    llm = _FakeLLMClient([bad_type_response, VALID_RESPONSE])
    config = AppConfig()

    result = await classify_thread(llm, config, _thread_row(), _messages(), "clients: []", [])
    assert len(llm.calls) == 2
    assert result.requires_user_decision is False  # from VALID_RESPONSE, which omits it


@pytest.mark.asyncio
async def test_classify_thread_fallback_never_auto_closeable():
    # The safe fallback (repair loop exhausted) must never itself carry a
    # resolved_by_other=true signal -- a fallback classification must never
    # be able to trigger vacation-mode auto-close.
    llm = _FakeLLMClient(["nope", "nope", "nope"])
    config = AppConfig()

    result = await classify_thread(llm, config, _thread_row(), _messages(), "clients: []", [])
    assert result.resolved_by_other is False
    assert result.requires_user_decision is False


def test_build_addressing_context_lists_direct_mentions_and_recent_authorship():
    from quietdesk.classify.prompts import _build_addressing_context

    messages = [
        {"author": "alice", "author_display": "Alice", "text": "hi", "ts": "t1", "mentions_me": "none", "from_me": False},
        {
            "author": "bob",
            "author_display": "Bob",
            "text": "@eugene can you confirm?",
            "ts": "t2",
            "mentions_me": "direct",
            "from_me": False,
        },
        {"author": "eugene", "author_display": "Eugene", "text": "sure", "ts": "t3", "mentions_me": None, "from_me": True},
    ]

    block = _build_addressing_context(messages)
    assert "Bob directly addressed you" in block
    assert "Eugene (you)" in block
    assert "Alice (someone else, not you)" in block


@pytest.mark.asyncio
async def test_build_addressing_context_normalizes_sqlite_integer_from_me(db):
    """Regression test: `messages.from_me` is a SQLite INTEGER column (0/1),
    not a Python bool -- a real `aiosqlite.Row` fetched from the DB (as
    `_classify_and_link_task` does) returns `1`/`0`, and `1 is True` is
    `False` in Python. Comparing by identity instead of normalizing through
    `bool()` first would silently render every DB-sourced message's
    authorship as "unknown", defeating the whole addressing-context signal
    in production even though a plain-dict unit test with real booleans
    would never catch it."""
    from datetime import UTC, datetime

    from quietdesk.classify.prompts import _build_addressing_context
    from quietdesk.models import IncomingMessage, MentionKind
    from quietdesk.storage import ensure_thread, ingest_message

    thread_id = "addr-ctx-thread"
    await ensure_thread(db, thread_id, "slack:enneo", "th-1")
    await ingest_message(
        db,
        IncomingMessage(
            source="slack:enneo",
            external_id="ext-1",
            thread_key="th-1",
            author="eugene",
            author_display="Eugene",
            text="sure",
            ts=datetime.now(UTC),
            from_me=True,
            mentions_me=MentionKind.none,
        ),
        thread_id,
    )
    await db.commit()

    rows = await (await db.execute("SELECT * FROM messages WHERE thread_id = ?", (thread_id,))).fetchall()

    assert rows[0]["from_me"] == 1  # confirms the fixture actually exercises the int-not-bool shape
    block = _build_addressing_context(rows)
    assert "Eugene (you)" in block
    assert "unknown -- authorship" not in block


def test_build_addressing_context_stays_neutral_when_signals_unknown():
    from quietdesk.classify.prompts import _build_addressing_context

    # No mentions_me/from_me at all -- must not fabricate a claim either way.
    block = _build_addressing_context(_messages())
    assert "none known" in block
    assert "authorship not computed" in block


def _direct_mention_messages(count: int) -> list[dict]:
    return [
        {
            "author": f"user{i}",
            "author_display": f"User{i}",
            "text": "hi",
            "ts": f"t{i}",
            "mentions_me": "direct",
            "from_me": False,
        }
        for i in range(count)
    ]


def test_build_addressing_context_caps_direct_mentions_and_reports_omitted_count():
    from quietdesk.classify.prompts import _DIRECT_MENTION_CAP, _build_addressing_context

    total = _DIRECT_MENTION_CAP + 5
    block = _build_addressing_context(_direct_mention_messages(total))

    # only the most recent _DIRECT_MENTION_CAP mentions are listed verbatim.
    # NB: block.count("directly addressed you") would be off by one -- the
    # block's header line ("Messages that directly addressed you (@mention,
    # or a 1:1 DM/email):") itself contains this substring, so a naive count
    # always overcounts by 1. Count only the actual list-item lines instead.
    item_lines = [line for line in block.split("\n") if line.startswith("- [") and "directly addressed you" in line]
    assert len(item_lines) == _DIRECT_MENTION_CAP
    assert "User0 directly addressed you" not in block
    assert f"User{total - 1} directly addressed you" in block
    assert "5 earlier direct mention(s) omitted for length" in block


def test_build_addressing_context_keeps_everything_under_the_cap():
    from quietdesk.classify.prompts import _DIRECT_MENTION_CAP, _build_addressing_context

    block = _build_addressing_context(_direct_mention_messages(_DIRECT_MENTION_CAP))

    # See the comment in the test above: block.count(...) would double-count
    # the header line, so we count only the actual "- [" list-item lines.
    item_lines = [line for line in block.split("\n") if line.startswith("- [") and "directly addressed you" in line]
    assert len(item_lines) == _DIRECT_MENTION_CAP
    assert "User0 directly addressed you" in block
    assert f"User{_DIRECT_MENTION_CAP - 1} directly addressed you" in block
    assert "omitted for length" not in block


def test_classification_instructions_require_matching_thread_language():
    from quietdesk.classify.prompts import _CLASSIFICATION_INSTRUCTIONS

    # The rule itself must survive a future edit -- these phrases are what
    # actually enforces "don't translate the title into English".
    assert "same language" in _CLASSIFICATION_INSTRUCTIONS.lower()
    assert "never translate" in _CLASSIFICATION_INSTRUCTIONS.lower()
    assert "english" in _CLASSIFICATION_INSTRUCTIONS.lower()
    # The concrete Russian and German examples that make the rule stick
    # (prose alone has been measured to fail this instruction shape).
    assert "Сервер упал" in _CLASSIFICATION_INSTRUCTIONS
    assert "abgestürzt" in _CLASSIFICATION_INSTRUCTIONS


def test_summary_instructions_require_matching_thread_language():
    from quietdesk.classify.prompts import _SUMMARY_INSTRUCTIONS

    assert "same language" in _SUMMARY_INSTRUCTIONS.lower()
    assert "never translate" in _SUMMARY_INSTRUCTIONS.lower()
    assert "english" in _SUMMARY_INSTRUCTIONS.lower()
    assert "Встреча перенесена" in _SUMMARY_INSTRUCTIONS
    assert "Freitag verschoben" in _SUMMARY_INSTRUCTIONS


@pytest.mark.asyncio
async def test_classify_thread_prompt_includes_addressing_context_grounded_in_real_signals():
    llm = _FakeLLMClient([VALID_RESPONSE])
    config = AppConfig()
    messages = _messages()
    messages[0]["mentions_me"] = "direct"
    messages[-1]["from_me"] = True

    await classify_thread(llm, config, _thread_row(), messages, "clients: []", [])

    prompt = llm.calls[0][-1]["content"]
    assert "Addressing/authorship signals" in prompt
    assert "Alice directly addressed you" in prompt
    assert "Eugene (you)" in prompt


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
