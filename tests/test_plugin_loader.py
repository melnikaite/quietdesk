"""Tests for the dynamic plugin loader (SPEC.md §12).

Exercises `discover_manifests`/`load_collector_class`/`instantiate_collector`
against BOTH the real built-in manifests (`src/quietdesk/collectors/*.plugin.yaml`)
and a hand-written temp-dir fixture plugin (a trivial dummy `Collector`
implementation + its own `.plugin.yaml`), so the loader is proven against
something that isn't already part of the package.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from quietdesk.config import AppConfig
from quietdesk.models import Collector, PluginManifest
from quietdesk.plugins.loader import (
    PluginLoadError,
    build_sender_registry,
    discover_manifests,
    instantiate_collector,
    instantiate_sender,
    load_collector_class,
)

BUILTIN_COLLECTORS_DIR = __import__("quietdesk.collectors", fromlist=["x"]).__path__[0]


DUMMY_MODULE_SOURCE = '''
from quietdesk.models import IncomingMessage, PluginManifest, ReactionSupport


class DummyCollector:
    """Trivial test-fixture Collector: returns a fixed message built from its
    constructor kwargs, no I/O of any kind."""

    def __init__(self, greeting: str, source_id: str = "dummy:test"):
        self.source_id = source_id
        self.greeting = greeting
        self.manifest = PluginManifest(
            name="dummy",
            version="0.1.0",
            protocol_version="1.0",
            reactions=ReactionSupport.none,
        )

    async def poll(self):
        return [
            IncomingMessage(
                source=self.source_id,
                external_id="dummy-1",
                thread_key="dummy-thread",
                author="tester",
                text=self.greeting,
                ts="2026-07-17T09:00:00Z",
            )
        ]


class ConnAwareCollector:
    """Used to prove instantiate_collector passes a live `conn` through only
    when the constructor actually declares one (see loader.py's docstring)."""

    def __init__(self, greeting: str, conn=None):
        self.source_id = "conn-aware:test"
        self.greeting = greeting
        self.conn = conn
        self.manifest = PluginManifest(name="conn-aware", version="0.1.0", protocol_version="1.0")

    async def poll(self):
        return []


class NeedsRequiredArgCollector:
    """Used to prove instantiate_collector raises a clear, specific error
    when config_json doesn't match the constructor -- never silently skips."""

    def __init__(self, required_secret: str):
        self.source_id = "needs-secret"
        self.manifest = PluginManifest(name="x", version="0.1.0", protocol_version="1.0")

    async def poll(self):
        return []
'''

DUMMY_MANIFEST_YAML = """
name: dummy
version: 0.1.0
protocol_version: "1.0"
reactions: none
collector_module: {module_path}
collector_class: DummyCollector
"""


@pytest.fixture
def dummy_plugin_dir(tmp_path):
    """A temp directory laid out like a `~/.quietdesk/plugins/<name>/` entry:
    a `.py` module (NOT importable as a dotted path -- outside the
    `quietdesk` package) plus its own `*.plugin.yaml` manifest."""
    plugin_dir = tmp_path / "dummy_plugin"
    plugin_dir.mkdir()
    module_path = plugin_dir / "dummy_collector.py"
    module_path.write_text(DUMMY_MODULE_SOURCE)

    manifest_path = plugin_dir / "dummy.plugin.yaml"
    manifest_path.write_text(DUMMY_MANIFEST_YAML.format(module_path=str(module_path)))

    return plugin_dir, module_path


def test_discover_manifests_finds_builtin_collectors():
    results = discover_manifests([Path(BUILTIN_COLLECTORS_DIR)])
    names = {manifest.name for _, manifest in results}
    assert {"slack", "telegram", "mail_imap", "mail_graph", "synthetic_test"} <= names

    slack_manifest = next(m for _, m in results if m.name == "slack")
    assert slack_manifest.collector_module == "quietdesk.collectors.slack"
    assert slack_manifest.collector_class == "SlackCollector"


def test_discover_manifests_finds_a_user_plugin_in_a_temp_dir(dummy_plugin_dir):
    plugin_dir, _ = dummy_plugin_dir
    results = discover_manifests([plugin_dir])
    assert len(results) == 1
    path, manifest = results[0]
    assert path.name == "dummy.plugin.yaml"
    assert manifest.name == "dummy"
    assert manifest.collector_class == "DummyCollector"


def test_discover_manifests_skips_unparseable_manifest_and_logs(tmp_path, caplog):
    bad = tmp_path / "broken.plugin.yaml"
    bad.write_text("this is: [not, valid manifest structure\nreactions: none")
    good = tmp_path / "good.plugin.yaml"
    good.write_text(yaml.safe_dump({"name": "good", "version": "0.1.0", "protocol_version": "1.0"}))

    with caplog.at_level("WARNING"):
        results = discover_manifests([tmp_path])

    names = {manifest.name for _, manifest in results}
    assert names == {"good"}
    assert any("broken.plugin.yaml" in record.message for record in caplog.records)


def test_load_collector_class_via_dotted_import_builtin():
    cls = load_collector_class("quietdesk.collectors.slack", "SlackCollector")
    assert cls.__name__ == "SlackCollector"


def test_load_collector_class_via_filesystem_path(dummy_plugin_dir):
    _, module_path = dummy_plugin_dir
    cls = load_collector_class(str(module_path), "DummyCollector")
    assert cls.__name__ == "DummyCollector"


def test_load_collector_class_missing_class_raises_clear_error(dummy_plugin_dir):
    _, module_path = dummy_plugin_dir
    with pytest.raises(PluginLoadError, match="NoSuchClass"):
        load_collector_class(str(module_path), "NoSuchClass")


def test_load_collector_class_unimportable_dotted_path_raises():
    with pytest.raises(PluginLoadError):
        load_collector_class("quietdesk.collectors.definitely_not_a_real_module", "X")


@pytest.mark.asyncio
async def test_instantiate_collector_against_temp_dir_fixture(dummy_plugin_dir):
    _, module_path = dummy_plugin_dir
    manifest = PluginManifest(
        name="dummy",
        version="0.1.0",
        protocol_version="1.0",
        collector_module=str(module_path),
        collector_class="DummyCollector",
    )
    source_row = {
        "id": "dummy:test",
        "kind": "dummy",
        "config_json": json.dumps({"greeting": "hello from the fixture plugin"}),
    }

    collector: Collector = instantiate_collector(manifest, source_row)
    assert collector.source_id == "dummy:test"

    messages = await collector.poll()
    assert len(messages) == 1
    assert messages[0].text == "hello from the fixture plugin"


def test_instantiate_collector_passes_conn_when_constructor_declares_it(dummy_plugin_dir):
    _, module_path = dummy_plugin_dir
    manifest = PluginManifest(
        name="conn-aware",
        version="0.1.0",
        protocol_version="1.0",
        collector_module=str(module_path),
        collector_class="ConnAwareCollector",
    )
    source_row = {"id": "conn-aware:test", "config_json": json.dumps({"greeting": "hi"})}
    sentinel_conn = object()

    collector = instantiate_collector(manifest, source_row, conn=sentinel_conn)

    assert collector.conn is sentinel_conn


def test_instantiate_collector_omits_conn_when_constructor_lacks_it(dummy_plugin_dir):
    """DummyCollector.__init__ has no `conn` parameter -- passing conn= to
    instantiate_collector must not raise (and must not silently forward it
    as an unexpected kwarg)."""
    _, module_path = dummy_plugin_dir
    manifest = PluginManifest(
        name="dummy",
        version="0.1.0",
        protocol_version="1.0",
        collector_module=str(module_path),
        collector_class="DummyCollector",
    )
    source_row = {"id": "dummy:test", "config_json": json.dumps({"greeting": "hi"})}

    collector = instantiate_collector(manifest, source_row, conn=object())

    assert not hasattr(collector, "conn")


def test_instantiate_collector_without_module_wiring_raises_clearly():
    manifest = PluginManifest(name="incomplete", version="0.1.0", protocol_version="1.0")
    with pytest.raises(PluginLoadError, match="collector_module"):
        instantiate_collector(manifest, {"id": "x", "config_json": "{}"})


def test_instantiate_collector_mismatched_config_json_raises_specific_error(dummy_plugin_dir):
    """The load-bearing convention: config_json's keys must match the
    collector's constructor kwargs exactly. A missing required key must
    raise loudly, not silently construct a broken/half-configured collector
    or (worse) silently skip the source."""
    _, module_path = dummy_plugin_dir
    manifest = PluginManifest(
        name="needs_secret",
        version="0.1.0",
        protocol_version="1.0",
        collector_module=str(module_path),
        collector_class="NeedsRequiredArgCollector",
    )
    source_row = {"id": "needs-secret:test", "config_json": json.dumps({"wrong_key": "value"})}

    with pytest.raises(PluginLoadError, match="NeedsRequiredArgCollector"):
        instantiate_collector(manifest, source_row)


def test_instantiate_collector_bad_config_json_raises():
    manifest = PluginManifest(
        name="dummy",
        version="0.1.0",
        protocol_version="1.0",
        collector_module="quietdesk.collectors.synthetic_test",
        collector_class="SyntheticTestCollector",
    )
    with pytest.raises(PluginLoadError, match="config_json"):
        instantiate_collector(manifest, {"id": "x", "config_json": "not json"})


# --- instantiate_sender / build_sender_registry ------------------------------


def test_instantiate_sender_against_real_slack_manifest():
    """Uses the REAL built-in slack.plugin.yaml wiring (sender_module/
    sender_class), not a dummy fixture -- proves the actual shipped manifest
    is constructible, not just the loader mechanism in the abstract."""
    from quietdesk.outbox.senders import SlackSender

    results = discover_manifests([Path(BUILTIN_COLLECTORS_DIR)])
    manifest = next(m for _, m in results if m.name == "slack")

    sender = instantiate_sender(manifest, {"id": "slack:test", "config_json": json.dumps({"token": "xoxp-test"})})

    assert isinstance(sender, SlackSender)


def test_instantiate_sender_without_module_wiring_raises_clearly():
    manifest = PluginManifest(name="x", version="0.1.0", protocol_version="1.0")
    with pytest.raises(PluginLoadError, match="sender_module"):
        instantiate_sender(manifest, {"id": "x", "config_json": "{}"})


@pytest.mark.asyncio
async def test_build_sender_registry_skips_sources_with_no_sender_wiring(db):
    """The `db` fixture seeds sources (slack:enneo, telegram:personal, ...)
    via generate_fixtures.py with placeholder `config_json` (`{}`) that
    doesn't match any real Sender's constructor kwargs -- proving the
    registry builder skips ungrounded sources quietly rather than raising."""
    registry = await build_sender_registry(db, AppConfig(), [Path(BUILTIN_COLLECTORS_DIR)])
    assert registry == {}


@pytest.mark.asyncio
async def test_build_sender_registry_builds_a_real_sender_for_a_configured_source(db):
    from quietdesk.outbox.senders import SlackSender

    await db.execute(
        "UPDATE sources SET config_json = ? WHERE id = 'slack:enneo'",
        (json.dumps({"token": "xoxp-real-enough-for-construction"}),),
    )
    await db.commit()

    registry = await build_sender_registry(db, AppConfig(), [Path(BUILTIN_COLLECTORS_DIR)])

    assert isinstance(registry["slack:enneo"], SlackSender)
    assert "telegram:personal" not in registry  # config_json still doesn't match TelegramSender


@pytest.mark.asyncio
async def test_build_sender_registry_ignores_disabled_sources(db):
    await db.execute(
        "UPDATE sources SET config_json = ?, enabled = 0 WHERE id = 'slack:enneo'",
        (json.dumps({"token": "xoxp-real-enough-for-construction"}),),
    )
    await db.commit()

    registry = await build_sender_registry(db, AppConfig(), [Path(BUILTIN_COLLECTORS_DIR)])
    assert "slack:enneo" not in registry
