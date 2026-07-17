"""Synthetic, in-memory fake collector — a development/testing fixture, NOT a
real integration.

No real Slack/Telegram/mail credentials exist yet (SPEC.md §14: they're
pending from the user), so nothing has ever run the collector-poll ->
ingest -> classify -> task pipeline against a live source. This collector
exists solely to prove that pipeline works end-to-end: it returns whatever
`IncomingMessage`s it was constructed with, from an in-memory list, no
network calls, no external dependency of any kind. It is loaded through the
exact same dynamic-loader mechanism (`quietdesk.plugins.loader`) as every
real collector, so the loader path itself is exercised too.

Never register a `sources` row with `kind='synthetic_test'` outside of tests
or local dev smoke-runs.
"""

from __future__ import annotations

from quietdesk.models import IncomingMessage, PluginManifest, ReactionSupport

PROTOCOL_VERSION = "1.0"


class SyntheticTestCollector:
    """`Collector` protocol implementation backed by a fixed in-memory list.

    Constructed the same way every real collector is (see
    `quietdesk.plugins.loader.instantiate_collector`'s docstring):
    ``cls(**json.loads(source_row["config_json"]))``. Here `config_json` is
    expected to look like ``{"messages": [{...IncomingMessage fields...}, ...]}``
    — each dict is passed straight into `IncomingMessage(**dict)` (so `ts`
    etc. can be plain ISO-8601 strings; pydantic parses them).
    """

    def __init__(
        self,
        messages: list[dict] | None = None,
        *,
        source_id: str = "synthetic:test",
    ) -> None:
        self.source_id = source_id
        self._messages: list[IncomingMessage] = [
            IncomingMessage(**m) for m in (messages or [])
        ]
        self.manifest = PluginManifest(
            name="synthetic_test",
            version="0.1.0",
            protocol_version=PROTOCOL_VERSION,
            reactions=ReactionSupport.none,
            fixed_reactions=[],
            voice_attachments=False,
            read_cursor=False,
            platforms=["macos", "windows", "linux"],
        )

    async def poll(self) -> list[IncomingMessage]:
        """Returns the fixed in-memory message set — no re-poll-window logic
        to speak of since there's no real "already seen" state anywhere but
        the DB itself (storage.ingest_message's upsert handles re-delivery of
        the same external_id, exactly like it would for a real collector)."""
        return list(self._messages)

    def set_messages(self, messages: list[dict]) -> None:
        """Test-only helper (not part of the `Collector` protocol): replace
        the in-memory message set between `poll()` calls, to simulate a new
        message arriving in an already-ingested thread across daemon
        iterations."""
        self._messages = [IncomingMessage(**m) for m in messages]
