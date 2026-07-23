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
from quietdesk.models import (
    Attachment,
    IncomingMessage,
    MentionKind,
    PluginManifest,
    ReactionSupport,
    SourceIdentity,
)

PROTOCOL_VERSION = "1.0"
DEFAULT_WINDOW = timedelta(hours=48)
GRAPH_BASE = "https://graph.microsoft.com/v1.0"
SCOPES = ["Mail.Read"]

MESSAGE_SELECT = (
    "id,conversationId,subject,from,toRecipients,ccRecipients,receivedDateTime,"
    "bodyPreview,body,webLink,internetMessageId,isRead,hasAttachments"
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


async def fetch_me_identity(client: httpx.AsyncClient, headers: dict) -> SourceIdentity:
    """`GET /me` -- shared by `GraphMailCollector` and `TeamsCollector` (both
    Graph-backed, both already sharing MSAL token acquisition) so the `/me`
    request/parsing logic isn't duplicated across two modules. Delegated
    scope requirement: none beyond what each collector already requests --
    `/me`'s basic profile properties (`id`, `displayName`, `mail`,
    `userPrincipalName`) are readable under any delegated Graph scope.
    `handles` includes both `mail` and `userPrincipalName` when present since
    real-world tenants sometimes differ between the two (e.g. a UPN that
    isn't a routable SMTP address) -- callers matching a message's To/Cc/from
    address should check against any handle, not just one.
    """
    resp = await client.get("/me", headers=headers)
    resp.raise_for_status()
    data = resp.json()
    handles = [h for h in (data.get("mail"), data.get("userPrincipalName")) if h]
    return SourceIdentity(external_id=data["id"], display_name=data.get("displayName"), handles=handles)


def _recipient_addresses(recipients: list[dict] | None) -> list[str]:
    out = []
    for r in recipients or []:
        addr = (r.get("emailAddress") or {}).get("address")
        if addr:
            out.append(addr.lower())
    return out


def _matches_identity(address: str, identity: SourceIdentity) -> bool:
    """`address` must already be lower-cased by the caller."""
    return any(h.lower() == address for h in identity.handles)


def _compute_mentions_me(m: dict, identity: SourceIdentity | None) -> MentionKind | None:
    """`direct` if the configured mailbox address is in `toRecipients`,
    `cc` if it's only in `ccRecipients`, `none` if it's in neither (e.g.
    BCC, or a mailing list the mailbox subscribes to). `None` (not `none`)
    only when identity couldn't be resolved at all."""
    if identity is None:
        return None
    if any(_matches_identity(a, identity) for a in _recipient_addresses(m.get("toRecipients"))):
        return MentionKind.direct
    if any(_matches_identity(a, identity) for a in _recipient_addresses(m.get("ccRecipients"))):
        return MentionKind.cc
    return MentionKind.none


def _compute_from_me(address: str | None, identity: SourceIdentity | None) -> bool | None:
    if identity is None:
        return None
    if not address:
        return False
    return _matches_identity(address.lower(), identity)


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
        identity: SourceIdentity | None = None,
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
        # When passed in (main.py resolves once and persists to
        # `sources.identity_json`, see `_poll_once`), skips the `/me` round
        # trip entirely -- a fresh collector is instantiated every poll
        # iteration (plugins/loader.py), so without this, `whoami()`/
        # `_get_identity` would hit Graph every single poll forever.
        self._identity: SourceIdentity | None = identity
        self.manifest = PluginManifest(
            name="mail_graph",
            version="0.1.0",
            protocol_version=PROTOCOL_VERSION,
            reactions=ReactionSupport.none,
            fixed_reactions=[],
            voice_attachments=True,
            read_cursor=True,
            identity=True,
            platforms=["macos", "windows", "linux"],
        )

    def _client(self) -> httpx.AsyncClient:
        return self._injected_client or httpx.AsyncClient(base_url=GRAPH_BASE, timeout=30)

    async def _ensure_identity(self, client: httpx.AsyncClient, headers: dict) -> SourceIdentity:
        """Resolves and caches `/me` once per collector instance -- see
        `fetch_me_identity`."""
        if self._identity is None:
            self._identity = await fetch_me_identity(client, headers)
        return self._identity

    async def whoami(self) -> SourceIdentity:
        if self._identity is not None:
            return self._identity
        token = await asyncio.to_thread(
            acquire_token_silent, self.client_id, self.tenant_id, self.token_cache_path
        )
        headers = {"Authorization": f"Bearer {token}"}
        client = self._client()
        owns_client = self._injected_client is None
        try:
            return await self._ensure_identity(client, headers)
        finally:
            if owns_client:
                await client.aclose()

    async def poll(self) -> list[IncomingMessage]:
        token = await asyncio.to_thread(
            acquire_token_silent, self.client_id, self.tenant_id, self.token_cache_path
        )
        headers = {"Authorization": f"Bearer {token}"}
        since = (datetime.now(UTC) - self.window).strftime("%Y-%m-%dT%H:%M:%SZ")

        client = self._client()
        owns_client = self._injected_client is None
        try:
            identity = await self._ensure_identity(client, headers)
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
                    out.append(await self._map_message(client, headers, m, identity))
                url = data.get("@odata.nextLink")
                params = None  # nextLink already carries its own query string
            return out
        finally:
            if owns_client:
                await client.aclose()

    async def _map_message(
        self, client: httpx.AsyncClient, headers: dict, m: dict, identity: SourceIdentity | None
    ) -> IncomingMessage:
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
            mentions_me=_compute_mentions_me(m, identity),
            from_me=_compute_from_me(from_addr.get("address"), identity),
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
