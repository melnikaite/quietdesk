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

from telethon import TelegramClient

from quietdesk.collectors.base import CredentialError
from quietdesk.models import Attachment, IncomingMessage, PluginManifest, ReactionSummary, ReactionSupport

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
        self.manifest = PluginManifest(
            name="telegram",
            version="0.1.0",
            protocol_version=PROTOCOL_VERSION,
            reactions=ReactionSupport.fixed_set,
            fixed_reactions=DEFAULT_FIXED_REACTIONS,
            voice_attachments=True,
            read_cursor=True,
            platforms=["macos", "windows", "linux"],
        )

    async def poll(self) -> list[IncomingMessage]:
        await self._ensure_connected()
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

        return IncomingMessage(
            source=self.source_id,
            external_id=make_external_id(dialog_id, message.id),
            thread_key=str(dialog_id),
            author=author,
            author_display=None,
            text=message.text or "",
            ts=msg_date,
            edited_at=edit_date,
            deep_link=make_deep_link(dialog_id, message.id),
            reply_to_external_id=(
                make_external_id(dialog_id, reply_to_msg_id) if reply_to_msg_id else None
            ),
            attachments=await self._map_attachments(dialog_id, message),
            reactions=self._map_reactions(message),
            raw=self._raw_dict(message),
        )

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
