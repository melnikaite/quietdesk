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
from quietdesk.models import MentionKind

ME_RESPONSE = {
    "id": "me-user-1",
    "displayName": "Me Example",
    "mail": "me@example.com",
    "userPrincipalName": "me@example.com",
}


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


def _mock_transport(inbox_page, attachments_by_message=None, me_response=None):
    attachments_by_message = attachments_by_message or {}
    me_response = me_response if me_response is not None else ME_RESPONSE

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1.0/me":
            return httpx.Response(200, json=me_response)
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
    transport = _mock_transport(inbox_page)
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
    # no toRecipients/ccRecipients in this fixture -> identity resolved but no match
    assert msg.mentions_me == MentionKind.none
    assert msg.from_me is False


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
        if request.url.path == "/v1.0/me":
            return httpx.Response(200, json=ME_RESPONSE)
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


def _message(msg_id="msg-1", *, from_addr="bob@example.com", to=None, cc=None):
    return {
        "id": msg_id,
        "conversationId": f"conv-{msg_id}",
        "subject": "Hello",
        "from": {"emailAddress": {"name": "Bob", "address": from_addr}},
        "toRecipients": [{"emailAddress": {"address": a}} for a in (to or [])],
        "ccRecipients": [{"emailAddress": {"address": a}} for a in (cc or [])],
        "receivedDateTime": "2026-07-17T10:00:00Z",
        "bodyPreview": "Hi there",
        "body": {"contentType": "text", "content": "Hi there full body"},
        "webLink": "https://outlook.office.com/mail/id/" + msg_id,
        "hasAttachments": False,
    }


@pytest.mark.asyncio
async def test_whoami_calls_me_and_caches(monkeypatch, tmp_path):
    monkeypatch.setattr(mail_graph, "acquire_token_silent", lambda *a, **k: "tok-123")

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1.0/me"
        calls["n"] += 1
        return httpx.Response(200, json=ME_RESPONSE)

    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(transport=transport, base_url=mail_graph.GRAPH_BASE)

    collector = GraphMailCollector(
        client_id="cid", tenant_id="tid", token_cache_path=tmp_path / "cache.json", http_client=http_client
    )

    identity = await collector.whoami()
    identity_again = await collector.whoami()
    await http_client.aclose()

    assert identity.external_id == "me-user-1"
    assert identity.display_name == "Me Example"
    assert identity.handles == ["me@example.com", "me@example.com"]
    assert identity_again is identity
    assert calls["n"] == 1  # cached, not re-fetched


@pytest.mark.asyncio
async def test_poll_resolves_identity_once_across_pages(monkeypatch, tmp_path):
    monkeypatch.setattr(mail_graph, "acquire_token_silent", lambda *a, **k: "tok-123")

    calls = {"me": 0}

    inbox_page = {"value": [_message("m1"), _message("m2")]}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1.0/me":
            calls["me"] += 1
            return httpx.Response(200, json=ME_RESPONSE)
        return httpx.Response(200, json=inbox_page)

    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(transport=transport, base_url=mail_graph.GRAPH_BASE)

    collector = GraphMailCollector(
        client_id="cid", tenant_id="tid", token_cache_path=tmp_path / "cache.json", http_client=http_client
    )
    await collector.poll()
    await collector.poll()
    await http_client.aclose()

    assert calls["me"] == 1  # identity cached across polls, not re-fetched


@pytest.mark.asyncio
async def test_mentions_me_direct_when_in_to_recipients(monkeypatch, tmp_path):
    monkeypatch.setattr(mail_graph, "acquire_token_silent", lambda *a, **k: "tok-123")

    inbox_page = {"value": [_message(to=["me@example.com"])]}
    transport = _mock_transport(inbox_page)
    http_client = httpx.AsyncClient(transport=transport, base_url=mail_graph.GRAPH_BASE)

    collector = GraphMailCollector(
        client_id="cid", tenant_id="tid", token_cache_path=tmp_path / "cache.json", http_client=http_client
    )
    messages = await collector.poll()
    await http_client.aclose()

    assert messages[0].mentions_me == MentionKind.direct


@pytest.mark.asyncio
async def test_mentions_me_cc_when_only_in_cc_recipients(monkeypatch, tmp_path):
    monkeypatch.setattr(mail_graph, "acquire_token_silent", lambda *a, **k: "tok-123")

    inbox_page = {"value": [_message(to=["someone-else@example.com"], cc=["me@example.com"])]}
    transport = _mock_transport(inbox_page)
    http_client = httpx.AsyncClient(transport=transport, base_url=mail_graph.GRAPH_BASE)

    collector = GraphMailCollector(
        client_id="cid", tenant_id="tid", token_cache_path=tmp_path / "cache.json", http_client=http_client
    )
    messages = await collector.poll()
    await http_client.aclose()

    assert messages[0].mentions_me == MentionKind.cc


@pytest.mark.asyncio
async def test_mentions_me_none_when_absent_from_to_and_cc(monkeypatch, tmp_path):
    monkeypatch.setattr(mail_graph, "acquire_token_silent", lambda *a, **k: "tok-123")

    inbox_page = {"value": [_message(to=["someone-else@example.com"], cc=["another@example.com"])]}
    transport = _mock_transport(inbox_page)
    http_client = httpx.AsyncClient(transport=transport, base_url=mail_graph.GRAPH_BASE)

    collector = GraphMailCollector(
        client_id="cid", tenant_id="tid", token_cache_path=tmp_path / "cache.json", http_client=http_client
    )
    messages = await collector.poll()
    await http_client.aclose()

    assert messages[0].mentions_me == MentionKind.none


@pytest.mark.asyncio
async def test_from_me_true_when_from_matches_mailbox(monkeypatch, tmp_path):
    monkeypatch.setattr(mail_graph, "acquire_token_silent", lambda *a, **k: "tok-123")

    inbox_page = {"value": [_message(from_addr="me@example.com", to=["someone@example.com"])]}
    transport = _mock_transport(inbox_page)
    http_client = httpx.AsyncClient(transport=transport, base_url=mail_graph.GRAPH_BASE)

    collector = GraphMailCollector(
        client_id="cid", tenant_id="tid", token_cache_path=tmp_path / "cache.json", http_client=http_client
    )
    messages = await collector.poll()
    await http_client.aclose()

    assert messages[0].from_me is True


@pytest.mark.asyncio
async def test_from_me_false_when_from_does_not_match(monkeypatch, tmp_path):
    monkeypatch.setattr(mail_graph, "acquire_token_silent", lambda *a, **k: "tok-123")

    inbox_page = {"value": [_message(from_addr="bob@example.com", to=["me@example.com"])]}
    transport = _mock_transport(inbox_page)
    http_client = httpx.AsyncClient(transport=transport, base_url=mail_graph.GRAPH_BASE)

    collector = GraphMailCollector(
        client_id="cid", tenant_id="tid", token_cache_path=tmp_path / "cache.json", http_client=http_client
    )
    messages = await collector.poll()
    await http_client.aclose()

    assert messages[0].from_me is False
