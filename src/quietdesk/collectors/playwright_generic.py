"""Generic Playwright collector (SPEC.md §3's fallback ladder, rung 4).

Rationale (see SPEC.md §3): "Playwright against a persisted browser profile
— cross-platform, deterministic DOM scraping, used for Teams Web if Graph
consent stalls." This module is deliberately *not* Teams-specific: the CSS
selectors that identify a message row, its author, and its timestamp are all
constructor parameters supplied per target site, because there is no
universal DOM shape across web apps. Teams Web is the SPEC-named motivating
use case, but the same class can be pointed at any logged-in web app whose
operator configures the right selectors.

`profile_dir` is a persistent Chromium user-data-dir (Playwright's
`launch_persistent_context`) so a one-time manual login (done by the user,
outside of this collector, by pointing a real browser at that same profile
directory) survives across polls — matching the "persisted browser profile"
phrase in SPEC.md §3. This collector never automates login; it only reuses
whatever session cookies/local-storage already live in that profile.

**Honest scope of what's real vs. what's a caveat**: the actual
browser-launch → navigate → wait-for-selector → extract-text plumbing here
is genuinely exercised end-to-end in
`tests/test_collector_playwright_generic.py` against a real local static
HTML fixture page served over real HTTP, with a real (headless) Chromium
instance driving it via Playwright. What is *not* verified anywhere in this
repo is this collector's behavior against a real Teams Web (or Slack Web)
DOM — nobody can verify that without live credentials and a live tenant,
and SPEC.md explicitly scopes this class as configurable-per-site rather
than hardcoded to Teams so that whoever wires up a real target supplies
selectors matched against that real site's live DOM.

Same identity caveat as the Accessibility collector (see
accessibility_macos.py's module docstring): a scraped DOM has no site-
independent stable message id, so `external_id` is a content hash plus
position within the current scrape, not a durable id from the source.
"""

from __future__ import annotations

import hashlib
from contextlib import AsyncExitStack
from datetime import UTC, datetime

from quietdesk.collectors.base import CredentialError
from quietdesk.models import IncomingMessage, PluginManifest, ReactionSupport

PROTOCOL_VERSION = "1.0"
DEFAULT_TIMEOUT_MS = 15_000


def make_external_id(url: str, index: int, text: str) -> str:
    """Best-effort id: see module docstring — no site gives us a stable
    message id from raw DOM text, so this hashes (url, position, text)."""
    digest = hashlib.sha256(f"{url}|{index}|{text}".encode()).hexdigest()[:16]
    return f"pw:{digest}"


class PlaywrightCollector:
    """`Collector` protocol implementation scraping a logged-in web app's DOM
    via a persistent Playwright/Chromium browser context. See module
    docstring for scope/limitations and the generic-selector design.
    """

    def __init__(
        self,
        profile_dir: str,
        url: str,
        message_selector: str,
        author_selector: str | None = None,
        timestamp_selector: str | None = None,
        *,
        source_id: str = "playwright_generic",
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
        headless: bool = True,
    ) -> None:
        if not profile_dir:
            raise CredentialError(
                "playwright_generic: missing required 'profile_dir' — the "
                "persistent Chromium user-data-dir holding the logged-in "
                "session, configured from the Settings > Sources page "
                "(SPEC.md §8) before polling."
            )
        if not url:
            raise CredentialError(
                "playwright_generic: missing required 'url' — the page to "
                "navigate to on each poll."
            )
        if not message_selector:
            raise CredentialError(
                "playwright_generic: missing required 'message_selector' — "
                "there is no universal DOM shape across web apps, so the "
                "CSS selector identifying a message row must be configured "
                "per target site (SPEC.md §3)."
            )
        self.source_id = source_id
        self.profile_dir = profile_dir
        self.url = url
        self.message_selector = message_selector
        self.author_selector = author_selector
        self.timestamp_selector = timestamp_selector
        self.timeout_ms = timeout_ms
        self.headless = headless
        self.manifest = PluginManifest(
            name="playwright_generic",
            version="0.1.0",
            protocol_version=PROTOCOL_VERSION,
            reactions=ReactionSupport.none,
            fixed_reactions=[],
            voice_attachments=False,
            read_cursor=False,
            platforms=["macos", "windows", "linux"],
        )

    async def poll(self) -> list[IncomingMessage]:
        from playwright.async_api import async_playwright  # noqa: PLC0415

        async with AsyncExitStack() as stack:
            playwright = await stack.enter_async_context(async_playwright())
            context = await playwright.chromium.launch_persistent_context(
                self.profile_dir,
                headless=self.headless,
            )
            stack.push_async_callback(context.close)

            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto(self.url)
            await page.wait_for_selector(self.message_selector, timeout=self.timeout_ms)

            return await self._extract(page)

    async def _extract(self, page) -> list[IncomingMessage]:
        message_els = await page.query_selector_all(self.message_selector)
        author_els = (
            await page.query_selector_all(self.author_selector)
            if self.author_selector
            else []
        )
        ts_els = (
            await page.query_selector_all(self.timestamp_selector)
            if self.timestamp_selector
            else []
        )

        now = datetime.now(UTC)
        out: list[IncomingMessage] = []
        for i, el in enumerate(message_els):
            text = (await el.inner_text()).strip()
            if not text:
                continue

            author = "unknown"
            if i < len(author_els):
                author = (await author_els[i].inner_text()).strip() or "unknown"

            ts = now
            if i < len(ts_els):
                ts = await self._parse_timestamp(ts_els[i]) or now

            out.append(
                IncomingMessage(
                    source=self.source_id,
                    external_id=make_external_id(self.url, i, text),
                    thread_key=self.url,
                    author=author,
                    author_display=author if author != "unknown" else None,
                    text=text,
                    ts=ts,
                    deep_link=self.url,
                    raw={"index": i},
                )
            )
        return out

    async def _parse_timestamp(self, element) -> datetime | None:
        """Best-effort: tries a `datetime` attribute (the common `<time
        datetime="...">` convention) before falling back to element text;
        returns None (caller substitutes "now") rather than raising, since a
        scraped page's timestamp format is site-specific and unreliable."""
        raw = await element.get_attribute("datetime")
        if not raw:
            raw = (await element.inner_text()).strip()
        if not raw:
            return None
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
