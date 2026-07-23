"""Gmail (or any IMAP) mail collector (SPEC.md §3).

Uses stdlib `imaplib` with `BODY.PEEK[]` — the one IMAP fetch item that
retrieves the full message *without* setting the `\\Seen` flag as a side
effect. The mailbox is also selected read-only (`select(mailbox,
readonly=True)`) as a second, belt-and-braces guarantee: even a coding
mistake elsewhere in this collector cannot flip `\\Seen`, because the
server itself refuses flag-setting commands on a read-only-selected
mailbox. Read-state here really is a per-message flag (`ReactionSupport` is
`none`, but `read_cursor` is `True`) — contrast with Slack/Telegram, whose
Sender-side `mark_read` is only ever an approximate "cursor" (mark
everything up to this message id) rather than a true per-message flag; IMAP
is the one source where the sender can set `\\Seen` on exactly the right
message (see outbox/senders.py `GmailImapSender.mark_read`).

Threading: grouped by `References`/`In-Reply-To` (root of the `References`
chain, falling back to `In-Reply-To`) when present; when both are missing or
malformed (not uncommon with real-world mail), falls back to a
subject-normalized grouping key.

Deep links: `message://<Message-ID>` only resolves in macOS Mail.app (it is
an Apple Mail internal URL scheme, not a web standard). This is implemented
as a best-effort convenience link exactly as SPEC.md §3 describes it — on
Windows/Linux (or if the user's default handler isn't Mail.app) it simply
won't open anything useful; the in-app viewer fallback mentioned in SPEC.md
is a separate, not-yet-built UI concern, not something this collector can
paper over.
"""

from __future__ import annotations

import email
import email.utils
import imaplib
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from quietdesk.collectors.base import CredentialError
from quietdesk.models import Attachment, IncomingMessage, MentionKind, PluginManifest, ReactionSupport, SourceIdentity

PROTOCOL_VERSION = "1.0"
DEFAULT_WINDOW = timedelta(days=2)
"""Re-poll window (SPEC.md §3): IMAP has no per-message edit/reaction
concept, but re-fetching a rolling window still matters here because it's
how late-arriving messages in slow-to-sync IMAP folders and this collector's
own restart-from-scratch behavior stay consistent — every poll re-searches
`SINCE <window start>`, it does not track a "last seen UID" cursor."""

_RE_SUBJECT_PREFIX = re.compile(r"^\s*(re|fwd?)\s*:\s*", re.IGNORECASE)


def normalize_subject(subject: str) -> str:
    """Strip repeated Re:/Fwd: prefixes and collapse whitespace, for the
    subject-based thread-grouping fallback."""
    s = subject or ""
    while True:
        stripped = _RE_SUBJECT_PREFIX.sub("", s)
        if stripped == s:
            break
        s = stripped
    return " ".join(s.split()).strip().lower()


def strip_message_id(value: str) -> str:
    return value.strip().strip("<>")


def _header_addresses(header_value: str | None) -> list[str]:
    if not header_value:
        return []
    return [addr.lower() for _, addr in email.utils.getaddresses([header_value]) if addr]


def compute_mentions_me(msg: email.message.Message, mailbox_address: str) -> MentionKind:
    """`direct` if the configured mailbox address is in `To`, `cc` if it's
    only in `Cc`, `none` otherwise (e.g. BCC, or a mailing list the mailbox
    subscribes to) -- same convention as mail_graph's toRecipients/
    ccRecipients check, applied to the To/Cc headers instead."""
    mailbox_address = mailbox_address.lower()
    if mailbox_address in _header_addresses(msg.get("To")):
        return MentionKind.direct
    if mailbox_address in _header_addresses(msg.get("Cc")):
        return MentionKind.cc
    return MentionKind.none


def compute_from_me(from_address: str, mailbox_address: str) -> bool:
    return bool(from_address) and from_address.lower() == mailbox_address.lower()


class GmailImapCollector:
    """Collector protocol implementation for an IMAP mailbox (Gmail by
    default, but generic enough for any IMAP host).

    `host`, `username`, `app_password` come from the source's row in the
    `sources` table (SPEC.md §8) — Gmail requires an app password (or
    OAuth2, not implemented here) since IMAP login with the account
    password alone is disabled for accounts with 2FA.
    """

    def __init__(
        self,
        host: str,
        username: str,
        app_password: str,
        *,
        mailbox: str = "INBOX",
        source_id: str = "mail_imap",
        window: timedelta = DEFAULT_WINDOW,
        media_dir: Path | None = None,
        connection: imaplib.IMAP4_SSL | None = None,
    ) -> None:
        if not host:
            raise CredentialError(
                "mail_imap: missing required IMAP host. Configure it from "
                "the Settings > Sources page (SPEC.md §8) before polling."
            )
        if not username or not app_password:
            raise CredentialError(
                "mail_imap: missing required username/app_password. Gmail "
                "requires an app-specific password (or OAuth2, not "
                "supported by this collector) — configure it from the "
                "Settings > Sources page before polling."
            )
        self.source_id = source_id
        self.host = host
        self.username = username
        self.app_password = app_password
        self.mailbox = mailbox
        self.window = window
        self.media_dir = media_dir or (Path.home() / ".quietdesk" / "media")
        self._injected_connection = connection
        self.manifest = PluginManifest(
            name="mail_imap",
            version="0.1.0",
            protocol_version=PROTOCOL_VERSION,
            reactions=ReactionSupport.none,
            fixed_reactions=[],
            voice_attachments=True,
            read_cursor=True,
            identity=True,
            platforms=["macos", "windows", "linux"],
        )

    async def whoami(self) -> SourceIdentity:
        """No live "whoami" API for IMAP -- the account's own address is
        already this collector's configured `username`, so this is a plain
        local return, no network round-trip (unlike mail_graph/teams' `/me`
        call)."""
        return SourceIdentity(external_id=self.username, display_name=None, handles=[self.username])

    def _connect(self) -> imaplib.IMAP4_SSL:
        if self._injected_connection is not None:
            return self._injected_connection
        conn = imaplib.IMAP4_SSL(self.host)
        conn.login(self.username, self.app_password)
        return conn

    async def poll(self) -> list[IncomingMessage]:
        conn = self._connect()
        owns_connection = self._injected_connection is None
        try:
            typ, _ = conn.select(self.mailbox, readonly=True)
            if typ != "OK":
                raise CredentialError(
                    f"mail_imap: could not select mailbox '{self.mailbox}' — "
                    f"check the mailbox name and account permissions."
                )

            since = (datetime.now(UTC) - self.window).strftime("%d-%b-%Y")
            typ, data = conn.uid("search", None, f'(SINCE "{since}")')
            if typ != "OK":
                raise RuntimeError(f"mail_imap: IMAP SEARCH failed: {data}")
            uids = data[0].split() if data and data[0] else []

            out: list[IncomingMessage] = []
            for uid in uids:
                raw = self._fetch_raw(conn, uid)
                if raw is None:
                    continue
                out.append(await self._map_message(uid.decode(), raw))
            return out
        finally:
            if owns_connection:
                try:
                    conn.close()
                except imaplib.IMAP4.error:
                    pass
                conn.logout()

    def _fetch_raw(self, conn: imaplib.IMAP4_SSL, uid: bytes) -> bytes | None:
        typ, msg_data = conn.uid("fetch", uid, "(BODY.PEEK[] FLAGS)")
        if typ != "OK":
            return None
        for part in msg_data:
            if isinstance(part, tuple) and len(part) == 2:
                return part[1]
        return None

    async def _map_message(self, uid: str, raw: bytes) -> IncomingMessage:
        msg = email.message_from_bytes(raw)

        message_id_header = msg.get("Message-ID")
        external_id = strip_message_id(message_id_header) if message_id_header else f"uid:{uid}"

        references = [strip_message_id(r) for r in (msg.get("References") or "").split() if r]
        in_reply_to = msg.get("In-Reply-To")
        in_reply_to = strip_message_id(in_reply_to) if in_reply_to else None

        root_id = references[0] if references else in_reply_to
        if root_id:
            thread_key = f"msgid:{root_id}"
        else:
            thread_key = f"subject:{normalize_subject(msg.get('Subject', ''))}"

        name, addr = email.utils.parseaddr(msg.get("From", ""))
        date_header = msg.get("Date")
        try:
            ts = email.utils.parsedate_to_datetime(date_header) if date_header else datetime.now(UTC)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
        except (TypeError, ValueError):
            ts = datetime.now(UTC)

        text, attachments = await self._extract_body_and_attachments(msg, uid)

        return IncomingMessage(
            source=self.source_id,
            external_id=external_id,
            thread_key=thread_key,
            author=addr or "unknown",
            author_display=name or None,
            text=text,
            ts=ts,
            edited_at=None,  # mail has no edit concept
            deep_link=self._deep_link(external_id),
            reply_to_external_id=in_reply_to,
            attachments=attachments,
            reactions=[],  # ReactionSupport.none
            mentions_me=compute_mentions_me(msg, self.username),
            from_me=compute_from_me(addr or "", self.username),
            raw={"headers": dict(msg.items())},
        )

    def _deep_link(self, message_id: str) -> str:
        """`message://<Message-ID>` — macOS Mail.app only, see module
        docstring. Not a universal deep link."""
        return f"message://{quote('<' + message_id + '>', safe='')}"

    async def _extract_body_and_attachments(
        self, msg: email.message.Message, uid: str
    ) -> tuple[str, list[Attachment]]:
        text = ""
        attachments: list[Attachment] = []

        if msg.is_multipart():
            for part in msg.walk():
                if part.is_multipart():
                    continue  # container part (multipart/mixed etc.), not content itself

                content_type = part.get_content_type()
                disposition = part.get_content_disposition()
                filename = part.get_filename()

                is_attachment = disposition == "attachment" or (filename is not None and disposition != "inline")
                if is_attachment:
                    attachments.append(await self._map_attachment(part, uid, content_type, filename))
                    continue

                if content_type == "text/plain" and not text:
                    payload = part.get_payload(decode=True)
                    if payload is not None:
                        text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        else:
            payload = msg.get_payload(decode=True)
            if payload is not None:
                text = payload.decode(msg.get_content_charset() or "utf-8", errors="replace")

        return text, attachments

    async def _map_attachment(
        self, part: email.message.Message, uid: str, content_type: str, filename: str | None
    ) -> Attachment:
        if content_type.startswith("image/"):
            kind = "image"
        elif content_type.startswith("audio/"):
            kind = "audio"
        else:
            kind = "file"

        local_path = None
        if kind == "audio":
            local_path = self._save_attachment(part, uid, filename or "audio")

        return Attachment(kind=kind, url=None, local_path=local_path, mime_type=content_type or None)

    def _save_attachment(self, part: email.message.Message, uid: str, filename: str) -> str | None:
        """SPEC.md §3: voice/audio attachments are downloaded to
        ~/.quietdesk/media/ so transcription (§9) can run centrally."""
        payload = part.get_payload(decode=True)
        if payload is None:
            return None
        self.media_dir.mkdir(parents=True, exist_ok=True)
        dest = self.media_dir / f"mail_{uid}_{filename}"
        dest.write_bytes(payload)
        return str(dest)
