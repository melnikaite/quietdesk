"""Telegram collector (SPEC.md §3): Telethon userbot.

Uses a pre-authenticated Telethon session file (created once, interactively,
by `scripts/auth_telegram.py` — never as a side effect of `poll()`).
Receiving messages through this collector never acks read state ("receiving
doesn't ack read" per SPEC.md's collector table): `poll()` only ever calls
read-only methods (`iter_messages`); `send_read_acknowledge` lives on
`TelegramSender.mark_read` in outbox/senders.py, invoked only on an explicit
command.

Reactions are `fixed_set`: Telegram reactions are actually chat-dependent
(each chat's admin can restrict the allowed set), but there is no single API
call that reports "the allowed set for this chat" outside of full chat
settings introspection, so `fixed_reactions` below is a reasonable default
built from Telegram's own default quick-reaction set. This is documented as
an approximation, not a guarantee that all of these are available in every
chat.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiosqlite
from telethon import TelegramClient

from quietdesk.collectors.base import CredentialError
from quietdesk.models import (
    Attachment,
    IncomingMessage,
    MentionKind,
    PluginManifest,
    ReactionSummary,
    ReactionSupport,
    SourceIdentity,
)
from quietdesk.storage import get_contact_display_name, upsert_contact

PROTOCOL_VERSION = "1.0"
DEFAULT_REPOLL_WINDOW = timedelta(hours=48)
DEFAULT_FETCH_LIMIT = 200
"""Safety cap per dialog per poll — the rolling re-poll window is bounded by
time (see DEFAULT_REPOLL_WINDOW) but Telethon's `iter_messages` has no
"since" filter, only newest-first iteration, so we also cap how many
messages we're willing to walk back through per dialog per poll."""

# Telegram's own client-side "quick reaction" default set. Real availability
# is chat-dependent (SPEC.md §3) — this is a reasonable default, not a
# per-chat guarantee.
DEFAULT_FIXED_REACTIONS = ["👍", "👎", "❤️", "🔥", "🎉"]


def make_external_id(dialog_id: int, message_id: int) -> str:
    return f"{dialog_id}:{message_id}"


def make_deep_link(dialog_id: int, message_id: int) -> str:
    """`t.me/c/<bare_id>/<message_id>` — only resolvable for channels/
    supergroups (Telegram's internal id for those is `-100<bare_id>`);
    for private chats/basic groups there is no equivalent public deep link,
    so this is a best-effort construction, not guaranteed to resolve."""
    bare_id = _bare_channel_id(dialog_id)
    return f"https://t.me/c/{bare_id}/{message_id}"


def _bare_channel_id(dialog_id: int) -> int:
    s = str(dialog_id)
    if s.startswith("-100"):
        return int(s[4:])
    return abs(dialog_id)


def _is_private_dialog(dialog_id: int) -> bool:
    """Telegram's own id convention (already relied on by
    `_bare_channel_id` above): a positive dialog id is a 1:1 user chat, a
    negative one is a basic group, and a `-100`-prefixed one is a
    channel/supergroup. No extra `get_entity` round trip needed to tell a
    private chat from a group."""
    return dialog_id > 0


class TelegramCollector:
    """Collector protocol implementation for a Telegram account (userbot).

    `api_id`/`api_hash` are the Telegram application credentials (from
    my.telegram.org); `session_path` points at the `.session` file produced
    by `scripts/auth_telegram.py`. `dialog_ids` is the configured list of
    chats to poll (mirrors Slack's explicit `channel_ids` — there is no
    "poll everything" default because that would silently vacuum up every
    DM/group the account is in).
    """

    def __init__(
        self,
        api_id: int,
        api_hash: str,
        session_path: str,
        dialog_ids: list[int],
        *,
        source_id: str = "telegram",
        repoll_window: timedelta = DEFAULT_REPOLL_WINDOW,
        fetch_limit: int = DEFAULT_FETCH_LIMIT,
        media_dir: Path | None = None,
        client: TelegramClient | None = None,
        conn: aiosqlite.Connection | None = None,
        identity: SourceIdentity | None = None,
    ) -> None:
        if not api_id or not api_hash:
            raise CredentialError(
                "telegram: missing required api_id/api_hash. Register an "
                "application at https://my.telegram.org and configure both "
                "from the Settings > Sources page (SPEC.md §8)."
            )
        if not dialog_ids:
            raise CredentialError(
                "telegram: no dialog_ids configured for this source — add "
                "at least one chat to poll from the Settings > Sources page."
            )
        self.source_id = source_id
        self.api_id = api_id
        self.api_hash = api_hash
        self.session_path = session_path
        self.dialog_ids = list(dialog_ids)
        self.repoll_window = repoll_window
        self.fetch_limit = fetch_limit
        self.media_dir = media_dir or (Path.home() / ".quietdesk" / "media")
        self.client = client or TelegramClient(session_path, api_id, api_hash)
        # Optional -- see SlackCollector.__init__'s `conn` docstring for the
        # same convention: `None` (what the plugin loader constructs today)
        # just means mention-text resolution has no persistent cache.
        self.conn = conn
        self.manifest = PluginManifest(
            name="telegram",
            version="0.1.0",
            protocol_version=PROTOCOL_VERSION,
            reactions=ReactionSupport.fixed_set,
            fixed_reactions=DEFAULT_FIXED_REACTIONS,
            voice_attachments=True,
            read_cursor=True,
            identity=True,
            platforms=["macos", "windows", "linux"],
        )
        # `identity`, when passed in (main.py resolves once and persists to
        # `sources.identity_json`, see `_poll_once`), skips `get_me()`
        # entirely -- see SlackCollector.__init__'s identical comment: a
        # fresh collector is instantiated every poll iteration, so without
        # this, `whoami()` would hit the Telegram API every single poll.
        self._identity: SourceIdentity | None = identity
        self._display_name_cache: dict[str, str] = {}

    async def whoami(self) -> SourceIdentity:
        """The userbot account's own identity via Telethon's `get_me()`.
        Self-caching (mirrors mail_graph/teams) -- a second call never
        re-hits the API once resolved."""
        if self._identity is not None:
            return self._identity
        await self._ensure_connected()
        me = await self.client.get_me()
        display_name = " ".join(
            part for part in (getattr(me, "first_name", None), getattr(me, "last_name", None)) if part
        ) or None
        username = getattr(me, "username", None)
        self._identity = SourceIdentity(
            external_id=str(me.id),
            display_name=display_name,
            handles=[f"@{username}"] if username else [],
        )
        return self._identity

    async def poll(self) -> list[IncomingMessage]:
        await self._ensure_connected()
        if self._identity is None:
            self._identity = await self.whoami()
        cutoff = datetime.now(UTC) - self.repoll_window
        out: list[IncomingMessage] = []
        for dialog_id in self.dialog_ids:
            out.extend(await self._poll_dialog(dialog_id, cutoff))
        return out

    async def _ensure_connected(self) -> None:
        if not self.client.is_connected():
            await self.client.connect()
        if not await self.client.is_user_authorized():
            raise CredentialError(
                "telegram: session is not authorized. Run "
                "`uv run python scripts/auth_telegram.py` once, interactively, "
                "to log in and create the session file before polling."
            )

    async def _poll_dialog(self, dialog_id: int, cutoff: datetime) -> list[IncomingMessage]:
        out: list[IncomingMessage] = []
        async for message in self.client.iter_messages(dialog_id, limit=self.fetch_limit):
            msg_date = message.date
            if msg_date.tzinfo is None:
                msg_date = msg_date.replace(tzinfo=UTC)
            if msg_date < cutoff:
                break
            out.append(await self._map_message(dialog_id, message))
        return out

    async def _map_message(self, dialog_id: int, message) -> IncomingMessage:
        edit_date = getattr(message, "edit_date", None)
        if edit_date is not None and edit_date.tzinfo is None:
            edit_date = edit_date.replace(tzinfo=UTC)

        msg_date = message.date
        if msg_date.tzinfo is None:
            msg_date = msg_date.replace(tzinfo=UTC)

        reply_to_msg_id = getattr(message, "reply_to_msg_id", None)

        sender_id = getattr(message, "sender_id", None)
        author = str(sender_id) if sender_id is not None else "unknown"
        raw_text = message.text or ""

        from_me = (
            str(sender_id) == self._identity.external_id
            if self._identity is not None and sender_id is not None
            else None
        )

        return IncomingMessage(
            source=self.source_id,
            external_id=make_external_id(dialog_id, message.id),
            thread_key=str(dialog_id),
            author=author,
            author_display=None,
            text=await self._resolve_mention_text(message, raw_text),
            ts=msg_date,
            edited_at=edit_date,
            deep_link=make_deep_link(dialog_id, message.id),
            reply_to_external_id=(
                make_external_id(dialog_id, reply_to_msg_id) if reply_to_msg_id else None
            ),
            attachments=await self._map_attachments(dialog_id, message),
            reactions=self._map_reactions(message),
            mentions_me=self._compute_mentions_me(dialog_id, message),
            from_me=from_me,
            raw=self._raw_dict(message),
        )

    def _compute_mentions_me(self, dialog_id: int, message) -> MentionKind:
        if _is_private_dialog(dialog_id):
            return MentionKind.direct
        if self._has_self_mention(message):
            return MentionKind.direct
        return MentionKind.none

    def _has_self_mention(self, message) -> bool:
        """Telethon exposes group-message mentions as entities on
        `message.entities`: `MessageEntityMentionName` carries the mentioned
        user's id directly, `MessageEntityMention` is a plain `@username`
        text token (its entity only records the offset/length, not whose
        username -- compare the substring against our own handles)."""
        if self._identity is None:
            return False
        entities = getattr(message, "entities", None) or []
        own_handles = {h.lstrip("@").lower() for h in self._identity.handles}
        text = message.text or ""
        for entity in entities:
            kind = entity.__class__.__name__
            if kind == "MessageEntityMentionName":
                if str(getattr(entity, "user_id", None)) == self._identity.external_id:
                    return True
            elif kind == "MessageEntityMention":
                offset, length = entity.offset, entity.length
                mention = text[offset : offset + length].lstrip("@").lower()
                if mention in own_handles:
                    return True
        return False

    async def _resolve_mention_text(self, message, text: str) -> str:
        """Replace other users' `@username` mention entities with a
        readable display name before the text is stored, via the
        `contacts` table as a cache. Never raises -- a lookup failure just
        leaves the raw `@username` token in place rather than breaking
        ingestion."""
        entities = getattr(message, "entities", None) or []
        mention_entities = [
            e for e in entities if e.__class__.__name__ in ("MessageEntityMention", "MessageEntityMentionName")
        ]
        if not mention_entities:
            return text
        # Replace back-to-front so earlier substitutions don't shift the
        # offsets of entities not yet processed.
        for entity in sorted(mention_entities, key=lambda e: e.offset, reverse=True):
            offset, length = entity.offset, entity.length
            if entity.__class__.__name__ == "MessageEntityMentionName":
                key = str(getattr(entity, "user_id", None))
            else:
                key = text[offset : offset + length].lstrip("@")
            display = await self._resolve_display_name(key)
            if display:
                text = text[:offset] + f"@{display}" + text[offset + length :]
        return text

    async def _resolve_display_name(self, key: str) -> str | None:
        if key in self._display_name_cache:
            return self._display_name_cache[key]

        if self.conn is not None:
            cached = await get_contact_display_name(self.conn, self.source_id, key)
            if cached:
                self._display_name_cache[key] = cached
                return cached

        try:
            entity = await self.client.get_entity(int(key) if key.isdigit() else key)
        except Exception:
            return None

        display = (
            " ".join(
                part
                for part in (getattr(entity, "first_name", None), getattr(entity, "last_name", None))
                if part
            )
            or getattr(entity, "username", None)
            or getattr(entity, "title", None)
        )
        if not display:
            return None

        self._display_name_cache[key] = display
        if self.conn is not None:
            await upsert_contact(self.conn, self.source_id, key, display)
        return display

    def _raw_dict(self, message) -> dict:
        try:
            return message.to_dict()
        except Exception:
            return {"id": message.id}

    def _map_reactions(self, message) -> list[ReactionSummary]:
        reactions = getattr(message, "reactions", None)
        if not reactions or not getattr(reactions, "results", None):
            return []
        out = []
        for result in reactions.results:
            reaction = result.reaction
            emoji = getattr(reaction, "emoticon", None) or getattr(reaction, "document_id", None) or str(reaction)
            out.append(ReactionSummary(emoji=str(emoji), authors=[], count=result.count))
        return out

    async def _map_attachments(self, dialog_id: int, message) -> list[Attachment]:
        if getattr(message, "voice", None) or getattr(message, "audio", None):
            local_path = await self._download_media(dialog_id, message)
            return [Attachment(kind="audio", url=None, local_path=local_path, mime_type=None)]
        if getattr(message, "photo", None):
            return [Attachment(kind="image", url=None, local_path=None, mime_type=None)]
        if getattr(message, "document", None) or getattr(message, "video", None):
            return [Attachment(kind="file", url=None, local_path=None, mime_type=None)]
        return []

    async def _download_media(self, dialog_id: int, message) -> str | None:
        """SPEC.md §3: voice attachments are downloaded to ~/.quietdesk/media/
        so transcription (§9) can run centrally."""
        self.media_dir.mkdir(parents=True, exist_ok=True)
        dest = self.media_dir / f"telegram_{dialog_id}_{message.id}"
        try:
            path = await message.download_media(file=str(dest))
            return str(path) if path else None
        except Exception:
            return None
