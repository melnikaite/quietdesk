"""Microsoft Teams collector (SPEC.md §3).

Same device-code MSAL auth pattern as `mail_graph.py` — this module reuses
`build_msal_app`/`acquire_token_silent` from there rather than duplicating
the token-cache handling, so both collectors share one cached account
(`~/.quietdesk/graph_token_cache.json`) and one interactive login step
(`scripts/auth_graph.py`). Silent-only token acquisition: if there's no
cached account or the refresh token is dead, this fails loudly
(`CredentialError`) rather than prompting for a device code mid-poll.

Two independent message surfaces, both read-only GETs against Graph v1.0
(verified against learn.microsoft.com/en-us/graph on 2026-07-17):

- **1:1/group chats**: `GET /me/chats` (delegated `Chat.ReadBasic` is the
  least-privileged list permission, but this collector requests messages
  too, which need `Chat.Read`) then `GET /chats/{id}/messages`. This
  endpoint supports `$filter`/`$orderby` on `lastModifiedDateTime` (per
  docs, only when both are set together), which is used to bound each poll
  to `window` — mirrors mail_graph's `$filter=receivedDateTime ge ...`.
- **Channel messages**: `GET /me/joinedTeams` (`Team.ReadBasic.All`) then
  `GET /teams/{id}/channels` (`Channel.ReadBasic.All` — not in the scope
  list originally sketched for this collector; added after checking
  learn.microsoft.com/en-us/graph/api/channel-list, which documents it as
  the least-privileged delegated permission for listing channels) then
  `GET /teams/{id}/channels/{id}/messages` (`ChannelMessage.Read.All`).
  This last endpoint does **not** support `$filter`/`$orderby` (Graph docs:
  "the other OData query parameters aren't currently supported"), so
  windowing here is client-side: fetch up to
  `DEFAULT_CHANNEL_MESSAGE_PAGE_LIMIT` pages per channel and keep only
  messages with `createdDateTime` inside `window`.

Both endpoints paginate via `@odata.nextLink`, same convention as
mail_graph.

Message ids are only unique within their own chat/channel/reply-to-message
(Graph docs, chatMessage.id) — `external_id` is namespaced per source
(`chat:{chat_id}:{id}` / `channel:{team_id}:{channel_id}:{id}`) to keep
global uniqueness, same reasoning as telegram.py's `make_external_id`.
Channel messages carry `replyToId`; that (or the message's own id for a
root message) becomes the pseudo-thread key, mirroring Slack's
`thread_ts`-keyed grouping. Chat messages have no reply-threading concept
of their own — the whole chat is one thread.

Reactions (`chatMessageReaction`, learn.microsoft.com/en-us/graph/api/
resources/chatmessagereaction): `reactionType` is a free-form string that
"supports Unicode characters, `custom`, and some backward-compatible
[named] types" — not a fixed enum — so this is `ReactionSupport.any`, same
as Slack's arbitrary `:emoji:` reactions, not `fixed_set` like Telegram.
Each array entry is a single (user, reactionType) pair (unlike Slack, which
already aggregates into `{name, users, count}`), so `_map_reactions` groups
them into one `ReactionSummary` per `reactionType` here.

Reading via any of these GETs never changes Teams/Graph-side read state —
there is no public write API for the `viewpoint.lastMessageReadDateTime`
per-chat read cursor (it's client-set, read-only over Graph), so
`read_cursor=False` in the manifest and there is no `TeamsSender` yet.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from quietdesk.collectors.base import CredentialError
from quietdesk.collectors.mail_graph import acquire_token_silent, fetch_me_identity
from quietdesk.models import (
    Attachment,
    IncomingMessage,
    MentionKind,
    PluginManifest,
    ReactionSummary,
    ReactionSupport,
    SourceIdentity,
)

PROTOCOL_VERSION = "1.0"
DEFAULT_WINDOW = timedelta(hours=48)
GRAPH_BASE = "https://graph.microsoft.com/v1.0"

SCOPES = ["Chat.Read", "ChannelMessage.Read.All", "Team.ReadBasic.All", "Channel.ReadBasic.All"]

DEFAULT_CHANNEL_MESSAGE_PAGE_LIMIT = 4
"""Safety cap on pages fetched per channel per poll (at $top=50/page). The
channel-messages endpoint has no server-side date filter (see module
docstring), so without this cap a channel with a long, low-traffic history
would still cost one full walk to the beginning every poll."""


def make_chat_external_id(chat_id: str, message_id: str) -> str:
    return f"chat:{chat_id}:{message_id}"


def make_channel_external_id(team_id: str, channel_id: str, message_id: str) -> str:
    return f"channel:{team_id}:{channel_id}:{message_id}"


class TeamsCollector:
    """Collector protocol implementation for a Microsoft Teams account.

    Constructor mirrors `GraphMailCollector`: `client_id`/`tenant_id` plus
    the shared MSAL token cache path are the only required secrets — both
    are Azure app-registration values configured once from the Settings >
    Sources page (SPEC.md §8), the same registration mail_graph uses,
    provided its app registration also requests the Teams scopes above.
    """

    def __init__(
        self,
        client_id: str,
        tenant_id: str,
        token_cache_path: str | Path,
        *,
        source_id: str = "teams",
        window: timedelta = DEFAULT_WINDOW,
        channel_message_page_limit: int = DEFAULT_CHANNEL_MESSAGE_PAGE_LIMIT,
        http_client: httpx.AsyncClient | None = None,
        identity: SourceIdentity | None = None,
    ) -> None:
        if not client_id or not tenant_id:
            raise CredentialError(
                "teams: missing required client_id/tenant_id. Register an "
                "Azure app (delegated Chat.Read, ChannelMessage.Read.All, "
                "Team.ReadBasic.All, Channel.ReadBasic.All scopes) and "
                "configure both from the Settings > Sources page (SPEC.md §8)."
            )
        self.source_id = source_id
        self.client_id = client_id
        self.tenant_id = tenant_id
        self.token_cache_path = Path(token_cache_path)
        self.window = window
        self.channel_message_page_limit = channel_message_page_limit
        self._injected_client = http_client
        # See mail_graph.GraphMailCollector.__init__'s identical comment.
        self._identity: SourceIdentity | None = identity
        self.manifest = PluginManifest(
            name="teams",
            version="0.1.0",
            protocol_version=PROTOCOL_VERSION,
            reactions=ReactionSupport.any,
            fixed_reactions=[],
            voice_attachments=False,
            read_cursor=False,
            identity=True,
            platforms=["macos", "windows", "linux"],
        )

    def _client(self) -> httpx.AsyncClient:
        return self._injected_client or httpx.AsyncClient(base_url=GRAPH_BASE, timeout=30)

    async def _ensure_identity(self, client: httpx.AsyncClient, headers: dict) -> SourceIdentity:
        """Resolves and caches `/me` once per collector instance -- see
        `mail_graph.fetch_me_identity`."""
        if self._identity is None:
            self._identity = await fetch_me_identity(client, headers)
        return self._identity

    async def whoami(self) -> SourceIdentity:
        if self._identity is not None:
            return self._identity
        token = await asyncio.to_thread(
            acquire_token_silent, self.client_id, self.tenant_id, self.token_cache_path, SCOPES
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
            acquire_token_silent, self.client_id, self.tenant_id, self.token_cache_path, SCOPES
        )
        headers = {"Authorization": f"Bearer {token}"}
        since = (datetime.now(UTC) - self.window).strftime("%Y-%m-%dT%H:%M:%SZ")
        cutoff = datetime.now(UTC) - self.window

        client = self._client()
        owns_client = self._injected_client is None
        try:
            identity = await self._ensure_identity(client, headers)
            out: list[IncomingMessage] = []
            out.extend(await self._poll_chats(client, headers, since, identity))
            out.extend(await self._poll_channels(client, headers, cutoff, identity))
            return out
        finally:
            if owns_client:
                await client.aclose()

    # --- 1:1 / group chats ------------------------------------------------

    async def _poll_chats(
        self, client: httpx.AsyncClient, headers: dict, since: str, identity: SourceIdentity | None
    ) -> list[IncomingMessage]:
        out: list[IncomingMessage] = []
        for chat in await self._paginate(client, headers, "/me/chats", {"$top": "50"}):
            chat_id = chat["id"]
            params = {
                "$top": "50",
                "$orderby": "lastModifiedDateTime desc",
                "$filter": f"lastModifiedDateTime gt {since}",
            }
            messages = await self._paginate(client, headers, f"/chats/{chat_id}/messages", params)
            out.extend(self._map_chat_message(chat_id, m, identity) for m in messages)
        return out

    def _map_chat_message(self, chat_id: str, m: dict, identity: SourceIdentity | None) -> IncomingMessage:
        author, author_display = _extract_author(m)
        body = m.get("body") or {}

        return IncomingMessage(
            source=self.source_id,
            external_id=make_chat_external_id(chat_id, m["id"]),
            thread_key=chat_id,
            author=author,
            author_display=author_display,
            text=body.get("content", ""),
            ts=_parse_dt(m.get("createdDateTime")),
            edited_at=_parse_dt(m.get("lastEditedDateTime")),
            deep_link=m.get("webUrl"),
            reply_to_external_id=None,  # chat messages have no replyToId (Graph docs)
            attachments=_map_attachments(m),
            reactions=_map_reactions(m),
            # Any message in a chat you're a participant of is addressed to
            # you -- "DM is always direct", same convention other collectors
            # use -- regardless of whether identity resolution succeeded.
            mentions_me=MentionKind.direct,
            from_me=_is_me(author, identity),
            raw=m,
        )

    # --- Channels -----------------------------------------------------------

    async def _poll_channels(
        self, client: httpx.AsyncClient, headers: dict, cutoff: datetime, identity: SourceIdentity | None
    ) -> list[IncomingMessage]:
        out: list[IncomingMessage] = []
        for team in await self._paginate(client, headers, "/me/joinedTeams", {}):
            team_id = team["id"]
            for channel in await self._paginate(client, headers, f"/teams/{team_id}/channels", {}):
                channel_id = channel["id"]
                messages = await self._list_channel_messages(client, headers, team_id, channel_id)
                for m in messages:
                    created = _parse_dt(m.get("createdDateTime"))
                    if created is not None and created < cutoff:
                        continue
                    out.append(self._map_channel_message(team_id, channel_id, m, identity))
        return out

    async def _list_channel_messages(
        self, client: httpx.AsyncClient, headers: dict, team_id: str, channel_id: str
    ) -> list[dict]:
        """No `$filter`/`$orderby` support on this endpoint (see module
        docstring) — paginate up to `channel_message_page_limit` pages and
        let the caller filter by `createdDateTime` client-side."""
        out: list[dict] = []
        url: str | None = f"/teams/{team_id}/channels/{channel_id}/messages"
        params: dict | None = {"$top": "50"}
        pages = 0
        while url and pages < self.channel_message_page_limit:
            resp = await client.get(url, headers=headers, params=params)
            resp.raise_for_status()
            data = resp.json()
            out.extend(data.get("value", []))
            url = data.get("@odata.nextLink")
            params = None
            pages += 1
        return out

    def _map_channel_message(
        self, team_id: str, channel_id: str, m: dict, identity: SourceIdentity | None
    ) -> IncomingMessage:
        author, author_display = _extract_author(m)
        body = m.get("body") or {}
        reply_to_id = m.get("replyToId")
        root_id = reply_to_id or m["id"]

        return IncomingMessage(
            source=self.source_id,
            external_id=make_channel_external_id(team_id, channel_id, m["id"]),
            thread_key=f"{channel_id}:{root_id}",
            author=author,
            author_display=author_display,
            text=body.get("content", ""),
            ts=_parse_dt(m.get("createdDateTime")),
            edited_at=_parse_dt(m.get("lastEditedDateTime")),
            deep_link=m.get("webUrl"),
            reply_to_external_id=(
                make_channel_external_id(team_id, channel_id, reply_to_id) if reply_to_id else None
            ),
            attachments=_map_attachments(m),
            reactions=_map_reactions(m),
            mentions_me=_compute_channel_mentions_me(m, identity),
            from_me=_is_me(author, identity),
            raw=m,
        )

    # --- Shared paging helper -------------------------------------------------

    async def _paginate(
        self, client: httpx.AsyncClient, headers: dict, path: str, params: dict | None
    ) -> list[dict]:
        out: list[dict] = []
        url: str | None = path
        while url:
            resp = await client.get(url, headers=headers, params=params)
            resp.raise_for_status()
            data = resp.json()
            out.extend(data.get("value", []))
            url = data.get("@odata.nextLink")
            params = None  # nextLink already carries its own query string
        return out


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _extract_author(m: dict) -> tuple[str, str | None]:
    """`from` is null for system event messages (member added/removed etc.)
    and can be a bot/`application` identity instead of a `user` — Graph docs,
    chatMessageFromIdentitySet."""
    from_ = m.get("from") or {}
    user = from_.get("user")
    if user:
        return user.get("id", "unknown"), user.get("displayName")
    application = from_.get("application")
    if application:
        return application.get("id", "unknown"), application.get("displayName")
    return "unknown", None


def _is_me(author_id: str, identity: SourceIdentity | None) -> bool | None:
    if identity is None:
        return None
    return author_id == identity.external_id


def _has_personal_mention(m: dict, identity: SourceIdentity) -> bool:
    """A `chatMessageMention` entry's `mentioned` (chatMessageMentionedIdentitySet,
    learn.microsoft.com/en-us/graph/api/resources/chatmessagementionedidentityset)
    carries a `user` sub-object only for a mention of a specific person; an
    "@team"/"@channel"/everyone-style mention instead carries a `conversation`
    (teamworkConversationIdentity) with no `user` -- so checking for `user.id`
    equal to the local user's id, rather than just "any mentions present",
    correctly excludes channel-wide mentions from personal `direct` addressing."""
    for mention in m.get("mentions") or []:
        user = (mention.get("mentioned") or {}).get("user")
        if user and user.get("id") == identity.external_id:
            return True
    return False


def _compute_channel_mentions_me(m: dict, identity: SourceIdentity | None) -> MentionKind | None:
    if identity is None:
        return None
    return MentionKind.direct if _has_personal_mention(m, identity) else MentionKind.none


def _map_reactions(m: dict) -> list[ReactionSummary]:
    """Graph's `reactions` array is one entry per (user, reactionType) pair
    (chatMessageReaction), unlike Slack's already-aggregated
    `{name, users, count}` — group by `reactionType` here to match the
    `ReactionSummary` shape the rest of the app expects."""
    grouped: dict[str, list[str]] = {}
    for r in m.get("reactions") or []:
        emoji = r.get("reactionType", "")
        user = (r.get("user") or {}).get("user") or {}
        author = user.get("id") or user.get("displayName") or "unknown"
        grouped.setdefault(emoji, []).append(author)
    return [ReactionSummary(emoji=emoji, authors=authors, count=len(authors)) for emoji, authors in grouped.items()]


def _map_attachments(m: dict) -> list[Attachment]:
    """`chatMessageAttachment` references (files, cards, tabs) — no download
    step (unlike mail_graph's audio attachments): Teams attachments are
    hosted-content references (SharePoint URLs, card payloads), not inline
    base64 blobs, so there is nothing analogous to fetch here yet."""
    out = []
    for a in m.get("attachments") or []:
        content_type = a.get("contentType") or ""
        if content_type.startswith("image/"):
            kind = "image"
        elif content_type.startswith("audio/"):
            kind = "audio"
        else:
            kind = "file"
        out.append(Attachment(kind=kind, url=a.get("contentUrl"), local_path=None, mime_type=content_type or None))
    return out
