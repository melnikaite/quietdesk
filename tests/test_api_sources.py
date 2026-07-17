"""Tests for the "add a new source instance" flow (SPEC.md §8/§12): the
direct paste-token path (`POST /api/sources`) and the Microsoft device-code
OAuth path (`POST /api/sources/oauth/start` + `.../oauth/poll`, then
`POST /api/sources` to finalize).

Follows `tests/test_web_settings.py`'s fixture pattern. Device-code HTTP
calls are mocked via `httpx.MockTransport` (this repo's established
convention, see `tests/test_collector_mail_graph.py`), injected through
`create_app(..., oauth_http_client=...)`.
"""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path

import httpx
import msal.authority as msal_authority
import pytest
from starlette.testclient import TestClient

from quietdesk.collectors.mail_graph import acquire_token_silent
from quietdesk.config import AppConfig
from quietdesk.web.app import create_app
from scripts.generate_fixtures import main as generate_fixtures_main


def _b64url(d: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")


def _fake_id_token(client_id: str, tenant_id: str, sub: str = "user-sub-123") -> str:
    now = int(time.time())
    header = _b64url({"alg": "none", "typ": "JWT"})
    payload = _b64url(
        {
            "iss": f"https://login.microsoftonline.com/{tenant_id}/v2.0",
            "aud": client_id,
            "sub": sub,
            "exp": now + 3600,
            "iat": now,
            "preferred_username": "me@example.com",
        }
    )
    return f"{header}.{payload}."


@pytest.fixture()
def client(tmp_path: Path):
    import asyncio

    db_path = tmp_path / "test.db"
    asyncio.run(generate_fixtures_main(db_path, reset=True))
    config = AppConfig(data_dir=tmp_path)
    app = create_app(config, db_path)
    with TestClient(app) as c:
        c.db_path = db_path
        c.tmp_path = tmp_path
        yield c


def _client_with_oauth_transport(tmp_path: Path, handler):
    """Builds a TestClient wired with a mocked device-code HTTP client, and
    returns (TestClient, calls) where `calls` records every outgoing request
    the handler saw (so tests can assert on the actual form-encoded params
    sent)."""
    import asyncio

    calls: list[httpx.Request] = []

    def recording_handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request)

    db_path = tmp_path / "test.db"
    asyncio.run(generate_fixtures_main(db_path, reset=True))
    config = AppConfig(data_dir=tmp_path)
    transport = httpx.MockTransport(recording_handler)
    oauth_http_client = httpx.AsyncClient(transport=transport)
    app = create_app(config, db_path, oauth_http_client=oauth_http_client)
    # Entered directly (rather than via `with`) so this helper can return a
    # ready-to-use client to each test; TestClient's lifespan (which sets up
    # app.state.db) only runs once __enter__ has executed.
    test_client = TestClient(app)
    test_client.__enter__()
    return test_client, calls


# --- POST /api/sources: paste-token path ----------------------------------


def test_post_source_slack_happy_path(client: TestClient):
    resp = client.post(
        "/api/sources",
        json={
            "kind": "slack",
            "display_name": "Enneo Slack 2",
            "config": {"token": "xoxp-abc123", "channel_ids": ["C123", "C456"]},
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["id"] == "slack:enneo-slack-2"

    sources = client.get("/api/sources").json()
    row = next(s for s in sources if s["id"] == "slack:enneo-slack-2")
    assert row["kind"] == "slack"
    assert row["display_name"] == "Enneo Slack 2"
    assert row["status"] == "ok"
    assert row["enabled"] is True

    # config_json actually landed in the sources table with the right shape.
    import sqlite3

    conn = sqlite3.connect(client.db_path)
    conn.row_factory = sqlite3.Row
    raw = conn.execute(
        "SELECT config_json FROM sources WHERE id = ?", ("slack:enneo-slack-2",)
    ).fetchone()
    conn.close()
    assert json.loads(raw["config_json"]) == {"token": "xoxp-abc123", "channel_ids": ["C123", "C456"]}


def test_post_source_explicit_id_used_verbatim(client: TestClient):
    resp = client.post(
        "/api/sources",
        json={
            "kind": "slack",
            "id": "slack:custom-id",
            "display_name": "Whatever",
            "config": {"token": "t", "channel_ids": ["C1"]},
        },
    )
    assert resp.status_code == 201
    assert resp.json()["id"] == "slack:custom-id"


def test_post_source_telegram_happy_path(client: TestClient):
    resp = client.post(
        "/api/sources",
        json={
            "kind": "telegram",
            "display_name": "My Telegram",
            "config": {
                "api_id": 12345,
                "api_hash": "hash",
                "session_path": "/home/me/.quietdesk/telegram.session",
                "dialog_ids": [111, 222],
            },
        },
    )
    assert resp.status_code == 201
    row = next(s for s in client.get("/api/sources").json() if s["id"] == resp.json()["id"])
    assert row["kind"] == "telegram"


def test_post_source_missing_required_field_400(client: TestClient):
    resp = client.post(
        "/api/sources",
        json={"kind": "slack", "display_name": "Bad Slack", "config": {"token": "t"}},
    )
    assert resp.status_code == 400
    assert "channel_ids" in resp.json()["detail"]


def test_post_source_empty_required_field_400(client: TestClient):
    resp = client.post(
        "/api/sources",
        json={
            "kind": "slack",
            "display_name": "Bad Slack",
            "config": {"token": "", "channel_ids": []},
        },
    )
    assert resp.status_code == 400
    assert "token" in resp.json()["detail"]
    assert "channel_ids" in resp.json()["detail"]


def test_post_source_kind_with_no_required_fields_map_entry_still_accepted(client: TestClient):
    # mail_imap has a real manifest but isn't in this module's hand-
    # maintained _REQUIRED_SOURCE_CONFIG_FIELDS map -- it must still be
    # accepted (consistent with GET /api/sources/kinds listing it), just
    # with no required-field validation.
    resp = client.post(
        "/api/sources",
        json={"kind": "mail_imap", "display_name": "IMAP test", "config": {"host": "imap.example.com"}},
    )
    assert resp.status_code == 201


def test_post_source_unknown_kind_400(client: TestClient):
    resp = client.post(
        "/api/sources",
        json={"kind": "carrier_pigeon", "display_name": "x", "config": {}},
    )
    assert resp.status_code == 400


def test_post_source_duplicate_id_409(client: TestClient):
    # "slack:enneo" already exists from the fixture generator.
    resp = client.post(
        "/api/sources",
        json={
            "kind": "slack",
            "id": "slack:enneo",
            "display_name": "dup",
            "config": {"token": "t", "channel_ids": ["C1"]},
        },
    )
    assert resp.status_code == 409


# --- GET /api/sources/kinds --------------------------------------------------


def test_get_source_kinds_lists_builtins(client: TestClient):
    resp = client.get("/api/sources/kinds")
    assert resp.status_code == 200
    by_kind = {k["kind"]: k for k in resp.json()}
    assert by_kind["slack"]["auth"] == "paste_token"
    assert by_kind["slack"]["required_config_fields"] == ["token", "channel_ids"]
    assert by_kind["mail_graph"]["auth"] == "oauth_device"
    assert "client_id" in by_kind["mail_graph"]["required_config_fields"]


# --- oauth/start --------------------------------------------------------------


def _devicecode_response():
    return {
        "device_code": "DC-123",
        "user_code": "ABCD-EFGH",
        "verification_uri": "https://microsoft.com/devicelogin",
        "expires_in": 900,
        "interval": 5,
        "message": "To sign in, use a web browser...",
    }


def test_oauth_start_calls_devicecode_endpoint_with_expected_params(tmp_path: Path):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/test-tenant/oauth2/v2.0/devicecode"
        body = request.read().decode()
        params = dict(p.split("=", 1) for p in body.split("&"))
        assert params["client_id"] == "cid-123"
        # scope must include the collector's own Mail.Read plus the OIDC
        # scopes needed for id_token/refresh_token (see oauth_device.py).
        from urllib.parse import unquote_plus

        scope = unquote_plus(params["scope"])
        assert "Mail.Read" in scope
        assert "openid" in scope
        assert "offline_access" in scope
        return httpx.Response(200, json=_devicecode_response())

    client, calls = _client_with_oauth_transport(tmp_path, handler)
    resp = client.post(
        "/api/sources/oauth/start",
        json={"kind": "mail_graph", "client_id": "cid-123", "tenant_id": "test-tenant"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["user_code"] == "ABCD-EFGH"
    assert body["verification_uri"] == "https://microsoft.com/devicelogin"
    assert body["interval"] == 5
    assert "flow_id" in body
    assert "device_code" not in body  # never handed to the frontend
    assert len(calls) == 1


def test_oauth_start_unknown_kind_400(tmp_path: Path):
    client, _ = _client_with_oauth_transport(tmp_path, lambda r: httpx.Response(500))
    resp = client.post(
        "/api/sources/oauth/start",
        json={"kind": "slack", "client_id": "x", "tenant_id": "common"},
    )
    assert resp.status_code == 400


# --- oauth/poll -----------------------------------------------------------


def _start_flow(client: TestClient) -> str:
    resp = client.post(
        "/api/sources/oauth/start",
        json={"kind": "mail_graph", "client_id": "cid-123", "tenant_id": "test-tenant"},
    )
    return resp.json()["flow_id"]


def test_oauth_poll_pending(tmp_path: Path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/devicecode"):
            return httpx.Response(200, json=_devicecode_response())
        return httpx.Response(400, json={"error": "authorization_pending"})

    client, _ = _client_with_oauth_transport(tmp_path, handler)
    flow_id = _start_flow(client)
    resp = client.post("/api/sources/oauth/poll", json={"flow_id": flow_id})
    assert resp.status_code == 200
    assert resp.json() == {"status": "pending"}


def test_oauth_poll_error_declined(tmp_path: Path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/devicecode"):
            return httpx.Response(200, json=_devicecode_response())
        return httpx.Response(
            400, json={"error": "authorization_declined", "error_description": "user said no"}
        )

    client, _ = _client_with_oauth_transport(tmp_path, handler)
    flow_id = _start_flow(client)
    resp = client.post("/api/sources/oauth/poll", json={"flow_id": flow_id})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "error"
    assert body["error"] == "authorization_declined"

    # the flow is discarded after a terminal error -- polling again 404s.
    resp2 = client.post("/api/sources/oauth/poll", json={"flow_id": flow_id})
    assert resp2.status_code == 404


def test_oauth_poll_unknown_flow_id_404(tmp_path: Path):
    client, _ = _client_with_oauth_transport(tmp_path, lambda r: httpx.Response(500))
    resp = client.post("/api/sources/oauth/poll", json={"flow_id": "does-not-exist"})
    assert resp.status_code == 404


def test_oauth_poll_success_writes_msal_cache_and_acquire_token_silent_reads_it_back(
    tmp_path: Path, monkeypatch
):
    """Proves real interop: the cache this endpoint writes is readable by
    `quietdesk.collectors.mail_graph.acquire_token_silent` through an
    unmodified real `msal.PublicClientApplication` + `get_accounts()` +
    `acquire_token_silent()` call chain -- only the network-dependent OIDC
    tenant-discovery step is stubbed (see oauth_device.py's module
    docstring for why a real PublicClientApplication can't be constructed
    here without a live network call otherwise)."""
    client_id = "cid-123"
    tenant_id = "test-tenant"
    id_token = _fake_id_token(client_id, tenant_id)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/devicecode"):
            return httpx.Response(200, json=_devicecode_response())
        return httpx.Response(
            200,
            json={
                "token_type": "Bearer",
                "scope": "Mail.Read profile openid email offline_access",
                "expires_in": 3599,
                "access_token": "fake-access-token",
                "refresh_token": "fake-refresh-token",
                "id_token": id_token,
            },
        )

    client, _ = _client_with_oauth_transport(tmp_path, handler)
    flow_id = _start_flow(client)

    resp = client.post("/api/sources/oauth/poll", json={"flow_id": flow_id})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "success"
    assert body["client_id"] == client_id
    assert body["tenant_id"] == tenant_id
    token_cache_path = Path(body["token_cache_path"])
    assert token_cache_path.exists()

    # Second poll on the same (now-discarded) flow_id 404s.
    assert client.post("/api/sources/oauth/poll", json={"flow_id": flow_id}).status_code == 404

    def fake_tenant_discovery(endpoint, http_client, **kwargs):
        return {
            "issuer": f"https://login.microsoftonline.com/{tenant_id}/v2.0",
            "authorization_endpoint": f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/authorize",
            "token_endpoint": f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token",
            "device_authorization_endpoint": f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/devicecode",
        }

    monkeypatch.setattr(msal_authority, "tenant_discovery", fake_tenant_discovery)

    token = acquire_token_silent(client_id, tenant_id, token_cache_path, scopes=["Mail.Read"])
    assert token == "fake-access-token"


def test_oauth_start_then_poll_then_finalize_end_to_end(tmp_path: Path):
    """Full flow: start -> poll(pending) -> poll(success) -> POST /api/sources
    finalizes -> the source appears in GET /api/sources."""
    client_id = "cid-e2e"
    tenant_id = "e2e-tenant"
    id_token = _fake_id_token(client_id, tenant_id)
    state = {"polls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/devicecode"):
            return httpx.Response(200, json=_devicecode_response())
        state["polls"] += 1
        if state["polls"] == 1:
            return httpx.Response(400, json={"error": "authorization_pending"})
        return httpx.Response(
            200,
            json={
                "token_type": "Bearer",
                "scope": "Mail.Read profile openid email offline_access",
                "expires_in": 3599,
                "access_token": "tok-e2e",
                "refresh_token": "rt-e2e",
                "id_token": id_token,
            },
        )

    client, _ = _client_with_oauth_transport(tmp_path, handler)
    start_resp = client.post(
        "/api/sources/oauth/start",
        json={"kind": "mail_graph", "client_id": client_id, "tenant_id": tenant_id},
    )
    flow_id = start_resp.json()["flow_id"]

    pending = client.post("/api/sources/oauth/poll", json={"flow_id": flow_id})
    assert pending.json() == {"status": "pending"}

    success = client.post("/api/sources/oauth/poll", json={"flow_id": flow_id})
    success_body = success.json()
    assert success_body["status"] == "success"

    create_resp = client.post(
        "/api/sources",
        json={
            "kind": "mail_graph",
            "display_name": "Work mail",
            "config": {
                "client_id": success_body["client_id"],
                "tenant_id": success_body["tenant_id"],
                "token_cache_path": success_body["token_cache_path"],
            },
        },
    )
    assert create_resp.status_code == 201
    source_id = create_resp.json()["id"]

    sources = client.get("/api/sources").json()
    row = next(s for s in sources if s["id"] == source_id)
    assert row["kind"] == "mail_graph"
    assert row["status"] == "ok"
