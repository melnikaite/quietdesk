"""Tests for cross-channel correlation (SPEC.md §4.9): external-ref
extraction (pure regex) and self-thread-link resolution (inverts the exact
deep-link formats collectors/slack.py and collectors/telegram.py produce)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from quietdesk.models import IncomingMessage
from quietdesk.storage import ensure_thread, ingest_message
from quietdesk.tasks.refs import extract_external_refs, record_thread_refs, resolve_self_links

# --- extract_external_refs ---------------------------------------------------


def test_github_pr_link_is_extracted():
    text = "Can you review https://github.com/enneo/assistant/pull/123 today?"
    assert extract_external_refs(text) == [("github_pr", "github:enneo/assistant/pull/123")]


def test_github_issue_link_is_extracted():
    text = "See https://github.com/enneo/assistant/issues/45"
    assert extract_external_refs(text) == [("github_issue", "github:enneo/assistant/issues/45")]


def test_github_pr_link_survives_trailing_fragment_and_query():
    text = "https://github.com/enneo/assistant/pull/123#discussion_r456 and https://github.com/enneo/assistant/pull/999?tab=files"
    refs = extract_external_refs(text)
    assert ("github_pr", "github:enneo/assistant/pull/123") in refs
    assert ("github_pr", "github:enneo/assistant/pull/999") in refs


def test_gitlab_mr_with_subgroup_path_is_extracted():
    text = "MR: https://gitlab.com/group/subgroup/repo/-/merge_requests/7"
    assert extract_external_refs(text) == [
        ("gitlab_mr", "gitlab:group/subgroup/repo/merge_requests/7")
    ]


def test_jira_ticket_key_in_prose_is_extracted():
    text = "Blocked on ABC-123 until legal signs off"
    assert extract_external_refs(text) == [("jira_ticket", "jira:ABC-123")]


def test_zoom_link_is_extracted():
    text = "join us: https://zoom.us/j/1234567890"
    assert extract_external_refs(text) == [("zoom_meeting", "zoom:1234567890")]


def test_google_meet_link_is_extracted_and_lowercased():
    text = "https://meet.google.com/ABC-DEFG-HIJ"
    assert extract_external_refs(text) == [("google_meet", "meet:abc-defg-hij")]


def test_plain_text_with_no_refs_returns_empty_list():
    assert extract_external_refs("just a normal message, nothing to see here") == []


def test_duplicate_refs_in_the_same_text_are_deduplicated():
    text = "see ABC-123, also ABC-123 again"
    assert extract_external_refs(text) == [("jira_ticket", "jira:ABC-123")]


# --- resolve_self_links -------------------------------------------------------


async def _seed_slack_message(conn, *, channel: str, ts: str, thread_id: str) -> None:
    await ensure_thread(conn, thread_id, "slack:enneo", f"{channel}:{ts}")
    msg = IncomingMessage(
        source="slack:enneo",
        external_id=f"{channel}:{ts}",
        thread_key=f"{channel}:{ts}",
        author="u1",
        text="root message",
        ts=datetime.now(UTC),
    )
    await ingest_message(conn, msg, thread_id)


async def _seed_telegram_message(conn, *, dialog_id: int, message_id: int, thread_id: str) -> None:
    await ensure_thread(conn, thread_id, "telegram:personal", str(dialog_id))
    msg = IncomingMessage(
        source="telegram:personal",
        external_id=f"{dialog_id}:{message_id}",
        thread_key=str(dialog_id),
        author="u1",
        text="root message",
        ts=datetime.now(UTC),
    )
    await ingest_message(conn, msg, thread_id)


@pytest.mark.asyncio
async def test_resolve_slack_permalink_to_ingested_thread(db):
    # The `db` fixture (generate_fixtures.py) already seeds 'slack:enneo'.
    await _seed_slack_message(db, channel="C0ACME", ts="1700000000.000100", thread_id="thread-ref-slack")

    text = "can you reply here? https://myteam.slack.com/archives/C0ACME/p1700000000000100"
    resolved = await resolve_self_links(db, text)

    assert resolved == ["thread-ref-slack"]


@pytest.mark.asyncio
async def test_resolve_telegram_deeplink_to_ingested_thread(db):
    # The `db` fixture (generate_fixtures.py) already seeds 'telegram:personal'.
    await _seed_telegram_message(db, dialog_id=-1001234567890, message_id=42, thread_id="thread-ref-tg")

    text = "see https://t.me/c/1234567890/42 please respond"
    resolved = await resolve_self_links(db, text)

    assert resolved == ["thread-ref-tg"]


@pytest.mark.asyncio
async def test_permalink_to_unknown_message_resolves_to_nothing(db):
    text = "https://myteam.slack.com/archives/CDEADBEEF/p9999999999999999"
    assert await resolve_self_links(db, text) == []


# --- record_thread_refs -------------------------------------------------------


@pytest.mark.asyncio
async def test_record_thread_refs_writes_external_ref_rows(db):
    await ensure_thread(db, "thread-x", "slack:enneo", "Cx:1")
    await db.commit()

    await record_thread_refs(db, "thread-x", "please review https://github.com/enneo/assistant/pull/1")

    rows = await (await db.execute("SELECT ref_type, ref_value FROM thread_refs WHERE thread_id = 'thread-x'")).fetchall()
    assert [dict(r) for r in rows] == [{"ref_type": "github_pr", "ref_value": "github:enneo/assistant/pull/1"}]


@pytest.mark.asyncio
async def test_record_thread_refs_is_idempotent(db):
    await ensure_thread(db, "thread-y", "slack:enneo", "Cy:1")
    await db.commit()

    text = "ABC-123 needs a look"
    await record_thread_refs(db, "thread-y", text)
    await record_thread_refs(db, "thread-y", text)  # simulate a re-poll re-processing the same message

    rows = await (await db.execute("SELECT COUNT(*) AS n FROM thread_refs WHERE thread_id = 'thread-y'")).fetchone()
    assert rows["n"] == 1


@pytest.mark.asyncio
async def test_record_thread_refs_records_self_thread_link_but_not_self_loop(db):
    await _seed_slack_message(db, channel="C0ACME", ts="1700000000.000100", thread_id="thread-target")
    await ensure_thread(db, "thread-dm", "slack:enneo", "DM1:1")
    await db.commit()

    # A DM linking to the *other* thread -> records a self_thread_link row.
    await record_thread_refs(
        db, "thread-dm", "please reply here https://myteam.slack.com/archives/C0ACME/p1700000000000100"
    )
    rows = await (await db.execute("SELECT ref_type, ref_value FROM thread_refs WHERE thread_id = 'thread-dm'")).fetchall()
    assert [dict(r) for r in rows] == [{"ref_type": "self_thread_link", "ref_value": "thread-target"}]

    # A message in thread-target linking to *itself* -> no row (would be a no-op self-loop).
    await record_thread_refs(
        db, "thread-target", "as I said above https://myteam.slack.com/archives/C0ACME/p1700000000000100"
    )
    rows2 = await (
        await db.execute(
            "SELECT * FROM thread_refs WHERE thread_id = 'thread-target' AND ref_type = 'self_thread_link'"
        )
    ).fetchall()
    assert rows2 == []
