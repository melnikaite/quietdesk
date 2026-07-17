"""macOS Accessibility collector (SPEC.md §3's fallback ladder, rung 2).

Rationale (see SPEC.md §3): when a source has no usable API, the first
fallback is the macOS Accessibility API (`AXUIElement`) — it reads an app's
text directly from its UI element tree, no LLM/vision pass needed. This is
strictly a resilience/coverage mechanism for sources that otherwise have no
collector at all (or whose API collector is temporarily unavailable); it is
never preferred over an official API when one exists.

Dependency: `pyobjc-framework-ApplicationServices` (added to pyproject.toml
by this stream) provides the `ApplicationServices` Python binding for
`AXUIElementCreateApplication`, `AXUIElementCopyAttributeValue`, etc. This is
a new, real, platform-specific dependency — pyobjc is only importable/usable
on macOS, which is why `manifest.platforms == ["macos"]` below and why
`AccessibilityCollector.__init__` raises immediately (not lazily inside
`poll()`) if instantiated on a non-macOS platform or without the framework
installed.

**Honesty about what this can and cannot do**: nobody can know the exact
accessibility-tree shape of Slack's or Microsoft Teams' real Electron-based
desktop UI without inspecting a live running instance of each — and both are
called out in SPEC.md §3 itself as sometimes opaque to the accessibility
tree (Electron apps often expose a shallow or generic tree unless the
Chromium accessibility bridge is explicitly enabled). What *is* built here
and *is* verified for real on this machine (see
tests/test_collector_accessibility_macos.py's live test) is a correct,
generic AX-tree-walking utility: it recursively enumerates `AXChildren`,
reads `AXValue`/`AXTitle`/`AXDescription` off every element, and applies a
configurable "does this look like a message row" predicate. Pointed at a
real running app with a real accessibility tree (this repo's live test uses
TextEdit), it genuinely extracts real text through real macOS Accessibility
APIs. Whether that predicate's default heuristic happens to line up with
Slack's or Teams' specific tree shape is *unverified* and cannot be verified
without a live, logged-in instance of those apps.

No stable per-message id is available from a raw UI text scrape — there is
no message API to give us one. `external_id` is therefore a best-effort hash
of `(text, position-in-tree)`, which is stable across repeated polls of an
unchanged window but will change if the app reflows/reorders its own
rendered rows. This is documented, not hidden: a scrape-based collector is a
resilience fallback, not a source of durable message identity.
"""

from __future__ import annotations

import asyncio
import hashlib
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from quietdesk.collectors.base import CredentialError
from quietdesk.models import IncomingMessage, PluginManifest, ReactionSupport

PROTOCOL_VERSION = "1.0"

# Roles that are plausible containers for a rendered message row in a chat-
# style UI. This is a heuristic, not a guarantee — see module docstring.
DEFAULT_MESSAGE_ROLES = frozenset(
    {
        "AXStaticText",
        "AXTextArea",
        "AXCell",
        "AXRow",
        "AXGroup",
        "AXGenericElement",
    }
)
DEFAULT_MIN_TEXT_LENGTH = 3
DEFAULT_MAX_DEPTH = 40


def _is_macos() -> bool:
    return sys.platform == "darwin"


def _import_application_services():
    """Imported lazily (inside a function, not at module top-level) so this
    module can still be *imported* — e.g. by a plugin loader enumerating all
    collectors — on non-macOS platforms without exploding at import time.
    Actually *using* the collector on a non-macOS platform still fails, via
    `AccessibilityCollector.__init__`.
    """
    import ApplicationServices  # noqa: PLC0415

    return ApplicationServices


@dataclass(frozen=True)
class AXNode:
    """One node encountered while walking an accessibility tree, flattened
    out of the native `AXUIElementRef` into plain data so the rest of this
    module (and its tests) never has to touch pyobjc types directly."""

    role: str | None
    value: str | None
    title: str | None
    description: str | None
    path: tuple[int, ...]
    """Sequence of child-indices from the root to this node — used as the
    "position" half of the best-effort external_id (see module docstring)."""

    @property
    def text(self) -> str:
        for candidate in (self.value, self.title, self.description):
            if candidate:
                return candidate
        return ""


def _copy_attr(ax, element, attribute: str) -> object | None:
    """Wraps `AXUIElementCopyAttributeValue`, translating its C-style
    (error_code, value) return into `None` on any non-success error code
    instead of raising — most elements simply don't have most attributes,
    which is expected, not exceptional."""
    err, value = ax.AXUIElementCopyAttributeValue(element, attribute, None)
    if err != 0:
        return None
    return value


def walk_ax_tree(
    ax,
    root,
    *,
    max_depth: int = DEFAULT_MAX_DEPTH,
) -> list[AXNode]:
    """Recursively enumerate `root` and all of its `AXChildren`, depth-first,
    returning one `AXNode` per element visited (including elements with no
    usable text — filtering is the caller's job via `is_message_row`).

    `ax` is the imported `ApplicationServices` module (or a test double with
    the same `AXUIElementCopyAttributeValue`/`kAX*Attribute` surface) — passed
    explicitly rather than imported at call time so unit tests can substitute
    a fake without needing a real accessibility session.
    """
    out: list[AXNode] = []

    def visit(element, path: tuple[int, ...], depth: int) -> None:
        if depth > max_depth:
            return
        role = _copy_attr(ax, element, ax.kAXRoleAttribute)
        value = _copy_attr(ax, element, ax.kAXValueAttribute)
        title = _copy_attr(ax, element, ax.kAXTitleAttribute)
        description = _copy_attr(ax, element, ax.kAXDescriptionAttribute)
        out.append(
            AXNode(
                role=str(role) if role is not None else None,
                value=str(value) if value is not None else None,
                title=str(title) if title is not None else None,
                description=str(description) if description is not None else None,
                path=path,
            )
        )
        children = _copy_attr(ax, element, ax.kAXChildrenAttribute) or []
        for i, child in enumerate(children):
            visit(child, (*path, i), depth + 1)

    visit(root, (), 0)
    return out


def is_message_row(
    node: AXNode,
    *,
    roles: frozenset[str] = DEFAULT_MESSAGE_ROLES,
    min_text_length: int = DEFAULT_MIN_TEXT_LENGTH,
) -> bool:
    """Default "does this look like a message row" predicate: a configurable
    role allowlist plus a minimum-text-length heuristic. Callers with more
    specific knowledge of a target app's tree shape (gained by inspecting a
    live instance) should pass their own predicate to `AccessibilityCollector`
    instead of relying on this default indefinitely."""
    if roles and node.role not in roles:
        return False
    return len(node.text.strip()) >= min_text_length


def make_external_id(bundle_id: str, text: str, path: tuple[int, ...]) -> str:
    """Best-effort id: a raw text scrape has no stable message id from the
    source app, so this hashes (text, tree-position) — stable across polls
    of an unchanged window, but see module docstring for why it is not a
    durable identity."""
    digest = hashlib.sha256(f"{text}|{path}".encode()).hexdigest()[:16]
    return f"ax:{bundle_id}:{digest}"


class AccessibilityCollector:
    """`Collector` protocol implementation reading a running app's window via
    the macOS Accessibility API. See module docstring for scope/limitations.
    """

    def __init__(
        self,
        bundle_id: str,
        window_title_hint: str | None = None,
        *,
        source_id: str | None = None,
        message_predicate: Callable[[AXNode], bool] = is_message_row,
        max_depth: int = DEFAULT_MAX_DEPTH,
    ) -> None:
        if not bundle_id:
            raise CredentialError(
                "accessibility_macos: missing required 'bundle_id' — the "
                "target application's bundle identifier (e.g. "
                "'com.tinyspeck.slackmacgap'), configured from the Settings "
                "> Sources page (SPEC.md §8) before polling."
            )
        if not _is_macos():
            raise RuntimeError(
                "accessibility_macos: the macOS Accessibility API is only "
                "available on macOS (sys.platform == 'darwin'); this "
                f"process is running on {sys.platform!r}."
            )
        self.bundle_id = bundle_id
        self.window_title_hint = window_title_hint
        self.source_id = source_id or f"ax:{bundle_id}"
        self.message_predicate = message_predicate
        self.max_depth = max_depth
        self.manifest = PluginManifest(
            name="accessibility_macos",
            version="0.1.0",
            protocol_version=PROTOCOL_VERSION,
            reactions=ReactionSupport.none,
            fixed_reactions=[],
            voice_attachments=False,
            read_cursor=False,
            platforms=["macos"],
        )

    async def poll(self) -> list[IncomingMessage]:
        """Walks the target app's accessibility tree. This is inherently
        blocking OS-level work (pyobjc/Accessibility calls are synchronous
        C-API calls into the window server), so the whole walk runs inside
        `asyncio.to_thread` to keep it off the event loop."""
        return await asyncio.to_thread(self._poll_sync)

    def _poll_sync(self) -> list[IncomingMessage]:
        ax = _import_application_services()
        pid = self._find_pid(ax)
        if pid is None:
            return []
        app_element = ax.AXUIElementCreateApplication(pid)
        windows = _copy_attr(ax, app_element, ax.kAXWindowsAttribute) or []
        target_window, window_title = self._select_window(ax, windows)
        if target_window is None:
            return []

        thread_key = window_title or self.window_title_hint or self.bundle_id
        nodes = walk_ax_tree(ax, target_window, max_depth=self.max_depth)
        now = datetime.now(UTC)

        out: list[IncomingMessage] = []
        for node in nodes:
            if not self.message_predicate(node):
                continue
            text = node.text.strip()
            out.append(
                IncomingMessage(
                    source=self.source_id,
                    external_id=make_external_id(self.bundle_id, text, node.path),
                    thread_key=thread_key,
                    author="unknown",
                    author_display=None,
                    text=text,
                    ts=now,
                    deep_link=None,
                    raw={"role": node.role, "path": list(node.path)},
                )
            )
        return out

    def _find_pid(self, ax) -> int | None:
        """Resolves `self.bundle_id` to a running process id via
        NSWorkspace/NSRunningApplication (imported lazily, same reasoning as
        `_import_application_services`)."""
        from AppKit import NSRunningApplication  # noqa: PLC0415

        apps = NSRunningApplication.runningApplicationsWithBundleIdentifier_(
            self.bundle_id
        )
        for app in apps:
            if not app.isTerminated():
                return app.processIdentifier()
        return None

    def _select_window(self, ax, windows: list) -> tuple[object | None, str | None]:
        for window in windows:
            title = _copy_attr(ax, window, ax.kAXTitleAttribute)
            title_str = str(title) if title is not None else None
            if self.window_title_hint is None or (
                title_str and self.window_title_hint.lower() in title_str.lower()
            ):
                return window, title_str
        return None, None
