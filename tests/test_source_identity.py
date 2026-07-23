"""Tests for the per-source identity cache (`sources.identity_json`,
`main._parse_identity_envelope`/`_persist_identity`) that `_poll_once`
wires up around a collector's optional `whoami()` (models.py's `identity`
capability flag, mirroring `read_cursor`).

Uses a small identity-aware fake collector (loaded as a real out-of-package
plugin, same mechanism `tests/test_plugin_loader.py`'s `DummyCollector`
uses) rather than a real Slack/Telegram/Graph collector, so these tests
exercise `_poll_once`'s own resolve/cache/reuse logic in isolation from any
one platform's API shape. The fake collector's `whoami()` call count and
returned identity are driven through two tiny marker files in `tmp_path`
(not class-level state), because `plugins.loader._load_module_from_file`
re-imports the module fresh -- with a brand new class object -- on every
single `discover_manifests`/`instantiate_collector` call, exactly like a
real `_poll_once` iteration does for every source, every poll.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from quietdesk import main as main_module
from quietdesk.config import AppConfig
from quietdesk.storage import connect, invalidate_source_identity

FAKE_COLLECTOR_MODULE = '''
import json
from pathlib import Path

from quietdesk.models import IncomingMessage, PluginManifest, ReactionSupport, SourceIdentity

CALLS_FILE = Path({calls_file!r})
IDENTITY_FILE = Path({identity_file!r})


class FakeIdentityCollector:
    def __init__(self, source_id="fake:test", identity=None):
        self.source_id = source_id
        self._identity = identity
        self.manifest = PluginManifest(
            name="fake_identity",
            version="0.1.0",
            protocol_version="1.0",
            reactions=ReactionSupport.none,
            identity=True,
        )

    async def whoami(self):
        if self._identity is not None:
            return self._identity
        n = int(CALLS_FILE.read_text()) if CALLS_FILE.exists() else 0
        CALLS_FILE.write_text(str(n + 1))
        data = json.loads(IDENTITY_FILE.read_text())
        self._identity = SourceIdentity(**data)
        return self._identity

    async def poll(self):
        return []
'''

FAKE_MANIFEST_YAML = """
name: fake_identity
version: 0.1.0
protocol_version: "1.0"
reactions: none
identity: true
collector_module: {module_path}
collector_class: FakeIdentityCollector
"""


@pytest.fixture
def fake_identity_plugin(tmp_path):
    """Writes the fake collector + its manifest into a dedicated plugin dir
    (returned separately from `tmp_path` itself, so it can be handed to
    `AppConfig(data_dir=...)` as the directory whose `plugins_dir` holds
    it) plus the two marker files the module reads/writes."""
    plugin_dir = tmp_path / "plugin_src"
    plugin_dir.mkdir()
    calls_file = tmp_path / "whoami_calls.txt"
    identity_file = tmp_path / "identity.json"
    identity_file.write_text(json.dumps({"external_id": "user-1", "display_name": "Robin Kline", "handles": []}))

    module_path = plugin_dir / "fake_identity_collector.py"
    module_path.write_text(
        FAKE_COLLECTOR_MODULE.format(calls_file=str(calls_file), identity_file=str(identity_file))
    )

    data_dir = tmp_path / "data"
    (data_dir / "plugins").mkdir(parents=True)
    manifest_path = data_dir / "plugins" / "fake_identity.plugin.yaml"
    manifest_path.write_text(FAKE_MANIFEST_YAML.format(module_path=str(module_path)))

    return data_dir, calls_file, identity_file


@pytest.fixture
async def identity_db(tmp_path):
    conn = await connect(tmp_path / "identity.db")
    await conn.execute(
        "INSERT INTO sources (id, kind, display_name, config_json, enabled, default_claude_mode) "
        "VALUES ('fake:test', 'fake_identity', 'Fake identity source', '{}', 1, 'auto')"
    )
    await conn.commit()
    try:
        yield conn
    finally:
        await conn.close()


class _NullLLMClient:
    pass


class _NullBridge:
    async def start_session(self, *a, **kw):
        raise AssertionError("not expected to be called in these tests")


class _NullQueue:
    async def enqueue(self, *a, **kw):
        raise AssertionError("not expected to be called in these tests")


@pytest.mark.asyncio
async def test_first_poll_resolves_and_persists_identity(fake_identity_plugin, identity_db):
    data_dir, calls_file, _ = fake_identity_plugin
    config = AppConfig(data_dir=data_dir)

    await main_module._poll_once(identity_db, config, _NullLLMClient(), _NullBridge(), _NullQueue())

    assert calls_file.read_text() == "1"
    row = await (await identity_db.execute("SELECT identity_json FROM sources WHERE id = 'fake:test'")).fetchone()
    envelope = json.loads(row["identity_json"])
    assert envelope["identity"]["external_id"] == "user-1"
    assert envelope["identity"]["display_name"] == "Robin Kline"
    assert "resolved_at" in envelope


@pytest.mark.asyncio
async def test_second_poll_reuses_cached_identity_without_calling_whoami_again(
    fake_identity_plugin, identity_db
):
    data_dir, calls_file, _ = fake_identity_plugin
    config = AppConfig(data_dir=data_dir)

    await main_module._poll_once(identity_db, config, _NullLLMClient(), _NullBridge(), _NullQueue())
    await main_module._poll_once(identity_db, config, _NullLLMClient(), _NullBridge(), _NullQueue())

    # whoami() only ever resolved once across both polls -- the second
    # poll's freshly-instantiated collector got the cached identity
    # pre-seeded via the constructor instead of re-resolving it.
    assert calls_file.read_text() == "1"


@pytest.mark.asyncio
async def test_expired_ttl_triggers_a_fresh_whoami_call(fake_identity_plugin, identity_db):
    data_dir, calls_file, _ = fake_identity_plugin
    config = AppConfig(data_dir=data_dir)

    await main_module._poll_once(identity_db, config, _NullLLMClient(), _NullBridge(), _NullQueue())
    assert calls_file.read_text() == "1"

    # Backdate resolved_at past _IDENTITY_TTL, simulating a long-stale cache.
    row = await (await identity_db.execute("SELECT identity_json FROM sources WHERE id = 'fake:test'")).fetchone()
    envelope = json.loads(row["identity_json"])
    stale_resolved_at = (datetime.now(UTC) - main_module._IDENTITY_TTL - timedelta(days=1)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
    envelope["resolved_at"] = stale_resolved_at
    await identity_db.execute(
        "UPDATE sources SET identity_json = ? WHERE id = 'fake:test'", (json.dumps(envelope),)
    )
    await identity_db.commit()

    await main_module._poll_once(identity_db, config, _NullLLMClient(), _NullBridge(), _NullQueue())

    assert calls_file.read_text() == "2"


@pytest.mark.asyncio
async def test_identity_change_is_logged_and_still_persisted(fake_identity_plugin, identity_db, caplog):
    """A re-resolve (here: forced via TTL expiry, same trigger as
    `test_expired_ttl_triggers_a_fresh_whoami_call`) that comes back with a
    DIFFERENT `external_id` than what was cached -- most likely this
    source's credentials were rotated to a different account -- must log a
    visible warning (CLAUDE.md: nothing changes silently) while still
    updating the cache, rather than either silently swapping identities or
    refusing to ever update once cached."""
    data_dir, calls_file, identity_file = fake_identity_plugin
    config = AppConfig(data_dir=data_dir)

    await main_module._poll_once(identity_db, config, _NullLLMClient(), _NullBridge(), _NullQueue())

    # Simulate credentials having been rotated to a different account, and
    # force a re-resolve via TTL expiry (NOT invalidate_source_identity --
    # that would erase the "previous" identity needed to detect the change
    # in the first place, same as a genuine live rotation: the old identity
    # is still on record right up until the new whoami() result replaces it).
    identity_file.write_text(json.dumps({"external_id": "user-2", "display_name": "Someone Else", "handles": []}))
    row = await (await identity_db.execute("SELECT identity_json FROM sources WHERE id = 'fake:test'")).fetchone()
    envelope = json.loads(row["identity_json"])
    stale_resolved_at = (datetime.now(UTC) - main_module._IDENTITY_TTL - timedelta(days=1)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
    envelope["resolved_at"] = stale_resolved_at
    await identity_db.execute(
        "UPDATE sources SET identity_json = ? WHERE id = 'fake:test'", (json.dumps(envelope),)
    )
    await identity_db.commit()

    with caplog.at_level("WARNING"):
        await main_module._poll_once(identity_db, config, _NullLLMClient(), _NullBridge(), _NullQueue())

    assert any("identity changed" in r.message for r in caplog.records)
    row = await (await identity_db.execute("SELECT identity_json FROM sources WHERE id = 'fake:test'")).fetchone()
    envelope = json.loads(row["identity_json"])
    assert envelope["identity"]["external_id"] == "user-2"


@pytest.mark.asyncio
async def test_whoami_failure_is_non_fatal_and_leaves_identity_unresolved(fake_identity_plugin, identity_db):
    data_dir, _, identity_file = fake_identity_plugin
    identity_file.unlink()  # whoami() will raise FileNotFoundError reading it
    config = AppConfig(data_dir=data_dir)

    # Must not raise -- a whoami() failure is isolated exactly like a
    # collector instantiation/poll failure, never fatal to the whole loop.
    await main_module._poll_once(identity_db, config, _NullLLMClient(), _NullBridge(), _NullQueue())

    row = await (await identity_db.execute("SELECT identity_json, status FROM sources WHERE id = 'fake:test'")).fetchone()
    assert row["identity_json"] == "{}"
    assert row["status"] == "ok"  # poll() itself still succeeded (empty result), only whoami() failed


def test_parse_identity_envelope_treats_corrupt_json_as_absent(caplog):
    with caplog.at_level("WARNING"):
        identity, resolved_at = main_module._parse_identity_envelope("not json")
    assert identity is None
    assert resolved_at is None
    assert any("corrupt" in r.message for r in caplog.records)


def test_parse_identity_envelope_treats_empty_default_as_absent():
    assert main_module._parse_identity_envelope("{}") == (None, None)
    assert main_module._parse_identity_envelope("") == (None, None)


@pytest.mark.asyncio
async def test_invalidate_source_identity_resets_to_empty(identity_db):
    await identity_db.execute(
        "UPDATE sources SET identity_json = ? WHERE id = 'fake:test'",
        (json.dumps({"identity": {"external_id": "x", "handles": []}, "resolved_at": "2026-01-01T00:00:00.000000Z"}),),
    )
    await identity_db.commit()

    await invalidate_source_identity(identity_db, "fake:test")
    await identity_db.commit()

    row = await (await identity_db.execute("SELECT identity_json FROM sources WHERE id = 'fake:test'")).fetchone()
    assert row["identity_json"] == "{}"
