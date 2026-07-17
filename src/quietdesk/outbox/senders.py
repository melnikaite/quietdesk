"""Sender protocol implementations, one per collector in
`quietdesk.collectors` (SPEC.md §11/§3, models.Sender).

Every method here only ever runs as the direct result of an explicit user
command (a preview-card "Send" click, a reaction click, an explicit "mark
read up to here") — SPEC.md's "outbound only on explicit command" and "read
has no side effects" principles apply to this whole module; nothing in here
is ever called implicitly by a collector or by ingestion.

Each sender optionally accepts an already-constructed underlying client
(`WebClient`/`TelegramClient`/IMAP connection/`httpx.AsyncClient`) so the
daemon can share one instance with the matching collector; if omitted, the
sender constructs its own from the same credentials. This is a convenience,
not a requirement — the two are independent otherwise.
"""

from __future__ import annotations

import asyncio
import base64
import email
import email.utils
import imaplib
import smtplib
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

import httpx
from slack_sdk import WebClient
from telethon import TelegramClient
from telethon.tl.functions.messages import SendReactionRequest
from telethon.tl.types import ReactionEmoji

from quietdesk.collectors.base import CredentialError
from quietdesk.collectors.mail_graph import GRAPH_BASE, acquire_token_silent
from quietdesk.collectors.mail_imap import strip_message_id
from quietdesk.collectors.telegram import DEFAULT_FIXED_REACTIONS
from quietdesk.models import PluginManifest, ReactionSupport

PROTOCOL_VERSION = "1.0"


# --- Slack ------------------------------------------------------------------


class SlackSender:
    """`Sender` protocol implementation for Slack.

    `thread_key`/`external_id` encoding matches `SlackCollector`:
    `"{channel_id}:{ts}"` for a specific message, `"{channel_id}:{thread_ts}"`
    or `"{channel_id}:seg:{segment_key}"` for a thread/pseudo-thread.
    """

    def __init__(
        self,
        token: str,
        *,
        source_id: str = "slack",
        client: WebClient | None = None,
    ) -> None:
        if not token:
            raise CredentialError(
                "slack: missing required Slack user token. Configure it from "
                "the Settings > Sources page (SPEC.md §8) before sending."
            )
        self.source_id = source_id
        self.token = token
        self.client = client or WebClient(token=token)
        self.manifest = PluginManifest(
            name="slack",
            version="0.1.0",
            protocol_version=PROTOCOL_VERSION,
            reactions=ReactionSupport.any,
            fixed_reactions=[],
            voice_attachments=True,
            read_cursor=True,
        )

    @staticmethod
    def _parse_thread_key(thread_key: str) -> tuple[str, str | None]:
        channel_id, _, rest = thread_key.partition(":")
        if not rest or rest.startswith("seg:"):
            return channel_id, None
        return channel_id, rest

    @staticmethod
    def _parse_external_id(external_id: str) -> tuple[str, str]:
        channel_id, _, ts = external_id.partition(":")
        return channel_id, ts

    async def send_reply(self, thread_key: str, text: str, reply_to_external_id: str | None) -> str:
        channel_id, thread_ts = self._parse_thread_key(thread_key)
        resp = await asyncio.to_thread(
            self.client.chat_postMessage, channel=channel_id, text=text, thread_ts=thread_ts
        )
        return f"{channel_id}:{resp['ts']}"

    async def send_voice(self, thread_key: str, audio_path: str, reply_to_external_id: str | None) -> str:
        channel_id, thread_ts = self._parse_thread_key(thread_key)
        resp = await asyncio.to_thread(
            self.client.files_upload_v2,
            channel=channel_id,
            file=audio_path,
            thread_ts=thread_ts,
        )
        file_info = resp.get("file", {})
        ts = self._extract_share_ts(file_info, channel_id) or file_info.get("id", "")
        return f"{channel_id}:{ts}"

    @staticmethod
    def _extract_share_ts(file_info: dict, channel_id: str) -> str | None:
        shares = file_info.get("shares", {})
        for visibility in ("public", "private"):
            entries = shares.get(visibility, {}).get(channel_id)
            if entries:
                return entries[0].get("ts")
        return None

    async def add_reaction(self, message_external_id: str, emoji: str) -> None:
        channel_id, ts = self._parse_external_id(message_external_id)
        await asyncio.to_thread(
            self.client.reactions_add, channel=channel_id, name=emoji.strip(":"), timestamp=ts
        )

    async def remove_reaction(self, message_external_id: str, emoji: str) -> None:
        channel_id, ts = self._parse_external_id(message_external_id)
        await asyncio.to_thread(
            self.client.reactions_remove, channel=channel_id, name=emoji.strip(":"), timestamp=ts
        )

    async def mark_read(self, thread_key: str, up_to_external_id: str) -> None:
        channel_id, _ = self._parse_thread_key(thread_key)
        _, ts = self._parse_external_id(up_to_external_id)
        await asyncio.to_thread(self.client.conversations_mark, channel=channel_id, ts=ts)


# --- Telegram -----------------------------------------------------------------


class TelegramSender:
    """`Sender` protocol implementation for Telegram (Telethon userbot).

    `thread_key` is the dialog id as a string (matching `TelegramCollector`);
    `external_id`/`reply_to_external_id` are `"{dialog_id}:{message_id}"`.
    """

    def __init__(
        self,
        api_id: int,
        api_hash: str,
        session_path: str,
        *,
        source_id: str = "telegram",
        client: TelegramClient | None = None,
    ) -> None:
        if not api_id or not api_hash:
            raise CredentialError(
                "telegram: missing required api_id/api_hash. Configure both "
                "from the Settings > Sources page (SPEC.md §8) before sending."
            )
        self.source_id = source_id
        self.api_id = api_id
        self.api_hash = api_hash
        self.session_path = session_path
        self.client = client or TelegramClient(session_path, api_id, api_hash)
        self.manifest = PluginManifest(
            name="telegram",
            version="0.1.0",
            protocol_version=PROTOCOL_VERSION,
            reactions=ReactionSupport.fixed_set,
            fixed_reactions=DEFAULT_FIXED_REACTIONS,
            voice_attachments=True,
            read_cursor=True,
        )

    async def _ensure_connected(self) -> None:
        if not self.client.is_connected():
            await self.client.connect()
        if not await self.client.is_user_authorized():
            raise CredentialError(
                "telegram: session is not authorized. Run "
                "`uv run python scripts/auth_telegram.py` once to log in "
                "before sending."
            )

    @staticmethod
    def _parse_external_id(external_id: str) -> tuple[int, int]:
        dialog_id, _, msg_id = external_id.partition(":")
        return int(dialog_id), int(msg_id)

    async def send_reply(self, thread_key: str, text: str, reply_to_external_id: str | None) -> str:
        await self._ensure_connected()
        dialog_id = int(thread_key)
        reply_to = self._parse_external_id(reply_to_external_id)[1] if reply_to_external_id else None
        msg = await self.client.send_message(dialog_id, text, reply_to=reply_to)
        return f"{dialog_id}:{msg.id}"

    async def send_voice(self, thread_key: str, audio_path: str, reply_to_external_id: str | None) -> str:
        await self._ensure_connected()
        dialog_id = int(thread_key)
        reply_to = self._parse_external_id(reply_to_external_id)[1] if reply_to_external_id else None
        msg = await self.client.send_file(dialog_id, audio_path, voice_note=True, reply_to=reply_to)
        return f"{dialog_id}:{msg.id}"

    async def add_reaction(self, message_external_id: str, emoji: str) -> None:
        await self._ensure_connected()
        dialog_id, msg_id = self._parse_external_id(message_external_id)
        peer = await self.client.get_input_entity(dialog_id)
        await self.client(
            SendReactionRequest(peer=peer, msg_id=msg_id, reaction=[ReactionEmoji(emoticon=emoji)])
        )

    async def remove_reaction(self, message_external_id: str, emoji: str) -> None:
        await self._ensure_connected()
        dialog_id, msg_id = self._parse_external_id(message_external_id)
        peer = await self.client.get_input_entity(dialog_id)
        await self.client(SendReactionRequest(peer=peer, msg_id=msg_id, reaction=[]))

    async def mark_read(self, thread_key: str, up_to_external_id: str) -> None:
        await self._ensure_connected()
        dialog_id = int(thread_key)
        _, msg_id = self._parse_external_id(up_to_external_id)
        await self.client.send_read_acknowledge(dialog_id, max_id=msg_id)


# --- Mail (IMAP + SMTP, Gmail by default) --------------------------------------


class GmailImapSender:
    """`Sender` protocol implementation for a plain IMAP+SMTP mailbox
    (Gmail by default). Folds send (SMTP) and mark-read (IMAP) into one
    class per the task brief, since both act on the same mailbox account.

    Reactions raise `NotImplementedError` — `ReactionSupport.none` means the
    UI never surfaces a reaction control for mail, but a stray programmatic
    call here must fail loudly rather than silently no-op.

    `send_reply`/`send_voice` require `reply_to_external_id` (the Message-ID
    being replied to): unlike Graph mail's `createReply` endpoint, IMAP+SMTP
    has no server-side "reply to this" primitive, so the recipient address
    and subject are recovered by looking the original message up over IMAP
    (by `Message-ID` header) rather than composing cold outbound mail, which
    is out of scope here.
    """

    def __init__(
        self,
        imap_host: str,
        smtp_host: str,
        username: str,
        app_password: str,
        *,
        smtp_port: int = 587,
        mailbox: str = "INBOX",
        source_id: str = "mail_imap",
        imap_connection: imaplib.IMAP4_SSL | None = None,
        smtp_factory=None,
    ) -> None:
        if not imap_host or not smtp_host:
            raise CredentialError(
                "mail_imap: missing required imap_host/smtp_host. Configure "
                "both from the Settings > Sources page (SPEC.md §8) before "
                "sending."
            )
        if not username or not app_password:
            raise CredentialError(
                "mail_imap: missing required username/app_password. "
                "Configure both from the Settings > Sources page before "
                "sending."
            )
        self.source_id = source_id
        self.imap_host = imap_host
        self.smtp_host = smtp_host
        self.smtp_port = smtp_port
        self.username = username
        self.app_password = app_password
        self.mailbox = mailbox
        self._injected_imap = imap_connection
        self._smtp_factory = smtp_factory
        self.manifest = PluginManifest(
            name="mail_imap",
            version="0.1.0",
            protocol_version=PROTOCOL_VERSION,
            reactions=ReactionSupport.none,
            fixed_reactions=[],
            voice_attachments=True,
            read_cursor=True,
        )

    def _imap(self) -> imaplib.IMAP4_SSL:
        if self._injected_imap is not None:
            return self._injected_imap
        conn = imaplib.IMAP4_SSL(self.imap_host)
        conn.login(self.username, self.app_password)
        return conn

    def _smtp(self):
        if self._smtp_factory is not None:
            return self._smtp_factory()
        conn = smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=30)
        conn.starttls()
        conn.login(self.username, self.app_password)
        return conn

    def _lookup_original(self, message_id: str) -> dict:
        conn = self._imap()
        owns = self._injected_imap is None
        try:
            conn.select(self.mailbox, readonly=True)
            typ, data = conn.uid("search", None, f'(HEADER Message-ID "<{message_id}>")')
            if typ != "OK" or not data or not data[0]:
                raise CredentialError(
                    f"mail_imap: could not find the original message "
                    f"(Message-ID <{message_id}>) to reply to — it may have "
                    f"been deleted or moved out of '{self.mailbox}'."
                )
            uid = data[0].split()[-1]
            typ, msg_data = conn.uid("fetch", uid, "(BODY.PEEK[HEADER])")
            raw = next(part[1] for part in msg_data if isinstance(part, tuple) and len(part) == 2)
            original = email.message_from_bytes(raw)
            _, reply_addr = email.utils.parseaddr(original.get("From", ""))
            subject = original.get("Subject", "") or ""
            if not subject.lower().startswith("re:"):
                subject = f"Re: {subject}"
            references = [r for r in (original.get("References") or "").split() if r]
            return {"reply_to_address": reply_addr, "reply_subject": subject, "references": references}
        finally:
            if owns:
                conn.logout()

    def _build_reply(self, original: dict, reply_to_external_id: str) -> EmailMessage:
        msg = EmailMessage()
        msg["Message-ID"] = make_msgid()
        msg["Date"] = formatdate(localtime=True)
        msg["From"] = self.username
        msg["To"] = original["reply_to_address"]
        msg["Subject"] = original["reply_subject"]
        msg["In-Reply-To"] = f"<{reply_to_external_id}>"
        msg["References"] = " ".join([*original["references"], f"<{reply_to_external_id}>"])
        return msg

    def _deliver(self, msg: EmailMessage) -> None:
        conn = self._smtp()
        try:
            conn.send_message(msg)
        finally:
            conn.quit()

    def _send_reply_sync(self, reply_to_external_id: str, text: str) -> str:
        original = self._lookup_original(reply_to_external_id)
        msg = self._build_reply(original, reply_to_external_id)
        msg.set_content(text)
        self._deliver(msg)
        return strip_message_id(msg["Message-ID"])

    def _send_voice_sync(self, reply_to_external_id: str, audio_path: str) -> str:
        original = self._lookup_original(reply_to_external_id)
        msg = self._build_reply(original, reply_to_external_id)
        msg.set_content("Voice message attached.")
        data = Path(audio_path).read_bytes()
        msg.add_attachment(data, maintype="audio", subtype="ogg", filename=Path(audio_path).name)
        self._deliver(msg)
        return strip_message_id(msg["Message-ID"])

    async def send_reply(self, thread_key: str, text: str, reply_to_external_id: str | None) -> str:
        if not reply_to_external_id:
            raise ValueError(
                "mail_imap: send_reply requires reply_to_external_id (the "
                "Message-ID being replied to) to resolve a recipient and "
                "subject — composing cold outbound mail is out of scope."
            )
        return await asyncio.to_thread(self._send_reply_sync, reply_to_external_id, text)

    async def send_voice(self, thread_key: str, audio_path: str, reply_to_external_id: str | None) -> str:
        if not reply_to_external_id:
            raise ValueError(
                "mail_imap: send_voice requires reply_to_external_id, same "
                "as send_reply."
            )
        return await asyncio.to_thread(self._send_voice_sync, reply_to_external_id, audio_path)

    async def add_reaction(self, message_external_id: str, emoji: str) -> None:
        raise NotImplementedError(
            "mail_imap: reactions are not supported (manifest.reactions == "
            "ReactionSupport.none) — mail has no reaction concept."
        )

    async def remove_reaction(self, message_external_id: str, emoji: str) -> None:
        raise NotImplementedError(
            "mail_imap: reactions are not supported (manifest.reactions == "
            "ReactionSupport.none) — mail has no reaction concept."
        )

    def _mark_seen_sync(self, message_id: str) -> None:
        conn = self._imap()
        owns = self._injected_imap is None
        try:
            conn.select(self.mailbox, readonly=False)
            typ, data = conn.uid("search", None, f'(HEADER Message-ID "<{message_id}>")')
            if typ != "OK" or not data or not data[0]:
                raise CredentialError(
                    f"mail_imap: could not find message (Message-ID "
                    f"<{message_id}>) to mark read."
                )
            uid = data[0].split()[-1]
            conn.uid("store", uid, "+FLAGS", "(\\Seen)")
        finally:
            if owns:
                conn.logout()

    async def mark_read(self, thread_key: str, up_to_external_id: str) -> None:
        """Unlike Slack/Telegram's approximate "mark up to this id" cursor,
        IMAP `\\Seen` is a true per-message flag — this sets it on exactly
        `up_to_external_id`, not "everything up to and including" (there is
        no single message to iterate up to in an unordered IMAP mailbox in
        the way there is in a Slack channel or Telegram chat)."""
        await asyncio.to_thread(self._mark_seen_sync, up_to_external_id)


# --- Mail (Microsoft Graph) -----------------------------------------------------


class GraphMailSender:
    """`Sender` protocol implementation for Microsoft Graph mail.

    Unlike IMAP+SMTP, Graph has a genuine "reply to this message" primitive
    (`POST /messages/{id}/createReply` + `PATCH` body + `POST .../send`),
    which resolves recipients/subject/threading automatically from the
    original message — no local lookup needed, `reply_to_external_id` (the
    Graph message id) is the only anchor required.
    """

    def __init__(
        self,
        client_id: str,
        tenant_id: str,
        token_cache_path: str | Path,
        *,
        source_id: str = "mail_graph",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        if not client_id or not tenant_id:
            raise CredentialError(
                "mail_graph: missing required client_id/tenant_id. Configure "
                "both from the Settings > Sources page (SPEC.md §8) before "
                "sending."
            )
        self.source_id = source_id
        self.client_id = client_id
        self.tenant_id = tenant_id
        self.token_cache_path = Path(token_cache_path)
        self._injected_client = http_client
        self.manifest = PluginManifest(
            name="mail_graph",
            version="0.1.0",
            protocol_version=PROTOCOL_VERSION,
            reactions=ReactionSupport.none,
            fixed_reactions=[],
            voice_attachments=True,
            read_cursor=True,
        )

    def _client(self) -> httpx.AsyncClient:
        return self._injected_client or httpx.AsyncClient(base_url=GRAPH_BASE, timeout=30)

    async def _headers(self) -> dict:
        token = await asyncio.to_thread(
            acquire_token_silent,
            self.client_id,
            self.tenant_id,
            self.token_cache_path,
            ["Mail.Read", "Mail.Send"],
        )
        return {"Authorization": f"Bearer {token}"}

    async def _create_reply_draft(
        self, client: httpx.AsyncClient, headers: dict, reply_to_external_id: str, text: str
    ) -> str:
        resp = await client.post(f"/me/messages/{reply_to_external_id}/createReply", headers=headers)
        resp.raise_for_status()
        draft_id = resp.json()["id"]
        resp = await client.patch(
            f"/me/messages/{draft_id}",
            headers=headers,
            json={"body": {"contentType": "text", "content": text}},
        )
        resp.raise_for_status()
        return draft_id

    async def send_reply(self, thread_key: str, text: str, reply_to_external_id: str | None) -> str:
        if not reply_to_external_id:
            raise ValueError(
                "mail_graph: send_reply requires reply_to_external_id (the "
                "Graph message id being replied to) — composing cold "
                "outbound mail is out of scope."
            )
        headers = await self._headers()
        client = self._client()
        owns = self._injected_client is None
        try:
            draft_id = await self._create_reply_draft(client, headers, reply_to_external_id, text)
            resp = await client.post(f"/me/messages/{draft_id}/send", headers=headers)
            resp.raise_for_status()
            return draft_id
        finally:
            if owns:
                await client.aclose()

    async def send_voice(self, thread_key: str, audio_path: str, reply_to_external_id: str | None) -> str:
        if not reply_to_external_id:
            raise ValueError(
                "mail_graph: send_voice requires reply_to_external_id, same "
                "as send_reply."
            )
        headers = await self._headers()
        client = self._client()
        owns = self._injected_client is None
        try:
            draft_id = await self._create_reply_draft(
                client, headers, reply_to_external_id, "Voice message attached."
            )
            content_b64 = base64.b64encode(Path(audio_path).read_bytes()).decode()
            resp = await client.post(
                f"/me/messages/{draft_id}/attachments",
                headers=headers,
                json={
                    "@odata.type": "#microsoft.graph.fileAttachment",
                    "name": Path(audio_path).name,
                    "contentBytes": content_b64,
                },
            )
            resp.raise_for_status()
            resp = await client.post(f"/me/messages/{draft_id}/send", headers=headers)
            resp.raise_for_status()
            return draft_id
        finally:
            if owns:
                await client.aclose()

    async def add_reaction(self, message_external_id: str, emoji: str) -> None:
        raise NotImplementedError(
            "mail_graph: reactions are not supported (manifest.reactions == "
            "ReactionSupport.none) — Graph mail messages have no reaction "
            "concept."
        )

    async def remove_reaction(self, message_external_id: str, emoji: str) -> None:
        raise NotImplementedError(
            "mail_graph: reactions are not supported (manifest.reactions == "
            "ReactionSupport.none) — Graph mail messages have no reaction "
            "concept."
        )

    async def mark_read(self, thread_key: str, up_to_external_id: str) -> None:
        headers = await self._headers()
        client = self._client()
        owns = self._injected_client is None
        try:
            resp = await client.patch(
                f"/me/messages/{up_to_external_id}", headers=headers, json={"isRead": True}
            )
            resp.raise_for_status()
        finally:
            if owns:
                await client.aclose()
