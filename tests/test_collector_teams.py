"""Unit tests for TeamsCollector (mocked httpx transport + monkeypatched MSAL
token acquisition — no live Microsoft Graph API or device-code login is used
or required)."""

from __future__ import annotations

import httpx
import pytest

from quietdesk.collectors import mail_graph, teams
from quietdesk.collectors.base import CredentialError
from quietdesk.collectors.teams import TeamsCollector


@pytest.mark.asyncio
async def test_missing_client_id_raises_credential_error():
    with pytest.raises(CredentialError):
        TeamsCollector(client_id="", tenant_id="t", token_cache_path="/tmp/x.json")


def _empty(path_suffix_map: dict[str, dict]):
    """Build a MockTransport handler that returns each configured JSON body
    for an exact path match, and an empty `{"value": []}` page for anything
    else reachable during a poll (teams/channels/chats not explicitly wired)."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path in path_suffix_map:
            body = path_suffix_map[path]
            if isinstance(body, list):
                # sequential responses for repeated calls to the same path (pagination)
                return body.pop(0)
            return httpx.Response(200, json=body)
        return httpx.Response(200, json={"value": []})

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_poll_maps_chat_message(monkeypatch, tmp_path):
    monkeypatch.setattr(teams, "acquire_token_silent", lambda *a, **k: "tok-123")

    chats_page = {"value": [{"id": "19:chat1@thread.v2", "chatType": "oneOnOne"}]}
    messages_page = {
        "value": [
            {
                "id": "1622853091207",
                "replyToId": None,
                "chatId": "19:chat1@thread.v2",
                "createdDateTime": "2026-07-17T10:00:00Z",
                "lastEditedDateTime": None,
                "webUrl": "https://teams.microsoft.com/l/message/1",
                "from": {
                    "application": None,
                    "device": None,
                    "user": {"id": "user-1", "displayName": "Robin Kline", "userIdentityType": "aadUser"},
                },
                "body": {"contentType": "text", "content": "Hello world"},
                "attachments": [],
                "reactions": [
                    {
                        "reactionType": "like",
                        "createdDateTime": "2026-07-17T10:05:00Z",
                        "user": {"application": None, "device": None, "user": {"id": "user-2", "displayName": "Bob"}},
                    },
                    {
                        "reactionType": "like",
                        "createdDateTime": "2026-07-17T10:06:00Z",
                        "user": {"application": None, "device": None, "user": {"id": "user-3", "displayName": "Ann"}},
                    },
                ],
            }
        ]
    }

    transport = _empty(
        {
            "/v1.0/me/chats": chats_page,
            "/v1.0/chats/19:chat1@thread.v2/messages": messages_page,
        }
    )
    http_client = httpx.AsyncClient(transport=transport, base_url=teams.GRAPH_BASE)

    collector = TeamsCollector(
        client_id="cid", tenant_id="tid", token_cache_path=tmp_path / "cache.json", http_client=http_client
    )
    messages = await collector.poll()
    await http_client.aclose()

    assert len(messages) == 1
    msg = messages[0]
    assert msg.external_id == "chat:19:chat1@thread.v2:1622853091207"
    assert msg.thread_key == "19:chat1@thread.v2"
    assert msg.author == "user-1"
    assert msg.author_display == "Robin Kline"
    assert msg.text == "Hello world"
    assert msg.deep_link == "https://teams.microsoft.com/l/message/1"
    assert msg.reply_to_external_id is None
    assert len(msg.reactions) == 1
    assert msg.reactions[0].emoji == "like"
    assert sorted(msg.reactions[0].authors) == ["user-2", "user-3"]
    assert msg.reactions[0].count == 2


@pytest.mark.asyncio
async def test_poll_maps_channel_message_with_reply(monkeypatch, tmp_path):
    monkeypatch.setattr(teams, "acquire_token_silent", lambda *a, **k: "tok-123")

    teams_page = {"value": [{"id": "team-1", "displayName": "Contoso Team"}]}
    channels_page = {"value": [{"id": "19:chan1@thread.tacv2", "displayName": "General"}]}
    messages_page = {
        "value": [
            {
                "id": "root-msg",
                "replyToId": None,
                "chatId": None,
                "channelIdentity": {"teamId": "team-1", "channelId": "19:chan1@thread.tacv2"},
                "createdDateTime": "2026-07-17T09:00:00Z",
                "lastEditedDateTime": None,
                "webUrl": "https://teams.microsoft.com/l/message/root",
                "from": {
                    "application": None,
                    "device": None,
                    "user": {"id": "user-1", "displayName": "Robin Kline"},
                },
                "body": {"contentType": "html", "content": "Root message"},
                "attachments": [],
                "reactions": [],
            },
            {
                "id": "reply-msg",
                "replyToId": "root-msg",
                "chatId": None,
                "channelIdentity": {"teamId": "team-1", "channelId": "19:chan1@thread.tacv2"},
                "createdDateTime": "2026-07-17T09:05:00Z",
                "lastEditedDateTime": None,
                "webUrl": "https://teams.microsoft.com/l/message/reply",
                "from": {
                    "application": None,
                    "device": None,
                    "user": {"id": "user-2", "displayName": "Jane Smith"},
                },
                "body": {"contentType": "text", "content": "A reply"},
                "attachments": [],
                "reactions": [],
            },
        ]
    }

    transport = _empty(
        {
            "/v1.0/me/joinedTeams": teams_page,
            "/v1.0/teams/team-1/channels": channels_page,
            "/v1.0/teams/team-1/channels/19:chan1@thread.tacv2/messages": messages_page,
        }
    )
    http_client = httpx.AsyncClient(transport=transport, base_url=teams.GRAPH_BASE)

    collector = TeamsCollector(
        client_id="cid", tenant_id="tid", token_cache_path=tmp_path / "cache.json", http_client=http_client
    )
    messages = await collector.poll()
    await http_client.aclose()

    by_id = {m.external_id: m for m in messages}
    root = by_id["channel:team-1:19:chan1@thread.tacv2:root-msg"]
    reply = by_id["channel:team-1:19:chan1@thread.tacv2:reply-msg"]

    assert root.thread_key == "19:chan1@thread.tacv2:root-msg"
    assert reply.thread_key == "19:chan1@thread.tacv2:root-msg"
    assert reply.reply_to_external_id == "channel:team-1:19:chan1@thread.tacv2:root-msg"
    assert root.author == "user-1"
    assert reply.text == "A reply"


@pytest.mark.asyncio
async def test_poll_sends_bearer_auth_header(monkeypatch, tmp_path):
    monkeypatch.setattr(teams, "acquire_token_silent", lambda *a, **k: "tok-secret")

    seen_auth_headers = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth_headers.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"value": []})

    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(transport=transport, base_url=teams.GRAPH_BASE)

    collector = TeamsCollector(
        client_id="cid", tenant_id="tid", token_cache_path=tmp_path / "cache.json", http_client=http_client
    )
    messages = await collector.poll()
    await http_client.aclose()

    assert messages == []
    assert len(seen_auth_headers) >= 2  # at least /me/chats and /me/joinedTeams
    assert all(h == "Bearer tok-secret" for h in seen_auth_headers)


@pytest.mark.asyncio
async def test_poll_follows_odata_next_link_for_chats(monkeypatch, tmp_path):
    monkeypatch.setattr(teams, "acquire_token_silent", lambda *a, **k: "tok-123")

    chats_page1 = {
        "value": [{"id": "chat-a"}],
        "@odata.nextLink": "https://graph.microsoft.com/v1.0/me/chats?$skiptoken=abc",
    }
    chats_page2 = {"value": [{"id": "chat-b"}]}

    def message_for(chat_id: str, msg_id: str) -> dict:
        return {
            "id": msg_id,
            "replyToId": None,
            "createdDateTime": "2026-07-17T10:00:00Z",
            "lastEditedDateTime": None,
            "webUrl": None,
            "from": {"application": None, "device": None, "user": {"id": "u", "displayName": "U"}},
            "body": {"contentType": "text", "content": "hi"},
            "attachments": [],
            "reactions": [],
        }

    calls = {"chats": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1.0/me/chats":
            calls["chats"] += 1
            return httpx.Response(200, json=chats_page1 if calls["chats"] == 1 else chats_page2)
        if path == "/v1.0/chats/chat-a/messages":
            return httpx.Response(200, json={"value": [message_for("chat-a", "m1")]})
        if path == "/v1.0/chats/chat-b/messages":
            return httpx.Response(200, json={"value": [message_for("chat-b", "m2")]})
        return httpx.Response(200, json={"value": []})

    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(transport=transport, base_url=teams.GRAPH_BASE)

    collector = TeamsCollector(
        client_id="cid", tenant_id="tid", token_cache_path=tmp_path / "cache.json", http_client=http_client
    )
    messages = await collector.poll()
    await http_client.aclose()

    assert calls["chats"] == 2
    assert {m.external_id for m in messages} == {"chat:chat-a:m1", "chat:chat-b:m2"}


@pytest.mark.asyncio
async def test_poll_raises_on_expired_token_http_error(monkeypatch, tmp_path):
    """401 from Graph (e.g. a token that MSAL's cache considered valid but
    the server has since revoked) must propagate loudly, same as
    mail_graph's `resp.raise_for_status()` — never swallowed into an empty
    poll result."""
    monkeypatch.setattr(teams, "acquire_token_silent", lambda *a, **k: "tok-expired")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"code": "InvalidAuthenticationToken"}})

    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(transport=transport, base_url=teams.GRAPH_BASE)

    collector = TeamsCollector(
        client_id="cid", tenant_id="tid", token_cache_path=tmp_path / "cache.json", http_client=http_client
    )

    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        await collector.poll()
    await http_client.aclose()

    assert exc_info.value.response.status_code == 401


def test_acquire_token_silent_is_reused_from_mail_graph():
    """TeamsCollector must not duplicate MSAL token-cache handling —
    it imports the same helper mail_graph.py defines."""
    assert teams.acquire_token_silent is mail_graph.acquire_token_silent
