"""Unit tests for SlackCollector (mocked slack_sdk.WebClient — no live Slack
API is used or required)."""

from __future__ import annotations

import pytest

from quietdesk.collectors.base import CredentialError
from quietdesk.collectors.slack import SlackCollector
from quietdesk.models import ReactionSupport


class FakeSlackClient:
    """Stands in for slack_sdk.WebClient: same method names/kwargs, plain
    dict responses instead of SlackResponse objects (SlackResponse also
    supports .get(), so the collector code doesn't need to know the
    difference)."""

    def __init__(self, history=None, replies=None, permalinks=None):
        self.history = history or {}
        self.replies = replies or {}
        self.permalinks = permalinks or {}
        self.calls: list[tuple] = []

    def conversations_history(self, *, channel, oldest=None, cursor=None, limit=None):
        self.calls.append(("history", channel, oldest))
        return {"messages": self.history.get(channel, [])}

    def conversations_replies(self, *, channel, ts, oldest=None, cursor=None, limit=None):
        self.calls.append(("replies", channel, ts))
        return {"messages": self.replies.get((channel, ts), [])}

    def chat_getPermalink(self, *, channel, message_ts):
        return {"permalink": self.permalinks.get((channel, message_ts), "https://slack.example/p")}


def make_msg(ts, text="hi", user="U1", thread_ts=None, reply_count=0, reactions=None, files=None, edited_ts=None):
    m = {"ts": ts, "text": text, "user": user, "type": "message"}
    if thread_ts:
        m["thread_ts"] = thread_ts
    if reply_count:
        m["reply_count"] = reply_count
    if reactions:
        m["reactions"] = reactions
    if files:
        m["files"] = files
    if edited_ts:
        m["edited"] = {"ts": edited_ts, "user": user}
    return m


@pytest.mark.asyncio
async def test_missing_token_raises_credential_error():
    with pytest.raises(CredentialError):
        SlackCollector(token="", channel_ids=["C1"], client=FakeSlackClient())


@pytest.mark.asyncio
async def test_missing_channels_raises_credential_error():
    with pytest.raises(CredentialError):
        SlackCollector(token="xoxp-test", channel_ids=[], client=FakeSlackClient())


@pytest.mark.asyncio
async def test_manifest_matches_spec():
    collector = SlackCollector(token="xoxp-test", channel_ids=["C1"], client=FakeSlackClient())
    assert collector.manifest.reactions == ReactionSupport.any
    assert collector.manifest.voice_attachments is True
    assert collector.source_id == "slack"


@pytest.mark.asyncio
async def test_plain_unthreaded_message_mapping():
    client = FakeSlackClient(history={"C1": [make_msg("1700000000.000100")]})
    collector = SlackCollector(token="xoxp-test", channel_ids=["C1"], client=client)

    messages = await collector.poll()

    assert len(messages) == 1
    msg = messages[0]
    assert msg.source == "slack"
    assert msg.external_id == "C1:1700000000.000100"
    assert msg.thread_key.startswith("C1:seg:")
    assert msg.thread_key == f"C1:seg:{msg.ts.isoformat()}"
    assert msg.author == "U1"
    assert msg.text == "hi"
    assert msg.deep_link == "https://slack.example/p"
    assert msg.reply_to_external_id is None


@pytest.mark.asyncio
async def test_thread_root_and_reply_are_fetched_and_mapped():
    root = make_msg("1700000000.000001", text="root", thread_ts="1700000000.000001", reply_count=1)
    reply = make_msg("1700000001.000002", text="reply", thread_ts="1700000000.000001")
    client = FakeSlackClient(
        history={"C1": [root]},
        replies={("C1", "1700000000.000001"): [root, reply]},
    )
    collector = SlackCollector(token="xoxp-test", channel_ids=["C1"], client=client)

    messages = await collector.poll()

    by_ts = {m.external_id: m for m in messages}
    assert set(by_ts) == {"C1:1700000000.000001", "C1:1700000001.000002"}

    root_msg = by_ts["C1:1700000000.000001"]
    reply_msg = by_ts["C1:1700000001.000002"]

    assert root_msg.thread_key == "C1:1700000000.000001"
    assert reply_msg.thread_key == "C1:1700000000.000001"
    assert reply_msg.reply_to_external_id == "C1:1700000000.000001"
    assert root_msg.reply_to_external_id is None

    assert ("replies", "C1", "1700000000.000001") in client.calls


@pytest.mark.asyncio
async def test_reactions_are_mapped_from_message_payload():
    msg = make_msg(
        "1700000000.000100",
        reactions=[{"name": "thumbsup", "users": ["U1", "U2"], "count": 2}],
    )
    client = FakeSlackClient(history={"C1": [msg]})
    collector = SlackCollector(token="xoxp-test", channel_ids=["C1"], client=client)

    messages = await collector.poll()

    assert len(messages[0].reactions) == 1
    reaction = messages[0].reactions[0]
    assert reaction.emoji == ":thumbsup:"
    assert reaction.authors == ["U1", "U2"]
    assert reaction.count == 2


@pytest.mark.asyncio
async def test_edited_message_maps_edited_at():
    msg = make_msg("1700000000.000100", edited_ts="1700000100.000200")
    client = FakeSlackClient(history={"C1": [msg]})
    collector = SlackCollector(token="xoxp-test", channel_ids=["C1"], client=client)

    messages = await collector.poll()

    assert messages[0].edited_at is not None
    assert messages[0].edited_at > messages[0].ts


@pytest.mark.asyncio
async def test_time_gap_segmentation_splits_and_groups_unthreaded_messages():
    # Two messages 5 minutes apart -> same segment; a third message 2 hours
    # later -> new segment (default gap is 45 minutes).
    close_a = make_msg("1700000000.000001")
    close_b = make_msg("1700000300.000002")  # +5 min
    far = make_msg("1700007200.000003")  # +2h from close_a

    client = FakeSlackClient(history={"C1": [close_a, close_b, far]})
    collector = SlackCollector(token="xoxp-test", channel_ids=["C1"], client=client)

    messages = await collector.poll()
    by_ts = {m.external_id.split(":", 1)[1]: m for m in messages}

    assert by_ts["1700000000.000001"].thread_key == by_ts["1700000300.000002"].thread_key
    assert by_ts["1700007200.000003"].thread_key != by_ts["1700000000.000001"].thread_key


@pytest.mark.asyncio
async def test_repoll_uses_rolling_window_oldest_bound():
    client = FakeSlackClient(history={"C1": []})
    collector = SlackCollector(token="xoxp-test", channel_ids=["C1"], client=client)

    await collector.poll()

    assert len(client.calls) == 1
    _, channel, oldest = client.calls[0]
    assert channel == "C1"
    assert oldest is not None  # a bounded "oldest", not "fetch everything"
