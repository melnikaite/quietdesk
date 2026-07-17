"""Tests for PlaywrightCollector (SPEC.md §3 fallback ladder, rung 4).

The live test in this file (`test_poll_against_local_fixture_page`) is
genuinely end-to-end: it serves a small local static HTML fixture file over
real HTTP (Python's `http.server` in a background thread), launches a real
(headless) Chromium instance via Playwright against a real persistent
profile directory, navigates to the fixture page, and scrapes it with the
configured CSS selectors — proving the browser-automation plumbing actually
works, with no external network access and no third-party site involved.

This deliberately does NOT test against a real Teams Web or Slack Web
instance: this repo has no credentials for either, and running a scraping
collector against those live services in an automated test would be
against their terms of service regardless. `PlaywrightCollector`'s
selector-driven design (see playwright_generic.py's module docstring) means
whoever wires up a real target supplies selectors validated against that
real site's live DOM — that step is out of scope for an unattended test
suite.

`TestMapping` covers the pure text/author/timestamp → IncomingMessage
mapping logic against fake Playwright-like element objects, with no browser
involved at all.
"""

from __future__ import annotations

import http.server
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

from quietdesk.collectors.base import CredentialError
from quietdesk.collectors.playwright_generic import PlaywrightCollector, make_external_id
from quietdesk.models import ReactionSupport

FIXTURE_HTML = """\
<!doctype html>
<html>
<body>
  <div class="message">
    <span class="author">alice</span>
    <span class="text">hello from a local fixture message</span>
    <time class="ts" datetime="2026-01-02T03:04:05+00:00">Jan 2</time>
  </div>
  <div class="message">
    <span class="author">bob</span>
    <span class="text">second fixture message, replying</span>
    <time class="ts" datetime="2026-01-02T03:05:00+00:00">Jan 2</time>
  </div>
</body>
</html>
"""


@pytest.fixture()
def fixture_server(tmp_path: Path):
    """Serves `FIXTURE_HTML` over real HTTP from a throwaway directory via a
    background thread — no network access leaves the machine, no third-party
    site is involved, but it's still a real HTTP server and a real page for
    Playwright to navigate to."""
    (tmp_path / "index.html").write_text(FIXTURE_HTML)

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(tmp_path), **kwargs)

        def log_message(self, *args):  # silence request logging in test output
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/index.html"
    finally:
        server.shutdown()
        thread.join(timeout=5)


# --- Constructor validation --------------------------------------------------


def test_missing_profile_dir_raises_credential_error():
    with pytest.raises(CredentialError):
        PlaywrightCollector(profile_dir="", url="https://example.test", message_selector=".message")


def test_missing_url_raises_credential_error():
    with pytest.raises(CredentialError):
        PlaywrightCollector(profile_dir="/tmp/profile", url="", message_selector=".message")


def test_missing_message_selector_raises_credential_error():
    with pytest.raises(CredentialError):
        PlaywrightCollector(profile_dir="/tmp/profile", url="https://example.test", message_selector="")


def test_manifest_shape():
    c = PlaywrightCollector(
        profile_dir="/tmp/profile", url="https://example.test", message_selector=".message"
    )
    assert c.manifest.reactions == ReactionSupport.none
    assert c.manifest.read_cursor is False
    assert c.manifest.voice_attachments is False
    assert c.manifest.platforms == ["macos", "windows", "linux"]


# --- Mocked mapping logic (no browser involved) -----------------------------


class FakeElement:
    def __init__(self, text: str = "", attr: str | None = None):
        self._text = text
        self._attr = attr

    async def inner_text(self) -> str:
        return self._text

    async def get_attribute(self, _name: str) -> str | None:
        return self._attr


class FakePage:
    def __init__(self, messages, authors=None, timestamps=None):
        self._messages = messages
        self._authors = authors or []
        self._timestamps = timestamps or []

    async def query_selector_all(self, selector: str):
        if selector == ".message":
            return self._messages
        if selector == ".author":
            return self._authors
        if selector == ".ts":
            return self._timestamps
        return []


def test_make_external_id_is_stable_and_position_sensitive():
    a = make_external_id("https://x.test", 0, "hello")
    b = make_external_id("https://x.test", 0, "hello")
    c = make_external_id("https://x.test", 1, "hello")

    assert a == b
    assert a != c
    assert a.startswith("pw:")


@pytest.mark.asyncio
async def test_extract_maps_text_author_and_timestamp():
    collector = PlaywrightCollector(
        profile_dir="/tmp/profile",
        url="https://example.test/chat",
        message_selector=".message",
        author_selector=".author",
        timestamp_selector=".ts",
    )
    page = FakePage(
        messages=[FakeElement("hello there"), FakeElement("  second message  ")],
        authors=[FakeElement("alice"), FakeElement("bob")],
        timestamps=[
            FakeElement("Jan 2", attr="2026-01-02T03:04:05+00:00"),
            FakeElement("Jan 2", attr=None),
        ],
    )

    messages = await collector._extract(page)

    assert len(messages) == 2
    assert messages[0].text == "hello there"
    assert messages[0].author == "alice"
    assert messages[0].ts == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert messages[1].text == "second message"
    assert messages[1].author == "bob"
    # No usable datetime attribute and non-ISO inner text -> falls back to "now".
    assert messages[1].ts is not None


@pytest.mark.asyncio
async def test_extract_skips_blank_messages_and_defaults_author():
    collector = PlaywrightCollector(
        profile_dir="/tmp/profile", url="https://example.test/chat", message_selector=".message"
    )
    page = FakePage(messages=[FakeElement("   "), FakeElement("real text")])

    messages = await collector._extract(page)

    assert len(messages) == 1
    assert messages[0].text == "real text"
    assert messages[0].author == "unknown"
    assert messages[0].author_display is None


# --- Live test: real Chromium, real local HTTP fixture page -----------------


@pytest.mark.asyncio
async def test_poll_against_local_fixture_page(fixture_server, tmp_path):
    """Genuinely live: launches a real (headless) Playwright/Chromium
    instance against a real persistent profile dir, navigates to a real
    local HTTP server serving `FIXTURE_HTML`, and asserts the scraped
    IncomingMessages match the fixture's two `.message` divs exactly."""
    try:
        import playwright.async_api  # noqa: F401
    except ImportError:
        pytest.skip("playwright not installed")

    profile_dir = tmp_path / "chromium-profile"
    collector = PlaywrightCollector(
        profile_dir=str(profile_dir),
        url=fixture_server,
        message_selector=".message",
        author_selector=".author",
        timestamp_selector=".ts",
        source_id="playwright_generic:fixture",
    )

    try:
        messages = await collector.poll()
    except Exception as exc:  # pragma: no cover - environment-dependent
        if "Executable doesn't exist" in str(exc) or "playwright install" in str(exc):
            pytest.skip(f"Playwright browser binaries not installed: {exc}")
        raise

    assert len(messages) == 2

    assert messages[0].author == "alice"
    assert "hello from a local fixture message" in messages[0].text
    assert messages[0].ts == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert messages[0].source == "playwright_generic:fixture"
    assert messages[0].thread_key == fixture_server
    assert messages[0].deep_link == fixture_server

    assert messages[1].author == "bob"
    assert "second fixture message" in messages[1].text

    # profile_dir should now exist on disk -- proof launch_persistent_context
    # actually created/used the persistent profile, not an ephemeral one.
    assert profile_dir.exists()
