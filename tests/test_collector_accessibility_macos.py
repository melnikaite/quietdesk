"""Tests for AccessibilityCollector (SPEC.md §3 fallback ladder, rung 2).

Two genuinely different kinds of test live here, and it matters which is
which:

- `Test*Mocked` classes below use a fake `ApplicationServices`-shaped object
  (`FakeAX`) — no real accessibility session, no real GUI, safe to run in
  CI/headless. These verify the tree-walking/mapping *logic*: recursion,
  the message-row predicate, external_id hashing, IncomingMessage mapping.
- `test_poll_against_live_textedit` is a LIVE test: it shells out to
  `osascript` to make TextEdit create a real document with known text, then
  runs the real `AccessibilityCollector` (real pyobjc, real
  `AXUIElementCreateApplication`/`AXUIElementCopyAttributeValue` calls, real
  window server) and asserts the real text comes back out. This is the
  proof that the mechanism genuinely works against a live accessibility
  tree on this machine — it was run and passed against TextEdit on this
  machine during development (macOS, `ax.AXIsProcessTrusted()` was already
  `True` for the dev shell). It is skipped automatically when not on macOS,
  when the current process isn't accessibility-trusted, or when TextEdit
  can't be scripted (e.g. a CI runner with no GUI session) — those
  environments get a `pytest.skip`, not a false failure.

Nothing here proves anything about Slack's or Microsoft Teams' real
Electron accessibility tree shape — see accessibility_macos.py's module
docstring for why that's genuinely unverifiable without a live logged-in
instance of each.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

from quietdesk.collectors.accessibility_macos import (
    AXNode,
    AccessibilityCollector,
    is_message_row,
    make_external_id,
    walk_ax_tree,
)
from quietdesk.collectors.base import CredentialError
from quietdesk.models import ReactionSupport


# --- Fake ApplicationServices for mocked/logic tests ------------------------


class FakeElement:
    def __init__(self, role=None, value=None, title=None, description=None, children=None):
        self.role = role
        self.value = value
        self.title = title
        self.description = description
        self.children = children or []


class FakeAX:
    """Stands in for the `ApplicationServices` module: same constant names
    and `AXUIElementCopyAttributeValue` (err, value) return convention, but
    operating on plain `FakeElement` trees instead of real `AXUIElementRef`s.
    """

    kAXRoleAttribute = "AXRole"
    kAXValueAttribute = "AXValue"
    kAXTitleAttribute = "AXTitle"
    kAXDescriptionAttribute = "AXDescription"
    kAXChildrenAttribute = "AXChildren"
    kAXWindowsAttribute = "AXWindows"

    def AXUIElementCopyAttributeValue(self, element, attribute, _none):
        mapping = {
            self.kAXRoleAttribute: element.role,
            self.kAXValueAttribute: element.value,
            self.kAXTitleAttribute: element.title,
            self.kAXDescriptionAttribute: element.description,
            self.kAXChildrenAttribute: element.children,
        }
        value = mapping.get(attribute)
        if value is None:
            return (-25205, None)  # kAXErrorNoValue-ish: not present
        return (0, value)

    def AXUIElementCreateApplication(self, pid):
        return f"app-element-for-pid-{pid}"


# --- Mocked tree-walking / predicate / hashing logic ------------------------


def test_walk_ax_tree_recurses_depth_first():
    ax = FakeAX()
    leaf_a = FakeElement(role="AXStaticText", value="row one text")
    leaf_b = FakeElement(role="AXStaticText", value="row two text")
    root = FakeElement(role="AXGroup", children=[leaf_a, leaf_b])

    nodes = walk_ax_tree(ax, root)

    assert [n.text for n in nodes] == ["", "row one text", "row two text"]
    assert nodes[0].path == ()
    assert nodes[1].path == (0,)
    assert nodes[2].path == (1,)


def test_walk_ax_tree_respects_max_depth():
    ax = FakeAX()
    deep = FakeElement(role="AXStaticText", value="too deep")
    mid = FakeElement(role="AXGroup", children=[deep])
    root = FakeElement(role="AXGroup", children=[mid])

    nodes = walk_ax_tree(ax, root, max_depth=1)

    # root (depth 0) and mid (depth 1) are visited; deep (depth 2) is cut off.
    assert [n.text for n in nodes] == ["", ""]


def test_ax_node_text_prefers_value_then_title_then_description():
    node_value = AXNode(role="r", value="v", title="t", description="d", path=())
    node_title = AXNode(role="r", value=None, title="t", description="d", path=())
    node_desc = AXNode(role="r", value=None, title=None, description="d", path=())
    node_none = AXNode(role="r", value=None, title=None, description=None, path=())

    assert node_value.text == "v"
    assert node_title.text == "t"
    assert node_desc.text == "d"
    assert node_none.text == ""


def test_is_message_row_filters_by_role_and_length():
    good = AXNode(role="AXStaticText", value="a real message", title=None, description=None, path=(0,))
    wrong_role = AXNode(role="AXScrollBar", value="0.42", title=None, description=None, path=(1,))
    too_short = AXNode(role="AXStaticText", value="hi", title=None, description=None, path=(2,))

    assert is_message_row(good) is True
    assert is_message_row(wrong_role) is False
    assert is_message_row(too_short, min_text_length=3) is False


def test_make_external_id_is_stable_and_position_sensitive():
    id_a = make_external_id("com.example.app", "hello", (0, 1))
    id_b = make_external_id("com.example.app", "hello", (0, 1))
    id_c = make_external_id("com.example.app", "hello", (0, 2))

    assert id_a == id_b
    assert id_a != id_c
    assert id_a.startswith("ax:com.example.app:")


# --- Mocked full-collector mapping (no real pyobjc/GUI involved) -----------


@pytest.mark.asyncio
async def test_missing_bundle_id_raises_credential_error():
    with pytest.raises(CredentialError):
        AccessibilityCollector(bundle_id="")


def test_manifest_shape():
    if sys.platform != "darwin":
        pytest.skip("AccessibilityCollector only constructs on macOS")
    c = AccessibilityCollector(bundle_id="com.example.app")
    assert c.manifest.reactions == ReactionSupport.none
    assert c.manifest.read_cursor is False
    assert c.manifest.voice_attachments is False
    assert c.manifest.platforms == ["macos"]
    assert c.source_id == "ax:com.example.app"


@pytest.mark.asyncio
async def test_poll_sync_maps_matching_nodes_to_incoming_messages(monkeypatch):
    if sys.platform != "darwin":
        pytest.skip("AccessibilityCollector only constructs on macOS")

    message_row = FakeElement(role="AXStaticText", value="hello from a fake message row")
    noise_row = FakeElement(role="AXScrollBar", value="0.5")
    window = FakeElement(
        role="AXWindow", title="Fake Window", children=[message_row, noise_row]
    )
    app_element = FakeElement(role="AXApplication", children=[])

    class WindowsAX(FakeAX):
        """FakeAX plus a windows list for `app_element`, since `FakeAX`
        alone only knows how to read `AXChildren`/value/title/description
        off a single element, not an application's window list."""


        def AXUIElementCopyAttributeValue(self, element, attribute, _none):
            if attribute == "AXWindows" and element == app_element:
                return (0, [window])
            return super().AXUIElementCopyAttributeValue(element, attribute, _none)

    windows_ax = WindowsAX()

    import quietdesk.collectors.accessibility_macos as mod

    monkeypatch.setattr(mod, "_import_application_services", lambda: windows_ax)
    monkeypatch.setattr(
        windows_ax, "AXUIElementCreateApplication", lambda pid: app_element
    )

    collector = AccessibilityCollector(bundle_id="com.example.app")
    monkeypatch.setattr(collector, "_find_pid", lambda ax_module: 4242)

    messages = await collector.poll()

    assert len(messages) == 1
    assert messages[0].text == "hello from a fake message row"
    assert messages[0].thread_key == "Fake Window"
    assert messages[0].source == "ax:com.example.app"
    assert messages[0].external_id.startswith("ax:com.example.app:")


# --- Live test: real pyobjc, real TextEdit window, real AX tree ------------


def _accessibility_trusted() -> bool:
    try:
        import ApplicationServices as ax
    except ImportError:
        return False
    try:
        return bool(ax.AXIsProcessTrusted())
    except Exception:
        return False


@pytest.mark.asyncio
async def test_poll_against_live_textedit():
    """Genuinely live: opens TextEdit, writes known text into a new
    document via `osascript`, then runs the real AccessibilityCollector
    (real pyobjc calls, real window server) and asserts the real text is
    extracted. Skips (does not fail) when there's no live GUI session or
    accessibility trust available, e.g. a headless CI runner."""
    if sys.platform != "darwin":
        pytest.skip("live Accessibility test only runs on macOS")
    if not _accessibility_trusted():
        pytest.skip("current process is not accessibility-trusted (AXIsProcessTrusted() is False)")

    marker_text = "assistant-live-ax-test-marker-3f9a"
    try:
        subprocess.run(["open", "-a", "TextEdit"], check=True, timeout=10)
        subprocess.run(
            [
                "osascript",
                "-e",
                'tell application "TextEdit" to activate',
                "-e",
                'tell application "TextEdit" to make new document',
                "-e",
                f'tell application "TextEdit" to set text of front document to "{marker_text}"',
            ],
            check=True,
            timeout=10,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
        pytest.skip("could not drive TextEdit via osascript in this environment")

    try:
        collector = AccessibilityCollector(bundle_id="com.apple.TextEdit")
        messages = await collector.poll()

        matches = [m for m in messages if marker_text in m.text]
        assert matches, (
            f"expected to find marker text {marker_text!r} among "
            f"{len(messages)} extracted node(s) from a real live TextEdit "
            "accessibility tree"
        )
        assert matches[0].source == "ax:com.apple.TextEdit"
    finally:
        subprocess.run(
            [
                "osascript",
                "-e",
                'tell application "TextEdit" to close front document saving no',
            ],
            timeout=10,
        )
