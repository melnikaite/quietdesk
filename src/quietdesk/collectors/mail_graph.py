"""Microsoft Graph mail collector (SPEC.md §3).

Device-code OAuth via MSAL (`msal.PublicClientApplication`), delegated
`Mail.Read` scope, against `/me/mailFolders/inbox/messages`. Device-code
login itself is a one-shot interactive step (`scripts/auth_graph.py`) — this
collector only ever does *silent* token acquisition from the persisted MSAL
token cache; if there's no cached account yet, or the refresh token is
dead, it fails loudly (`CredentialError`) rather than trying to prompt for a
device code from inside an unattended poll loop.

Threaded by Graph's own `conversationId`. Reactions are
`ReactionSupport.none` (Graph mail messages have no reaction concept).
Reading via Graph (`GET /messages`) never changes `isRead` — that's a
separate, explicit `PATCH` (see `GraphMailSender.mark_read` in
outbox/senders.py).
"""

from __future__ import annotations

import asyncio
import base64
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import msal

from quietdesk.collectors.base import CredentialError
from quietdesk.models import Attachment, IncomingMessage, PluginManifest, ReactionSupport

PROTOCOL_VERSION = "1.0"
DEFAULT_WINDOW = timedelta(hours=48)
GRAPH_BASE = "https://graph.microsoft.com/v1.0"
SCOPES = ["Mail.Read"]

MESSAGE_SELECT = (
    "id,conversationId,subject,from,receivedDateTime,bodyPreview,body,"
    "webLink,internetMessageId,isRead,hasAttachments"
)


def build_msal_app(
    client_id: str, tenant_id: str, token_cache_path: Path
) -> tuple[msal.PublicClientApplication, msal.SerializableTokenCache]:
    """Shared by GraphMailCollector, GraphMailSender, and
    scripts/auth_graph.py so all three agree on how the token cache is
    loaded/persisted (`~/.quietdesk/graph_token_cache.json` by convention)."""
    cache = msal.SerializableTokenCache()
    if token_cache_path.exists():
        cache.deserialize(token_cache_path.read_text())
    app = msal.PublicClientApplication(
        client_id,
        authority=f"https://login.microsoftonline.com/{tenant_id}",
        token_cache=cache,
    )
    return app, cache


def acquire_token_silent(
    client_id: str,
    tenant_id: str,
    token_cache_path: Path,
    scopes: list[str] = SCOPES,
) -> str:
    """Silent-only token acquisition — never triggers a device-code flow.
    Raises `CredentialError` (with a specific remediation step) if there is
    no usable cached account/token."""
    app, _cache = build_msal_app(client_id, tenant_id, token_cache_path)
    accounts = app.get_accounts()
    if not accounts:
        raise CredentialError(
            "mail_graph: no cached Microsoft account found. Run "
            "`uv run python scripts/auth_graph.py` once, interactively, to "
            "complete the device-code login before polling/sending."
        )
    result = app.acquire_token_silent(scopes, account=accounts[0])
    if not result or "access_token" not in result:
        detail = result.get("error_description") if result else "no cached token"
        raise CredentialError(
            "mail_graph: silent token acquisition failed (cached token "
            "expired or revoked). Re-run `uv run python scripts/auth_graph.py` "
            f"to log in again. Details: {detail}"
        )
    return result["access_token"]


class GraphMailCollector:
    def __init__(
        self,
        client_id: str,
        tenant_id: str,
        token_cache_path: str | Path,
        *,
        source_id: str = "mail_graph",
        window: timedelta = DEFAULT_WINDOW,
        media_dir: Path | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        if not client_id or not tenant_id:
            raise CredentialError(
                "mail_graph: missing required client_id/tenant_id. Register "
                "an Azure app (delegated Mail.Read scope) and configure both "
                "from the Settings > Sources page (SPEC.md §8)."
            )
        self.source_id = source_id
        self.client_id = client_id
        self.tenant_id = tenant_id
        self.token_cache_path = Path(token_cache_path)
        self.window = window
        self.media_dir = media_dir or (Path.home() / ".quietdesk" / "media")
        self._injected_client = http_client
        self.manifest = PluginManifest(
            name="mail_graph",
            version="0.1.0",
            protocol_version=PROTOCOL_VERSION,
            reactions=ReactionSupport.none,
            fixed_reactions=[],
            voice_attachments=True,
            read_cursor=True,
            platforms=["macos", "windows", "linux"],
        )

    def _client(self) -> httpx.AsyncClient:
        return self._injected_client or httpx.AsyncClient(base_url=GRAPH_BASE, timeout=30)

    async def poll(self) -> list[IncomingMessage]:
        token = await asyncio.to_thread(
            acquire_token_silent, self.client_id, self.tenant_id, self.token_cache_path
        )
        headers = {"Authorization": f"Bearer {token}"}
        since = (datetime.now(UTC) - self.window).strftime("%Y-%m-%dT%H:%M:%SZ")

        client = self._client()
        owns_client = self._injected_client is None
        try:
            out: list[IncomingMessage] = []
            url: str | None = "/me/mailFolders/inbox/messages"
            params = {
                "$select": MESSAGE_SELECT,
                "$filter": f"receivedDateTime ge {since}",
                "$orderby": "receivedDateTime desc",
                "$top": "50",
            }
            while url:
                resp = await client.get(url, headers=headers, params=params)
                resp.raise_for_status()
                data = resp.json()
                for m in data.get("value", []):
                    out.append(await self._map_message(client, headers, m))
                url = data.get("@odata.nextLink")
                params = None  # nextLink already carries its own query string
            return out
        finally:
            if owns_client:
                await client.aclose()

    async def _map_message(self, client: httpx.AsyncClient, headers: dict, m: dict) -> IncomingMessage:
        from_addr = (m.get("from") or {}).get("emailAddress") or {}
        received = m.get("receivedDateTime")
        ts = datetime.fromisoformat(received.replace("Z", "+00:00")) if received else datetime.now(UTC)

        body = m.get("body") or {}
        if body.get("contentType") == "text" and body.get("content"):
            text = body["content"]
        else:
            text = m.get("bodyPreview", "")

        attachments = []
        if m.get("hasAttachments"):
            attachments = await self._fetch_attachments(client, headers, m["id"])

        return IncomingMessage(
            source=self.source_id,
            external_id=m["id"],
            thread_key=m.get("conversationId") or m["id"],
            author=from_addr.get("address", "unknown"),
            author_display=from_addr.get("name"),
            text=text,
            ts=ts,
            edited_at=None,  # Graph mail messages have no edit concept
            deep_link=m.get("webLink"),
            reply_to_external_id=None,  # not derivable from the list endpoint alone
            attachments=attachments,
            reactions=[],  # ReactionSupport.none
            raw=m,
        )

    async def _fetch_attachments(self, client: httpx.AsyncClient, headers: dict, message_id: str) -> list[Attachment]:
        resp = await client.get(f"/me/messages/{message_id}/attachments", headers=headers)
        resp.raise_for_status()
        out = []
        for a in resp.json().get("value", []):
            content_type = a.get("contentType", "")
            if content_type.startswith("image/"):
                kind = "image"
            elif content_type.startswith("audio/"):
                kind = "audio"
            else:
                kind = "file"

            local_path = None
            if kind == "audio" and a.get("contentBytes"):
                local_path = self._save_attachment(a["name"], a["contentBytes"])

            out.append(Attachment(kind=kind, url=None, local_path=local_path, mime_type=content_type or None))
        return out

    def _save_attachment(self, filename: str, content_b64: str) -> str | None:
        """SPEC.md §3: voice/audio attachments are downloaded to
        ~/.quietdesk/media/ so transcription (§9) can run centrally."""
        self.media_dir.mkdir(parents=True, exist_ok=True)
        dest = self.media_dir / f"graph_{filename}"
        dest.write_bytes(base64.b64decode(content_b64))
        return str(dest)
