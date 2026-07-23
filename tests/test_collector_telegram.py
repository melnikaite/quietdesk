"""Unit tests for TelegramCollector (mocked telethon.TelegramClient — no
live Telegram session/API is used or required)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from telethon.tl.types import (
    MessageEntityMention,
    MessageEntityMentionName,
    MessageReactions,
    ReactionCount,
    ReactionEmoji,
)

from quietdesk.collectors.base import CredentialError
from quietdesk.collectors.telegram import TelegramCollector
from quietdesk.models import MentionKind, ReactionSupport


class FakeTelegramClient:
    def __init__(self, messages_by_dialog=None, authorized=True, me=None, entities=None):
        self.messages_by_dialog = messages_by_dialog or {}
        self._authorized = authorized
        self._connected = False
        # Deliberately distinct from the sender_id=111 used as an ordinary
        # message author elsewhere in this file, so tests that don't care
        # about identity never accidentally get from_me=True by default.
        self.me = me or SimpleNamespace(id=999, first_name="Self", last_name=None, username="selfuser")
        self.entities = entities or {}
        self.get_entity_calls: list[object] = []

    def is_connected(self):
        return self._connected

    async def connect(self):
        self._connected = True

    async def is_user_authorized(self):
        return self._authorized

    async def iter_messages(self, dialog_id, limit=None):
        for m in self.messages_by_dialog.get(dialog_id, []):
            yield m

    async def get_me(self):
        return self.me

    async def get_entity(self, key):
        self.get_entity_calls.append(key)
        if key in self.entities:
            return self.entities[key]
        raise ValueError(f"no such entity: {key!r}")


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
    entities=None,
):
    return SimpleNamespace(
        id=msg_id,
        date=date,
        edit_date=edit_date,
        text=text,
        sender_id=sender_id,
        reply_to_msg_id=reply_to_msg_id,
        reactions=reactions,
        entities=entities,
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
    assert collector.manifest.identity is True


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


# --- Identity / mention detection (vacation-mode foundation) ---------------


async def _telegram_contacts_conn(tmp_path):
    """A real, migrated aiosqlite connection with a `sources` row for
    `source_id="telegram"` so `contacts` FK inserts succeed -- used only by
    the mention-text-resolution cache-hit/cache-miss tests below."""
    from quietdesk.storage import connect as storage_connect

    conn = await storage_connect(tmp_path / "contacts.db")
    await conn.execute(
        "INSERT INTO sources (id, kind, display_name, status) VALUES ('telegram', 'telegram', 'Telegram', 'ok')"
    )
    await conn.commit()
    return conn


@pytest.mark.asyncio
async def test_whoami_returns_identity_from_get_me():
    me = SimpleNamespace(id=999, first_name="Eugene", last_name="M", username="eugene")
    client = FakeTelegramClient(me=me)
    collector = TelegramCollector(api_id=1, api_hash="hash", session_path="x", dialog_ids=[42], client=client)

    identity = await collector.whoami()

    assert identity.external_id == "999"
    assert identity.display_name == "Eugene M"
    assert identity.handles == ["@eugene"]


@pytest.mark.asyncio
async def test_from_me_true_when_sender_matches_whoami():
    msg = make_message(5, NOW, sender_id=999)  # matches FakeTelegramClient's default `me.id`
    client = FakeTelegramClient(messages_by_dialog={-500: [msg]})
    collector = TelegramCollector(api_id=1, api_hash="hash", session_path="x", dialog_ids=[-500], client=client)

    messages = await collector.poll()

    assert messages[0].from_me is True


@pytest.mark.asyncio
async def test_from_me_false_when_sender_differs_from_whoami():
    msg = make_message(5, NOW, sender_id=111)
    client = FakeTelegramClient(messages_by_dialog={-500: [msg]})
    collector = TelegramCollector(api_id=1, api_hash="hash", session_path="x", dialog_ids=[-500], client=client)

    messages = await collector.poll()

    assert messages[0].from_me is False


@pytest.mark.asyncio
async def test_mentions_me_direct_in_private_chat():
    # A positive dialog id is Telegram's own convention for a 1:1 user chat
    # (see _is_private_dialog) -- always addressed to the user, no mention
    # entity required.
    msg = make_message(5, NOW, text="no mention syntax here")
    client = FakeTelegramClient(messages_by_dialog={777: [msg]})
    collector = TelegramCollector(api_id=1, api_hash="hash", session_path="x", dialog_ids=[777], client=client)

    messages = await collector.poll()

    assert messages[0].mentions_me == MentionKind.direct


@pytest.mark.asyncio
async def test_mentions_me_direct_via_mention_name_entity_in_group():
    msg = make_message(
        5,
        NOW,
        text="hey you, look at this",
        entities=[MessageEntityMentionName(offset=4, length=3, user_id=999)],
    )
    client = FakeTelegramClient(messages_by_dialog={-500: [msg]})
    collector = TelegramCollector(api_id=1, api_hash="hash", session_path="x", dialog_ids=[-500], client=client)

    messages = await collector.poll()

    assert messages[0].mentions_me == MentionKind.direct


@pytest.mark.asyncio
async def test_mentions_me_none_in_group_without_self_mention():
    msg = make_message(5, NOW, text="just chatting, no mentions")
    client = FakeTelegramClient(messages_by_dialog={-500: [msg]})
    collector = TelegramCollector(api_id=1, api_hash="hash", session_path="x", dialog_ids=[-500], client=client)

    messages = await collector.poll()

    assert messages[0].mentions_me == MentionKind.none


@pytest.mark.asyncio
async def test_mention_text_resolved_via_get_entity_cache_miss():
    msg = make_message(
        5,
        NOW,
        text="ping @bob about this",
        entities=[MessageEntityMention(offset=5, length=4)],
    )
    client = FakeTelegramClient(
        messages_by_dialog={-500: [msg]},
        entities={"bob": SimpleNamespace(first_name="Bob", last_name="Jones", username="bob")},
    )
    collector = TelegramCollector(api_id=1, api_hash="hash", session_path="x", dialog_ids=[-500], client=client)

    messages = await collector.poll()

    assert messages[0].text == "ping @Bob Jones about this"
    assert client.get_entity_calls == ["bob"]


@pytest.mark.asyncio
async def test_mention_text_resolved_from_contacts_cache_hit(tmp_path):
    conn = await _telegram_contacts_conn(tmp_path)
    try:
        await conn.execute(
            "INSERT INTO contacts (id, source, external_author_id, display_name) "
            "VALUES ('c1', 'telegram', 'bob', 'Bob Jones')"
        )
        await conn.commit()

        msg = make_message(
            5,
            NOW,
            text="ping @bob about this",
            entities=[MessageEntityMention(offset=5, length=4)],
        )
        client = FakeTelegramClient(messages_by_dialog={-500: [msg]})
        collector = TelegramCollector(
            api_id=1, api_hash="hash", session_path="x", dialog_ids=[-500], client=client, conn=conn
        )

        messages = await collector.poll()

        assert messages[0].text == "ping @Bob Jones about this"
        # Cache hit: never had to fall back to a get_entity API call.
        assert client.get_entity_calls == []
    finally:
        await conn.close()
