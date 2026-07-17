"""Unit tests for outbox/senders.py — Sender protocol implementations for
all four sources, against mocked underlying clients. No live Slack/Telegram/
IMAP/SMTP/Graph endpoint is used or required."""

from __future__ import annotations

from email.message import EmailMessage
from email.utils import formatdate

import httpx
import pytest

from quietdesk.collectors.base import CredentialError
from quietdesk.collectors import mail_graph
from quietdesk.outbox.senders import (
    GmailImapSender,
    GraphMailSender,
    SlackSender,
    TelegramSender,
)


# --- Slack -------------------------------------------------------------------


class FakeSlackClient:
    def __init__(self):
        self.calls = []

    def chat_postMessage(self, *, channel, text, thread_ts=None):
        self.calls.append(("chat_postMessage", channel, text, thread_ts))
        return {"ts": "1700000000.000999", "ok": True}

    def files_upload_v2(self, *, channel, file, thread_ts=None):
        self.calls.append(("files_upload_v2", channel, file, thread_ts))
        return {"file": {"id": "F123", "shares": {"public": {channel: [{"ts": "1700000000.000888"}]}}}}

    def reactions_add(self, *, channel, name, timestamp):
        self.calls.append(("reactions_add", channel, name, timestamp))
        return {"ok": True}

    def reactions_remove(self, *, channel, name, timestamp):
        self.calls.append(("reactions_remove", channel, name, timestamp))
        return {"ok": True}

    def conversations_mark(self, *, channel, ts):
        self.calls.append(("conversations_mark", channel, ts))
        return {"ok": True}


@pytest.mark.asyncio
async def test_slack_missing_token_raises():
    with pytest.raises(CredentialError):
        SlackSender(token="", client=FakeSlackClient())


@pytest.mark.asyncio
async def test_slack_send_reply_sets_thread_ts():
    client = FakeSlackClient()
    sender = SlackSender(token="xoxp-test", client=client)

    result = await sender.send_reply("C1:1700000000.000001", "hello", None)

    assert result == "C1:1700000000.000999"
    assert client.calls == [("chat_postMessage", "C1", "hello", "1700000000.000001")]


@pytest.mark.asyncio
async def test_slack_send_reply_segmented_pseudo_thread_has_no_thread_ts():
    client = FakeSlackClient()
    sender = SlackSender(token="xoxp-test", client=client)

    await sender.send_reply("C1:seg:1700000000.000001", "hello", None)

    assert client.calls[0] == ("chat_postMessage", "C1", "hello", None)


@pytest.mark.asyncio
async def test_slack_add_and_remove_reaction():
    client = FakeSlackClient()
    sender = SlackSender(token="xoxp-test", client=client)

    await sender.add_reaction("C1:1700000000.000001", ":thumbsup:")
    await sender.remove_reaction("C1:1700000000.000001", ":thumbsup:")

    assert ("reactions_add", "C1", "thumbsup", "1700000000.000001") in client.calls
    assert ("reactions_remove", "C1", "thumbsup", "1700000000.000001") in client.calls


@pytest.mark.asyncio
async def test_slack_mark_read_calls_conversations_mark():
    client = FakeSlackClient()
    sender = SlackSender(token="xoxp-test", client=client)

    await sender.mark_read("C1:1700000000.000001", "C1:1700000005.000002")

    assert ("conversations_mark", "C1", "1700000005.000002") in client.calls


@pytest.mark.asyncio
async def test_slack_send_voice_uses_files_upload_v2():
    client = FakeSlackClient()
    sender = SlackSender(token="xoxp-test", client=client)

    result = await sender.send_voice("C1:1700000000.000001", "/tmp/voice.ogg", None)

    assert result == "C1:1700000000.000888"
    assert client.calls[0][0] == "files_upload_v2"


# --- Telegram -----------------------------------------------------------------


class FakeSentMessage:
    def __init__(self, id):
        self.id = id


class FakeTelegramClient:
    def __init__(self):
        self.calls = []
        self._connected = False

    def is_connected(self):
        return self._connected

    async def connect(self):
        self._connected = True

    async def is_user_authorized(self):
        return True

    async def send_message(self, dialog_id, text, reply_to=None):
        self.calls.append(("send_message", dialog_id, text, reply_to))
        return FakeSentMessage(id=999)

    async def send_file(self, dialog_id, file, voice_note=False, reply_to=None):
        self.calls.append(("send_file", dialog_id, file, voice_note, reply_to))
        return FakeSentMessage(id=1000)

    async def get_input_entity(self, dialog_id):
        return f"peer:{dialog_id}"

    async def __call__(self, request):
        self.calls.append(("raw_request", request))
        return None

    async def send_read_acknowledge(self, dialog_id, max_id=None):
        self.calls.append(("send_read_acknowledge", dialog_id, max_id))


@pytest.mark.asyncio
async def test_telegram_missing_credentials_raise():
    with pytest.raises(CredentialError):
        TelegramSender(api_id=0, api_hash="", session_path="x", client=FakeTelegramClient())


@pytest.mark.asyncio
async def test_telegram_send_reply():
    client = FakeTelegramClient()
    sender = TelegramSender(api_id=1, api_hash="hash", session_path="x", client=client)

    result = await sender.send_reply("42", "hi", "42:5")

    assert result == "42:999"
    assert ("send_message", 42, "hi", 5) in client.calls


@pytest.mark.asyncio
async def test_telegram_send_voice_uses_voice_note_flag():
    client = FakeTelegramClient()
    sender = TelegramSender(api_id=1, api_hash="hash", session_path="x", client=client)

    result = await sender.send_voice("42", "/tmp/voice.ogg", None)

    assert result == "42:1000"
    assert ("send_file", 42, "/tmp/voice.ogg", True, None) in client.calls


@pytest.mark.asyncio
async def test_telegram_mark_read_calls_send_read_acknowledge():
    client = FakeTelegramClient()
    sender = TelegramSender(api_id=1, api_hash="hash", session_path="x", client=client)

    await sender.mark_read("42", "42:7")

    assert ("send_read_acknowledge", 42, 7) in client.calls


@pytest.mark.asyncio
async def test_telegram_add_reaction_sends_raw_request():
    client = FakeTelegramClient()
    sender = TelegramSender(api_id=1, api_hash="hash", session_path="x", client=client)

    await sender.add_reaction("42:7", "👍")

    raw_calls = [c for c in client.calls if c[0] == "raw_request"]
    assert len(raw_calls) == 1
    request = raw_calls[0][1]
    assert request.msg_id == 7
    assert request.reaction[0].emoticon == "👍"


@pytest.mark.asyncio
async def test_telegram_remove_reaction_sends_empty_reaction_list():
    client = FakeTelegramClient()
    sender = TelegramSender(api_id=1, api_hash="hash", session_path="x", client=client)

    await sender.remove_reaction("42:7", "👍")

    request = [c for c in client.calls if c[0] == "raw_request"][0][1]
    assert request.reaction == []


# --- Mail (IMAP + SMTP) --------------------------------------------------------


def build_original_message(message_id="<orig@example.com>", subject="Hello", from_addr="bob@example.com"):
    msg = EmailMessage()
    msg["Message-ID"] = message_id
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["Date"] = formatdate(localtime=True)
    msg.set_content("original body")
    return msg.as_bytes()


class FakeImapConnection:
    def __init__(self, raw_by_uid):
        self.raw_by_uid = raw_by_uid
        self.calls = []

    def select(self, mailbox, readonly=False):
        self.calls.append(("select", mailbox, readonly))
        return ("OK", [b"1"])

    def uid(self, command, *args):
        self.calls.append((command, args))
        if command == "search":
            return ("OK", [b" ".join(self.raw_by_uid.keys())])
        if command == "fetch":
            target = args[0]
            raw = self.raw_by_uid[target]
            return ("OK", [(b"1 (UID 1 BODY[HEADER] {%d}" % len(raw), raw), b")"])
        if command == "store":
            return ("OK", [b"1 (FLAGS (\\Seen))"])
        raise AssertionError(command)

    def logout(self):
        pass


class FakeSmtpConnection:
    def __init__(self):
        self.sent = []

    def send_message(self, msg):
        self.sent.append(msg)

    def quit(self):
        pass


@pytest.mark.asyncio
async def test_mail_imap_missing_credentials_raise():
    with pytest.raises(CredentialError):
        GmailImapSender(imap_host="", smtp_host="", username="", app_password="")


@pytest.mark.asyncio
async def test_mail_imap_send_reply_requires_reply_to_external_id():
    imap = FakeImapConnection({b"1": build_original_message()})
    smtp = FakeSmtpConnection()
    sender = GmailImapSender(
        imap_host="imap.gmail.com", smtp_host="smtp.gmail.com", username="me@example.com",
        app_password="app-pw", imap_connection=imap, smtp_factory=lambda: smtp,
    )

    with pytest.raises(ValueError):
        await sender.send_reply("thread", "text", None)


@pytest.mark.asyncio
async def test_mail_imap_send_reply_builds_correct_headers_and_sends():
    imap = FakeImapConnection({b"1": build_original_message(message_id="<orig@example.com>", from_addr="bob@example.com")})
    smtp = FakeSmtpConnection()
    sender = GmailImapSender(
        imap_host="imap.gmail.com", smtp_host="smtp.gmail.com", username="me@example.com",
        app_password="app-pw", imap_connection=imap, smtp_factory=lambda: smtp,
    )

    result = await sender.send_reply("thread", "my reply text", "orig@example.com")

    assert len(smtp.sent) == 1
    sent = smtp.sent[0]
    assert sent["To"] == "bob@example.com"
    assert sent["In-Reply-To"] == "<orig@example.com>"
    assert "<orig@example.com>" in sent["References"]
    assert sent["Subject"].startswith("Re:")
    assert result  # a new Message-ID was generated and returned
    assert ("search", (None, '(HEADER Message-ID "<orig@example.com>")')) in imap.calls


@pytest.mark.asyncio
async def test_mail_imap_send_voice_attaches_audio(tmp_path):
    audio_path = tmp_path / "voice.ogg"
    audio_path.write_bytes(b"FAKEAUDIO")

    imap = FakeImapConnection({b"1": build_original_message()})
    smtp = FakeSmtpConnection()
    sender = GmailImapSender(
        imap_host="imap.gmail.com", smtp_host="smtp.gmail.com", username="me@example.com",
        app_password="app-pw", imap_connection=imap, smtp_factory=lambda: smtp,
    )

    await sender.send_voice("thread", str(audio_path), "orig@example.com")

    sent = smtp.sent[0]
    assert sent.is_multipart()
    attachment_parts = [p for p in sent.iter_attachments()]
    assert len(attachment_parts) == 1
    assert attachment_parts[0].get_content_type() == "audio/ogg"


@pytest.mark.asyncio
async def test_mail_imap_mark_read_stores_seen_flag():
    imap = FakeImapConnection({b"1": build_original_message(message_id="<orig@example.com>")})
    sender = GmailImapSender(
        imap_host="imap.gmail.com", smtp_host="smtp.gmail.com", username="me@example.com",
        app_password="app-pw", imap_connection=imap,
    )

    await sender.mark_read("thread", "orig@example.com")

    assert ("store", (b"1", "+FLAGS", "(\\Seen)")) in imap.calls


@pytest.mark.asyncio
async def test_mail_imap_reactions_raise_not_implemented():
    imap = FakeImapConnection({})
    sender = GmailImapSender(
        imap_host="imap.gmail.com", smtp_host="smtp.gmail.com", username="me@example.com",
        app_password="app-pw", imap_connection=imap,
    )

    with pytest.raises(NotImplementedError):
        await sender.add_reaction("x", "👍")
    with pytest.raises(NotImplementedError):
        await sender.remove_reaction("x", "👍")


# --- Mail (Microsoft Graph) -----------------------------------------------------


@pytest.mark.asyncio
async def test_graph_missing_credentials_raise():
    with pytest.raises(CredentialError):
        GraphMailSender(client_id="", tenant_id="t", token_cache_path="/tmp/x.json")


@pytest.mark.asyncio
async def test_graph_send_reply_requires_reply_to_external_id(tmp_path):
    sender = GraphMailSender(client_id="cid", tenant_id="tid", token_cache_path=tmp_path / "cache.json")
    with pytest.raises(ValueError):
        await sender.send_reply("thread", "text", None)


@pytest.mark.asyncio
async def test_graph_send_reply_uses_create_reply_flow(monkeypatch, tmp_path):
    from quietdesk.outbox import senders as senders_module

    monkeypatch.setattr(senders_module, "acquire_token_silent", lambda *a, **k: "tok-123")

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path == "/v1.0/me/messages/orig-id/createReply":
            return httpx.Response(201, json={"id": "draft-1"})
        if request.url.path == "/v1.0/me/messages/draft-1" and request.method == "PATCH":
            return httpx.Response(200, json={"id": "draft-1"})
        if request.url.path == "/v1.0/me/messages/draft-1/send":
            return httpx.Response(202)
        raise AssertionError(request.url.path)

    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(transport=transport, base_url=mail_graph.GRAPH_BASE)

    sender = GraphMailSender(
        client_id="cid", tenant_id="tid", token_cache_path=tmp_path / "cache.json", http_client=http_client
    )

    result = await sender.send_reply("thread", "reply text", "orig-id")
    await http_client.aclose()

    assert result == "draft-1"
    assert ("POST", "/v1.0/me/messages/orig-id/createReply") in calls
    assert ("PATCH", "/v1.0/me/messages/draft-1") in calls
    assert ("POST", "/v1.0/me/messages/draft-1/send") in calls


@pytest.mark.asyncio
async def test_graph_mark_read_patches_is_read(monkeypatch, tmp_path):
    from quietdesk.outbox import senders as senders_module

    monkeypatch.setattr(senders_module, "acquire_token_silent", lambda *a, **k: "tok-123")

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, request.content))
        return httpx.Response(200, json={"id": "msg-1", "isRead": True})

    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(transport=transport, base_url=mail_graph.GRAPH_BASE)

    sender = GraphMailSender(
        client_id="cid", tenant_id="tid", token_cache_path=tmp_path / "cache.json", http_client=http_client
    )

    await sender.mark_read("thread", "msg-1")
    await http_client.aclose()

    assert calls[0][0] == "PATCH"
    assert calls[0][1] == "/v1.0/me/messages/msg-1"
    assert b'"isRead":true' in calls[0][2]


@pytest.mark.asyncio
async def test_graph_reactions_raise_not_implemented(tmp_path):
    sender = GraphMailSender(client_id="cid", tenant_id="tid", token_cache_path=tmp_path / "cache.json")
    with pytest.raises(NotImplementedError):
        await sender.add_reaction("x", "👍")
    with pytest.raises(NotImplementedError):
        await sender.remove_reaction("x", "👍")
