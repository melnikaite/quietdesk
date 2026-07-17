"""Unit tests for GraphMailCollector (mocked httpx transport + monkeypatched
MSAL token acquisition — no live Microsoft Graph API or device-code login
is used or required)."""

from __future__ import annotations

import base64

import httpx
import pytest

from quietdesk.collectors import mail_graph
from quietdesk.collectors.base import CredentialError
from quietdesk.collectors.mail_graph import GraphMailCollector, acquire_token_silent


@pytest.mark.asyncio
async def test_missing_client_id_raises_credential_error():
    with pytest.raises(CredentialError):
        GraphMailCollector(client_id="", tenant_id="t", token_cache_path="/tmp/x.json")


def test_acquire_token_silent_raises_without_cached_account(tmp_path, monkeypatch):
    class FakeApp:
        def get_accounts(self):
            return []

    monkeypatch.setattr(mail_graph.msal, "PublicClientApplication", lambda *a, **k: FakeApp())

    with pytest.raises(CredentialError, match="auth_graph"):
        acquire_token_silent("client", "tenant", tmp_path / "cache.json")


def test_acquire_token_silent_raises_on_expired_token(tmp_path, monkeypatch):
    class FakeApp:
        def get_accounts(self):
            return [{"username": "me@example.com"}]

        def acquire_token_silent(self, scopes, account):
            return {"error": "invalid_grant", "error_description": "expired"}

    monkeypatch.setattr(mail_graph.msal, "PublicClientApplication", lambda *a, **k: FakeApp())

    with pytest.raises(CredentialError, match="expired"):
        acquire_token_silent("client", "tenant", tmp_path / "cache.json")


def test_acquire_token_silent_returns_token(tmp_path, monkeypatch):
    class FakeApp:
        def get_accounts(self):
            return [{"username": "me@example.com"}]

        def acquire_token_silent(self, scopes, account):
            return {"access_token": "tok-123"}

    monkeypatch.setattr(mail_graph.msal, "PublicClientApplication", lambda *a, **k: FakeApp())

    token = acquire_token_silent("client", "tenant", tmp_path / "cache.json")
    assert token == "tok-123"


def _mock_transport(inbox_page, attachments_by_message=None):
    attachments_by_message = attachments_by_message or {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1.0/me/mailFolders/inbox/messages":
            return httpx.Response(200, json=inbox_page)
        for msg_id, attachments in attachments_by_message.items():
            if path == f"/v1.0/me/messages/{msg_id}/attachments":
                return httpx.Response(200, json={"value": attachments})
        raise AssertionError(f"unexpected request to {path}")

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_poll_maps_messages(monkeypatch, tmp_path):
    monkeypatch.setattr(mail_graph, "acquire_token_silent", lambda *a, **k: "tok-123")

    inbox_page = {
        "value": [
            {
                "id": "AAMk-msg-1",
                "conversationId": "conv-1",
                "subject": "Hello",
                "from": {"emailAddress": {"name": "Bob", "address": "bob@example.com"}},
                "receivedDateTime": "2026-07-17T10:00:00Z",
                "bodyPreview": "Hi there",
                "body": {"contentType": "text", "content": "Hi there full body"},
                "webLink": "https://outlook.office.com/mail/id/AAMk-msg-1",
                "internetMessageId": "<msg1@example.com>",
                "isRead": False,
                "hasAttachments": False,
            }
        ]
    }
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json=inbox_page)
        if request.url.path == "/v1.0/me/mailFolders/inbox/messages"
        else httpx.Response(404)
    )
    http_client = httpx.AsyncClient(transport=transport, base_url=mail_graph.GRAPH_BASE)

    collector = GraphMailCollector(
        client_id="cid", tenant_id="tid", token_cache_path=tmp_path / "cache.json", http_client=http_client
    )

    messages = await collector.poll()
    await http_client.aclose()

    assert len(messages) == 1
    msg = messages[0]
    assert msg.external_id == "AAMk-msg-1"
    assert msg.thread_key == "conv-1"
    assert msg.author == "bob@example.com"
    assert msg.author_display == "Bob"
    assert msg.text == "Hi there full body"
    assert msg.deep_link == "https://outlook.office.com/mail/id/AAMk-msg-1"
    assert msg.reactions == []


@pytest.mark.asyncio
async def test_poll_downloads_audio_attachments(monkeypatch, tmp_path):
    monkeypatch.setattr(mail_graph, "acquire_token_silent", lambda *a, **k: "tok-123")

    audio_bytes = b"FAKEAUDIODATA"
    inbox_page = {
        "value": [
            {
                "id": "msg-2",
                "conversationId": "conv-2",
                "subject": "Voice note",
                "from": {"emailAddress": {"name": "Carl", "address": "carl@example.com"}},
                "receivedDateTime": "2026-07-17T10:00:00Z",
                "bodyPreview": "",
                "body": {"contentType": "html", "content": "<p>hi</p>"},
                "webLink": "https://outlook.office.com/mail/id/msg-2",
                "hasAttachments": True,
            }
        ]
    }
    attachments = [
        {
            "name": "voice.m4a",
            "contentType": "audio/m4a",
            "contentBytes": base64.b64encode(audio_bytes).decode(),
        }
    ]
    transport = _mock_transport(inbox_page, {"msg-2": attachments})
    http_client = httpx.AsyncClient(transport=transport, base_url=mail_graph.GRAPH_BASE)

    collector = GraphMailCollector(
        client_id="cid", tenant_id="tid", token_cache_path=tmp_path / "cache.json",
        media_dir=tmp_path, http_client=http_client,
    )

    messages = await collector.poll()
    await http_client.aclose()

    assert len(messages[0].attachments) == 1
    att = messages[0].attachments[0]
    assert att.kind == "audio"
    assert att.local_path is not None
    saved = tmp_path / "graph_voice.m4a"
    assert saved.exists()
    assert saved.read_bytes() == audio_bytes

    # bodyPreview fallback used when body.contentType == "html"
    assert messages[0].text == ""


@pytest.mark.asyncio
async def test_poll_follows_odata_next_link(monkeypatch, tmp_path):
    monkeypatch.setattr(mail_graph, "acquire_token_silent", lambda *a, **k: "tok-123")

    page1 = {
        "value": [{
            "id": "m1", "conversationId": "c1", "subject": "s",
            "from": {"emailAddress": {"name": "A", "address": "a@example.com"}},
            "receivedDateTime": "2026-07-17T10:00:00Z", "bodyPreview": "p",
            "body": {"contentType": "text", "content": "p"},
            "webLink": "https://x", "hasAttachments": False,
        }],
        "@odata.nextLink": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages?$skip=1",
    }
    page2 = {
        "value": [{
            "id": "m2", "conversationId": "c2", "subject": "s2",
            "from": {"emailAddress": {"name": "B", "address": "b@example.com"}},
            "receivedDateTime": "2026-07-17T09:00:00Z", "bodyPreview": "p2",
            "body": {"contentType": "text", "content": "p2"},
            "webLink": "https://y", "hasAttachments": False,
        }],
    }

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json=page1 if calls["n"] == 1 else page2)

    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(transport=transport, base_url=mail_graph.GRAPH_BASE)

    collector = GraphMailCollector(
        client_id="cid", tenant_id="tid", token_cache_path=tmp_path / "cache.json", http_client=http_client
    )
    messages = await collector.poll()
    await http_client.aclose()

    assert {m.external_id for m in messages} == {"m1", "m2"}
    assert calls["n"] == 2
