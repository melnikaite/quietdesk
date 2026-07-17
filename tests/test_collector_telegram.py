"""Unit tests for TelegramCollector (mocked telethon.TelegramClient — no
live Telegram session/API is used or required)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from telethon.tl.types import MessageReactions, ReactionCount, ReactionEmoji

from quietdesk.collectors.base import CredentialError
from quietdesk.collectors.telegram import TelegramCollector
from quietdesk.models import ReactionSupport


class FakeTelegramClient:
    def __init__(self, messages_by_dialog=None, authorized=True):
        self.messages_by_dialog = messages_by_dialog or {}
        self._authorized = authorized
        self._connected = False

    def is_connected(self):
        return self._connected

    async def connect(self):
        self._connected = True

    async def is_user_authorized(self):
        return self._authorized

    async def iter_messages(self, dialog_id, limit=None):
        for m in self.messages_by_dialog.get(dialog_id, []):
            yield m


def make_message(
    msg_id: int,
    date: datetime,
    text: str = "hi",
    sender_id: int = 111,
    reply_to_msg_id: int | None = None,
    edit_date: datetime | None = None,
    reactions=None,
    voice=None,
    photo=None,
):
    return SimpleNamespace(
        id=msg_id,
        date=date,
        edit_date=edit_date,
        text=text,
        sender_id=sender_id,
        reply_to_msg_id=reply_to_msg_id,
        reactions=reactions,
        voice=voice,
        audio=None,
        photo=photo,
        document=None,
        video=None,
    )


NOW = datetime.now(UTC)


@pytest.mark.asyncio
async def test_missing_credentials_raise():
    with pytest.raises(CredentialError):
        TelegramCollector(api_id=0, api_hash="", session_path="x", dialog_ids=[1], client=FakeTelegramClient())


@pytest.mark.asyncio
async def test_missing_dialog_ids_raise():
    with pytest.raises(CredentialError):
        TelegramCollector(api_id=1, api_hash="hash", session_path="x", dialog_ids=[], client=FakeTelegramClient())


@pytest.mark.asyncio
async def test_unauthorized_session_raises_credential_error():
    client = FakeTelegramClient(authorized=False)
    collector = TelegramCollector(api_id=1, api_hash="hash", session_path="x", dialog_ids=[42], client=client)
    with pytest.raises(CredentialError, match="auth_telegram"):
        await collector.poll()


@pytest.mark.asyncio
async def test_manifest_matches_spec():
    collector = TelegramCollector(api_id=1, api_hash="hash", session_path="x", dialog_ids=[42], client=FakeTelegramClient())
    assert collector.manifest.reactions == ReactionSupport.fixed_set
    assert collector.manifest.fixed_reactions  # non-empty default set
    assert collector.manifest.voice_attachments is True


@pytest.mark.asyncio
async def test_basic_message_mapping():
    msg = make_message(5, NOW)
    client = FakeTelegramClient(messages_by_dialog={42: [msg]})
    collector = TelegramCollector(api_id=1, api_hash="hash", session_path="x", dialog_ids=[42], client=client)

    messages = await collector.poll()

    assert len(messages) == 1
    out = messages[0]
    assert out.source == "telegram"
    assert out.external_id == "42:5"
    assert out.thread_key == "42"
    assert out.author == "111"
    assert out.text == "hi"
    assert out.deep_link == "https://t.me/c/42/5"


@pytest.mark.asyncio
async def test_reply_to_external_id_mapping():
    msg = make_message(6, NOW, reply_to_msg_id=5)
    client = FakeTelegramClient(messages_by_dialog={42: [msg]})
    collector = TelegramCollector(api_id=1, api_hash="hash", session_path="x", dialog_ids=[42], client=client)

    messages = await collector.poll()

    assert messages[0].reply_to_external_id == "42:5"


@pytest.mark.asyncio
async def test_reactions_are_mapped():
    reactions = MessageReactions(results=[ReactionCount(reaction=ReactionEmoji(emoticon="👍"), count=3)])
    msg = make_message(7, NOW, reactions=reactions)
    client = FakeTelegramClient(messages_by_dialog={42: [msg]})
    collector = TelegramCollector(api_id=1, api_hash="hash", session_path="x", dialog_ids=[42], client=client)

    messages = await collector.poll()

    assert len(messages[0].reactions) == 1
    assert messages[0].reactions[0].emoji == "👍"
    assert messages[0].reactions[0].count == 3


@pytest.mark.asyncio
async def test_repoll_window_stops_at_cutoff():
    recent = make_message(2, NOW)
    old = make_message(1, NOW - timedelta(hours=100))  # outside default 48h window
    # iter_messages yields newest-first, matching real Telethon semantics.
    client = FakeTelegramClient(messages_by_dialog={42: [recent, old]})
    collector = TelegramCollector(
        api_id=1, api_hash="hash", session_path="x", dialog_ids=[42],
        repoll_window=timedelta(hours=48), client=client,
    )

    messages = await collector.poll()

    assert {m.external_id for m in messages} == {"42:2"}


@pytest.mark.asyncio
async def test_edit_date_is_mapped():
    edited = make_message(3, NOW - timedelta(minutes=10), edit_date=NOW)
    client = FakeTelegramClient(messages_by_dialog={42: [edited]})
    collector = TelegramCollector(api_id=1, api_hash="hash", session_path="x", dialog_ids=[42], client=client)

    messages = await collector.poll()

    assert messages[0].edited_at is not None
