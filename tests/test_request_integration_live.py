"""Real end-to-end test of `POST /api/sources/request_integration` (SPEC.md
§12 v2 "add integration" for a brand-new collector kind) against the live
`claude_agent_sdk` / Claude Code CLI -- no mocks. A real Claude session is
spawned (via the same `ClaudeAgentBridge`/`PersistedSessionQueue` every other
Claude turn in this app goes through), asked to write a trivial,
dependency-free collector plugin, and the file it produces is proven to be
real by loading it through the actual dynamic plugin loader
(`quietdesk.plugins.loader.discover_manifests`/`load_collector_class`) --
the same path a real daemon poll would use.

Skipped automatically if the CLI can't be located/run in this environment
(no `claude` binary, no auth), same convention as tests/test_bridge_live.py.
Everywhere else this runs for real, costs a small amount of real API usage,
and can take a couple of minutes (writing + self-checking a file is more
work than the one-line echo tests in test_bridge_live.py), hence the long
timeout below.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
import yaml
from claude_agent_sdk import CLIConnectionError, CLINotFoundError, ProcessError
from starlette.testclient import TestClient

from quietdesk.agent.bridge import ClaudeAgentBridge
from quietdesk.agent.queue import PersistedSessionQueue
from quietdesk.config import AppConfig
from quietdesk.models import PluginManifest
from quietdesk.plugins.loader import PluginLoadError, load_collector_class
from quietdesk.storage import connect
from quietdesk.web.app import create_app
from scripts.generate_fixtures import main as generate_fixtures_main

LIVE_TIMEOUT = 300

DESCRIPTION = (
    "a trivial synthetic-style collector with zero external dependencies and no "
    "network calls at all -- its poll() must simply return an empty list every "
    "time. This is purely to smoke-test the plugin-loading mechanism end to end, "
    "not a real message source. Keep it as small as possible."
)


def _wait_for_turn(db_path: Path, queued_turn_id: int, timeout: float) -> dict:
    """Polls `turn_queue` (via a fresh connection each time, since the real
    bridge/queue own the other one) until the row leaves pending/running."""
    import sqlite3

    deadline = time.time() + timeout
    while time.time() < deadline:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT status, error FROM turn_queue WHERE id = ?", (queued_turn_id,)
        ).fetchone()
        conn.close()
        if row is not None and row["status"] in ("done", "failed"):
            return dict(row)
        time.sleep(2)
    raise TimeoutError(f"turn_queue row {queued_turn_id} still {row['status'] if row else '?'} after {timeout}s")


@pytest.mark.asyncio
async def test_request_integration_live_writes_a_loadable_plugin(tmp_path):
    db_path = tmp_path / "test.db"
    await generate_fixtures_main(db_path, reset=True)

    conn = await connect(db_path)
    config = AppConfig(data_dir=tmp_path)
    bridge = ClaudeAgentBridge(conn)
    queue = PersistedSessionQueue(conn, bridge, config)

    app = create_app(config, db_path, agent_bridge=bridge, turn_queue=queue)

    try:
        with TestClient(app) as client:
            resp = client.post(
                "/api/sources/request_integration", json={"description": DESCRIPTION}
            )
            assert resp.status_code == 202
            body = resp.json()
            queued_turn_id = body["queued_turn_id"]
            slug = body["slug"]

            try:
                result = await asyncio.get_event_loop().run_in_executor(
                    None, _wait_for_turn, db_path, queued_turn_id, LIVE_TIMEOUT
                )
            except TimeoutError as exc:
                pytest.fail(str(exc))

            assert result["status"] == "done", f"turn failed: {result['error']}"
    except (CLINotFoundError, CLIConnectionError, ProcessError) as exc:
        pytest.skip(f"claude_agent_sdk CLI not usable in this environment: {exc}")
    finally:
        await conn.close()

    target_dir = config.plugins_dir / slug
    manifest_candidates = list(target_dir.glob("**/*.plugin.yaml")) if target_dir.exists() else []
    if not manifest_candidates:
        # Fall back to a wider search directly under plugins_dir in case the
        # session picked a slightly different directory name than our own
        # `_slugify` would have -- still proves a real plugin got written,
        # just not necessarily at the exact path we suggested.
        manifest_candidates = list(config.plugins_dir.glob("**/*.plugin.yaml"))
    assert manifest_candidates, (
        f"no *.plugin.yaml found under {config.plugins_dir} after a 'done' turn -- "
        "the session completed but did not produce the requested plugin manifest."
    )
    manifest_path = manifest_candidates[0]

    data = yaml.safe_load(manifest_path.read_text())
    manifest = PluginManifest(**data)  # must actually match the real schema
    assert manifest.collector_module
    assert manifest.collector_class

    # Real dynamic-loader path (quietdesk.plugins.loader), same one a live
    # daemon poll uses -- proves the .py file is real, importable Python
    # that defines the class the manifest claims it does.
    try:
        cls = load_collector_class(manifest.collector_module, manifest.collector_class)
    except PluginLoadError as exc:
        pytest.fail(f"generated plugin did not load: {exc}")
    assert isinstance(cls, type)
