"""Unit tests for GmailImapCollector (mocked imaplib.IMAP4_SSL — no live
IMAP server is used or required)."""

from __future__ import annotations

from email.message import EmailMessage
from email.utils import formatdate
from unittest.mock import MagicMock

import pytest

from quietdesk.collectors.base import CredentialError
from quietdesk.collectors.mail_imap import GmailImapCollector, normalize_subject


def build_raw_message(
    message_id="<abc@example.com>",
    subject="Hello",
    from_addr="Alice <alice@example.com>",
    references=None,
    in_reply_to=None,
    body="Hi there",
    audio_attachment=False,
) -> bytes:
    msg = EmailMessage()
    msg["Message-ID"] = message_id
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["Date"] = formatdate(localtime=True)
    if references:
        msg["References"] = references
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    msg.set_content(body)
    if audio_attachment:
        msg.add_attachment(b"FAKEAUDIO", maintype="audio", subtype="ogg", filename="voice.ogg")
    return msg.as_bytes()


class FakeImapConnection:
    """Stands in for imaplib.IMAP4_SSL: records calls, returns a fixed set
    of UIDs from search, and the corresponding raw message from fetch."""

    def __init__(self, messages_by_uid: dict[bytes, bytes]):
        self.messages_by_uid = messages_by_uid
        self.calls: list[tuple] = []
        self.select_args = None

    def select(self, mailbox, readonly=False):
        self.select_args = (mailbox, readonly)
        return ("OK", [b"1"])

    def uid(self, command, *args):
        self.calls.append((command, args))
        if command == "search":
            return ("OK", [b" ".join(self.messages_by_uid.keys())])
        if command == "fetch":
            target_uid = args[0]
            raw = self.messages_by_uid[target_uid]
            fetch_spec = args[1] if len(args) > 1 else ""
            if "HEADER" in fetch_spec:
                # Header-only fetch used by the sender's lookup — not
                # exercised by the collector, included for completeness.
                raw = raw
            return ("OK", [(b"1 (UID 1 FLAGS () BODY[] {%d}" % len(raw), raw), b")"])
        if command == "store":
            return ("OK", [b"1 (FLAGS (\\Seen))"])
        raise AssertionError(f"unexpected uid command {command}")

    def close(self):
        pass

    def logout(self):
        pass


@pytest.mark.asyncio
async def test_missing_host_raises_credential_error():
    with pytest.raises(CredentialError):
        GmailImapCollector(host="", username="u", app_password="p", connection=MagicMock())


@pytest.mark.asyncio
async def test_missing_credentials_raise_credential_error():
    with pytest.raises(CredentialError):
        GmailImapCollector(host="imap.gmail.com", username="", app_password="", connection=MagicMock())


@pytest.mark.asyncio
async def test_manifest_matches_spec():
    conn = FakeImapConnection({b"1": build_raw_message()})
    collector = GmailImapCollector(host="imap.gmail.com", username="u", app_password="p", connection=conn)
    assert collector.manifest.reactions.value == "none"
    assert collector.manifest.read_cursor is True


@pytest.mark.asyncio
async def test_basic_message_mapping_and_body_peek_used():
    conn = FakeImapConnection({b"1": build_raw_message()})
    collector = GmailImapCollector(host="imap.gmail.com", username="u", app_password="p", connection=conn)

    messages = await collector.poll()

    assert len(messages) == 1
    msg = messages[0]
    assert msg.external_id == "abc@example.com"
    assert msg.author == "alice@example.com"
    assert msg.author_display == "Alice"
    assert msg.text.strip() == "Hi there"
    assert msg.reactions == []

    # select() must be called readonly, and fetch must request BODY.PEEK[]
    # (never plain BODY[]/RFC822, which would set \Seen).
    assert conn.select_args == ("INBOX", True)
    fetch_calls = [c for c in conn.calls if c[0] == "fetch"]
    assert fetch_calls, "expected at least one fetch call"
    assert "BODY.PEEK[]" in fetch_calls[0][1][1]


@pytest.mark.asyncio
async def test_thread_key_from_references_header():
    raw = build_raw_message(
        message_id="<child@example.com>",
        references="<root@example.com> <mid@example.com>",
        in_reply_to="<mid@example.com>",
    )
    conn = FakeImapConnection({b"1": raw})
    collector = GmailImapCollector(host="imap.gmail.com", username="u", app_password="p", connection=conn)

    messages = await collector.poll()

    assert messages[0].thread_key == "msgid:root@example.com"
    assert messages[0].reply_to_external_id == "mid@example.com"


@pytest.mark.asyncio
async def test_thread_key_falls_back_to_subject_when_no_references():
    raw = build_raw_message(message_id="<no-refs@example.com>", subject="Re: Project X")
    conn = FakeImapConnection({b"1": raw})
    collector = GmailImapCollector(host="imap.gmail.com", username="u", app_password="p", connection=conn)

    messages = await collector.poll()

    assert messages[0].thread_key == f"subject:{normalize_subject('Re: Project X')}"
    assert normalize_subject("Re: Project X") == "project x"
    assert normalize_subject("Fwd: Re: Project X") == "project x"


@pytest.mark.asyncio
async def test_audio_attachment_downloaded(tmp_path):
    raw = build_raw_message(audio_attachment=True)
    conn = FakeImapConnection({b"1": raw})
    collector = GmailImapCollector(
        host="imap.gmail.com", username="u", app_password="p", connection=conn, media_dir=tmp_path
    )

    messages = await collector.poll()

    attachments = messages[0].attachments
    assert len(attachments) == 1
    assert attachments[0].kind == "audio"
    assert attachments[0].local_path is not None
    saved = tmp_path / f"mail_1_{'voice.ogg'}"
    assert saved.exists()
    assert saved.read_bytes() == b"FAKEAUDIO"


@pytest.mark.asyncio
async def test_deep_link_documents_macos_only_scheme():
    conn = FakeImapConnection({b"1": build_raw_message(message_id="<abc@example.com>")})
    collector = GmailImapCollector(host="imap.gmail.com", username="u", app_password="p", connection=conn)

    messages = await collector.poll()

    assert messages[0].deep_link.startswith("message://")
