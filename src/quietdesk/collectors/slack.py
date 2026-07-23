"""Slack collector (SPEC.md §3).

Own Slack app, user token scopes (not a scraped personal token — see
SPEC.md §14.1, verify workspace policy before shipping). Polls
`conversations.history` per configured channel plus `conversations.replies`
for any thread root seen with replies, maps to `IncomingMessage`, and builds
deep links via `chat.getPermalink`.

Uses the synchronous `slack_sdk.WebClient`, not `AsyncWebClient`: the async
client needs `aiohttp`, which is not a project dependency (only `httpx` is
installed). Each blocking SDK call is wrapped in `asyncio.to_thread` so
`poll()` still presents a fully async `Collector.poll()`.

Re-poll window: every call to `poll()` re-fetches `oldest=now - repoll_window`
(default 48h) for every configured channel, not just messages after some
"last seen" pointer — this is what makes reactions/edits on already-seen
messages visible on the next poll (SPEC.md §3's "re-poll a rolling window"
requirement). Dedup/diffing against what's already on record is
storage.ingest_message's job, not this collector's.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiosqlite
import httpx
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from quietdesk.collectors.base import CredentialError, segment_by_time_gap
from quietdesk.models import (
    Attachment,
    IncomingMessage,
    MentionKind,
    PluginManifest,
    ReactionSummary,
    ReactionSupport,
    SourceIdentity,
)
from quietdesk.storage import get_contact_display_name, upsert_contact

PROTOCOL_VERSION = "1.0"
DEFAULT_REPOLL_WINDOW = timedelta(hours=48)
DEFAULT_SEGMENT_GAP = timedelta(minutes=45)

# Slack's raw mention syntax: `<@U0123ABC>` or `<@U0123ABC|somelabel>` for a
# personal user mention, `<!channel>`/`<!here>`/`<!everyone>` for a broadcast
# that addresses everyone in the channel, not any one person specifically
# (see MentionKind.direct's docstring in models.py -- a broadcast is never
# `direct`, and this regex deliberately does not match it).
_MENTION_RE = re.compile(r"<@([A-Z0-9]+)(?:\|[^>]*)?>")


def parse_slack_ts(value: str) -> datetime:
    """Slack timestamps are `"<unix_seconds>.<microseconds>"` strings."""
    return datetime.fromtimestamp(float(value), tz=UTC)


def make_external_id(channel_id: str, ts: str) -> str:
    return f"{channel_id}:{ts}"


class SlackCollector:
    """Collector protocol implementation for a Slack workspace.

    `token` and `channel_ids` are read from the source's row in the
    `sources` table (SPEC.md §8's Settings > Sources page writes it there);
    this class just takes them as plain constructor parameters so it has no
    dependency on how they got looked up.
    """

    def __init__(
        self,
        token: str,
        channel_ids: list[str],
        *,
        source_id: str = "slack",
        repoll_window: timedelta = DEFAULT_REPOLL_WINDOW,
        segment_gap: timedelta = DEFAULT_SEGMENT_GAP,
        media_dir: Path | None = None,
        client: WebClient | None = None,
        conn: aiosqlite.Connection | None = None,
        identity: SourceIdentity | None = None,
    ) -> None:
        if not token:
            raise CredentialError(
                "slack: missing required Slack user token. Configure it from "
                "the Settings > Sources page (SPEC.md §8) before polling."
            )
        if not channel_ids:
            raise CredentialError(
                "slack: no channel_ids configured for this source — add at "
                "least one channel from the Settings > Sources page before "
                "polling."
            )
        self.source_id = source_id
        self.token = token
        self.channel_ids = list(channel_ids)
        self.repoll_window = repoll_window
        self.segment_gap = segment_gap
        self.media_dir = media_dir or (Path.home() / ".quietdesk" / "media")
        self.client = client or WebClient(token=token)
        # Optional -- lets a caller share the same ingestion connection so
        # contact-name upserts (see _resolve_display_name) land in the same
        # transaction as the rest of a poll's writes. `None` (the default,
        # and what the plugin loader constructs today, since it only passes
        # `sources.config_json` keys) just means mention-text resolution
        # runs without a persistent cache -- still correct, just re-fetches
        # display names via the API more often.
        self.conn = conn
        self.manifest = PluginManifest(
            name="slack",
            version="0.1.0",
            protocol_version=PROTOCOL_VERSION,
            reactions=ReactionSupport.any,
            fixed_reactions=[],
            voice_attachments=True,
            read_cursor=True,
            identity=True,
            platforms=["macos", "windows", "linux"],
        )
        # `identity`, when passed in (main.py resolves it once and persists
        # it to `sources.identity_json`, see `_poll_once`), skips the
        # `auth.test` round trip entirely -- a fresh collector is
        # instantiated every poll iteration (plugins/loader.py), so without
        # this, `whoami()` would hit the Slack API every single poll
        # forever instead of once per source lifetime.
        self._identity: SourceIdentity | None = identity
        self._dm_channel_cache: dict[str, bool] = {}
        self._display_name_cache: dict[str, str] = {}

    async def whoami(self) -> SourceIdentity:
        """Token-owner identity via `auth.test` (SPEC.md's per-source
        `whoami()` -- see Collector protocol in models.py). `auth.test`'s
        response includes `user` (the token owner's Slack username) and
        `user_id`; that's a real, stable, human-readable name already on
        the response, so no extra `users.info` round trip is needed for the
        common case. Self-caching (mirrors mail_graph/teams' `whoami()`) --
        a second call, whether from `poll()`'s own lazy resolve or an
        external caller, never re-hits the API once resolved."""
        if self._identity is not None:
            return self._identity
        resp = await asyncio.to_thread(self.client.auth_test)
        self._identity = SourceIdentity(
            external_id=resp["user_id"],
            display_name=resp.get("user"),
            handles=[],
        )
        return self._identity

    async def poll(self) -> list[IncomingMessage]:
        if self._identity is None:
            self._identity = await self.whoami()
        oldest = (datetime.now(UTC) - self.repoll_window).timestamp()
        out: list[IncomingMessage] = []
        for channel_id in self.channel_ids:
            out.extend(await self._poll_channel(channel_id, oldest))
        return out

    async def _poll_channel(self, channel_id: str, oldest: float) -> list[IncomingMessage]:
        raw_messages = await self._history(channel_id, oldest)

        thread_roots = [
            m
            for m in raw_messages
            if m.get("thread_ts") and m.get("thread_ts") == m.get("ts") and m.get("reply_count", 0) > 0
        ]
        seen_ts = {m["ts"] for m in raw_messages}
        for root in thread_roots:
            for reply in await self._replies(channel_id, root["thread_ts"], oldest):
                if reply["ts"] not in seen_ts:
                    raw_messages.append(reply)
                    seen_ts.add(reply["ts"])

        unthreaded = [
            (m["ts"], parse_slack_ts(m["ts"])) for m in raw_messages if not m.get("thread_ts")
        ]
        segments = segment_by_time_gap(unthreaded, gap=self.segment_gap)

        return [await self._map_message(channel_id, m, segments) for m in raw_messages]

    async def _history(self, channel_id: str, oldest: float) -> list[dict]:
        out: list[dict] = []
        cursor: str | None = None
        while True:
            resp = await asyncio.to_thread(
                self.client.conversations_history,
                channel=channel_id,
                oldest=str(oldest),
                cursor=cursor,
                limit=200,
            )
            out.extend(resp.get("messages", []))
            cursor = resp.get("response_metadata", {}).get("next_cursor") or None
            if not cursor:
                break
        return out

    async def _replies(self, channel_id: str, thread_ts: str, oldest: float) -> list[dict]:
        out: list[dict] = []
        cursor: str | None = None
        while True:
            resp = await asyncio.to_thread(
                self.client.conversations_replies,
                channel=channel_id,
                ts=thread_ts,
                oldest=str(oldest),
                cursor=cursor,
                limit=200,
            )
            out.extend(resp.get("messages", []))
            cursor = resp.get("response_metadata", {}).get("next_cursor") or None
            if not cursor:
                break
        return out

    async def _permalink(self, channel_id: str, ts: str) -> str | None:
        try:
            resp = await asyncio.to_thread(
                self.client.chat_getPermalink, channel=channel_id, message_ts=ts
            )
            return resp.get("permalink")
        except SlackApiError:
            # Deep links are a "nice to open in-app" affordance, not load-
            # bearing for ingestion — a permalink failure must not drop the
            # message itself.
            return None

    async def _map_message(self, channel_id: str, m: dict, segments: dict[str, str]) -> IncomingMessage:
        ts = m["ts"]
        thread_ts = m.get("thread_ts")
        if thread_ts:
            thread_key = f"{channel_id}:{thread_ts}"
            reply_to = f"{channel_id}:{thread_ts}" if ts != thread_ts else None
        else:
            thread_key = f"{channel_id}:seg:{segments.get(ts, ts)}"
            reply_to = None

        edited = m.get("edited") or {}
        edited_at = parse_slack_ts(edited["ts"]) if edited.get("ts") else None

        reactions = [
            ReactionSummary(
                emoji=f":{r['name']}:",
                authors=list(r.get("users", [])),
                count=r.get("count"),
            )
            for r in m.get("reactions", [])
        ]

        raw_text = m.get("text", "")
        raw_user = m.get("user")

        return IncomingMessage(
            source=self.source_id,
            external_id=make_external_id(channel_id, ts),
            thread_key=thread_key,
            author=raw_user or m.get("bot_id") or "unknown",
            author_display=m.get("username"),
            text=await self._resolve_mention_text(raw_text),
            ts=parse_slack_ts(ts),
            edited_at=edited_at,
            deep_link=await self._permalink(channel_id, ts),
            reply_to_external_id=reply_to,
            attachments=await self._map_attachments(m.get("files", [])),
            reactions=reactions,
            mentions_me=await self._compute_mentions_me(channel_id, raw_text),
            from_me=(raw_user == self._identity.external_id) if self._identity else None,
            raw=m,
        )

    async def _is_dm_channel(self, channel_id: str) -> bool:
        """A 1:1 DM (`conversations.info`'s `is_im`) always addresses the
        local user directly, regardless of literal `<@...>` mention syntax
        -- see MentionKind.direct's docstring. Cached per channel per
        collector instance since the channel type never changes mid-poll."""
        if channel_id not in self._dm_channel_cache:
            try:
                resp = await asyncio.to_thread(self.client.conversations_info, channel=channel_id)
                self._dm_channel_cache[channel_id] = bool(resp.get("channel", {}).get("is_im"))
            except SlackApiError:
                self._dm_channel_cache[channel_id] = False
        return self._dm_channel_cache[channel_id]

    async def _compute_mentions_me(self, channel_id: str, text: str) -> MentionKind:
        if await self._is_dm_channel(channel_id):
            return MentionKind.direct
        self_id = self._identity.external_id if self._identity else None
        if self_id is not None and self_id in _MENTION_RE.findall(text):
            return MentionKind.direct
        # Neither a DM nor an explicit self-mention -- this also covers
        # `<!channel>`/`<!here>`/`<!everyone>` broadcasts, which _MENTION_RE
        # never matches (they are not the user's own id, see MentionKind's
        # docstring: a broadcast is not personal addressing).
        return MentionKind.none

    async def _resolve_mention_text(self, text: str) -> str:
        """Replace `<@U0123ABC>` mention syntax with a readable `@Display
        Name` before the text is stored, via the `contacts` table as a
        cache. Never raises -- a lookup failure just leaves the raw
        `<@U0123ABC>` token in place rather than breaking ingestion."""
        user_ids = set(_MENTION_RE.findall(text))
        if not user_ids:
            return text
        replacements = {uid: await self._resolve_display_name(uid) for uid in user_ids}

        def _sub(match: re.Match[str]) -> str:
            display = replacements.get(match.group(1))
            return f"@{display}" if display else match.group(0)

        return _MENTION_RE.sub(_sub, text)

    async def _resolve_display_name(self, user_id: str) -> str | None:
        if user_id in self._display_name_cache:
            return self._display_name_cache[user_id]

        if self.conn is not None:
            cached = await get_contact_display_name(self.conn, self.source_id, user_id)
            if cached:
                self._display_name_cache[user_id] = cached
                return cached

        try:
            resp = await asyncio.to_thread(self.client.users_info, user=user_id)
        except SlackApiError:
            return None

        profile = resp.get("user", {}) if resp else {}
        display = (
            profile.get("profile", {}).get("display_name")
            or profile.get("real_name")
            or profile.get("name")
        )
        if not display:
            return None

        self._display_name_cache[user_id] = display
        if self.conn is not None:
            await upsert_contact(self.conn, self.source_id, user_id, display)
        return display

    async def _map_attachments(self, files: list[dict]) -> list[Attachment]:
        out = []
        for f in files:
            mimetype = f.get("mimetype", "")
            if mimetype.startswith("image/"):
                kind = "image"
            elif mimetype.startswith("audio/"):
                kind = "audio"
            else:
                kind = "file"

            local_path = None
            if kind == "audio" and f.get("url_private"):
                local_path = await self._download_audio(f["url_private"], f.get("name") or f.get("id", "audio"))

            out.append(
                Attachment(
                    kind=kind,
                    url=f.get("url_private"),
                    local_path=local_path,
                    mime_type=mimetype or None,
                )
            )
        return out

    async def _download_audio(self, url: str, filename: str) -> str | None:
        """SPEC.md §3: voice/audio attachments get downloaded to
        ~/.quietdesk/media/ so transcription (§9) can run centrally. Slack's
        `url_private` requires the bot/user token as a bearer header."""
        self.media_dir.mkdir(parents=True, exist_ok=True)
        dest = self.media_dir / filename
        try:
            async with httpx.AsyncClient() as http:
                resp = await http.get(url, headers={"Authorization": f"Bearer {self.token}"})
                resp.raise_for_status()
            dest.write_bytes(resp.content)
            return str(dest)
        except httpx.HTTPError:
            return None
