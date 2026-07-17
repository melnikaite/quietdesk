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
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from quietdesk.collectors.base import CredentialError, segment_by_time_gap
from quietdesk.models import (
    Attachment,
    IncomingMessage,
    PluginManifest,
    ReactionSummary,
    ReactionSupport,
)

PROTOCOL_VERSION = "1.0"
DEFAULT_REPOLL_WINDOW = timedelta(hours=48)
DEFAULT_SEGMENT_GAP = timedelta(minutes=45)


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
        self.manifest = PluginManifest(
            name="slack",
            version="0.1.0",
            protocol_version=PROTOCOL_VERSION,
            reactions=ReactionSupport.any,
            fixed_reactions=[],
            voice_attachments=True,
            read_cursor=True,
            platforms=["macos", "windows", "linux"],
        )

    async def poll(self) -> list[IncomingMessage]:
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

        return IncomingMessage(
            source=self.source_id,
            external_id=make_external_id(channel_id, ts),
            thread_key=thread_key,
            author=m.get("user") or m.get("bot_id") or "unknown",
            author_display=m.get("username"),
            text=m.get("text", ""),
            ts=parse_slack_ts(ts),
            edited_at=edited_at,
            deep_link=await self._permalink(channel_id, ts),
            reply_to_external_id=reply_to,
            attachments=await self._map_attachments(m.get("files", [])),
            reactions=reactions,
            raw=m,
        )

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
