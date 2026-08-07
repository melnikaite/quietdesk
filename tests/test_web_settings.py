"""Tests for the Settings-page endpoints (SPEC.md §8): sources GET/PATCH and
the config GET/PATCH round-trip for notification overrides."""

from __future__ import annotations

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from quietdesk.config import AppConfig
from quietdesk.web.app import create_app
from scripts.generate_fixtures import main as generate_fixtures_main


@pytest.fixture()
def client(tmp_path: Path):
    import asyncio

    db_path = tmp_path / "test.db"
    asyncio.run(generate_fixtures_main(db_path, reset=True))
    config = AppConfig(data_dir=tmp_path)
    app = create_app(config, db_path)
    with TestClient(app) as c:
        c.db_path = db_path
        yield c


# --- sources -------------------------------------------------------------------


def test_get_sources_lists_fixture_sources(client: TestClient):
    resp = client.get("/api/sources")
    assert resp.status_code == 200
    body = resp.json()
    ids = {s["id"] for s in body}
    assert "slack:enneo" in ids
    row = next(s for s in body if s["id"] == "slack:enneo")
    assert set(row.keys()) == {
        "id", "kind", "display_name", "enabled", "status", "last_error",
        "default_claude_mode", "default_project_id", "identity",
    }
    assert row["default_claude_mode"] == "on_demand"
    # the fixture generator never populates identity_json -- an
    # unresolved identity cache must read back as None, not an error.
    assert row["identity"] is None


def test_get_sources_surfaces_a_resolved_identity(client: TestClient):
    import json

    conn = __import__("sqlite3").connect(client.db_path)
    conn.execute(
        "UPDATE sources SET identity_json = ? WHERE id = 'slack:enneo'",
        (json.dumps({
            "identity": {"external_id": "U123", "display_name": "Robin Kline", "handles": []},
            "resolved_at": "2026-07-17T00:00:00.000000Z",
        }),),
    )
    conn.commit()
    conn.close()

    row = next(s for s in client.get("/api/sources").json() if s["id"] == "slack:enneo")
    assert row["identity"] == {"external_id": "U123", "display_name": "Robin Kline", "handles": []}


def test_get_sources_surfaces_none_for_corrupt_identity_json(client: TestClient):
    conn = __import__("sqlite3").connect(client.db_path)
    conn.execute("UPDATE sources SET identity_json = ? WHERE id = 'slack:enneo'", ("not json",))
    conn.commit()
    conn.close()

    row = next(s for s in client.get("/api/sources").json() if s["id"] == "slack:enneo")
    assert row["identity"] is None


def test_patch_source_updates_enabled_and_mode(client: TestClient):
    resp = client.patch(
        "/api/sources/slack:enneo", json={"enabled": False, "default_claude_mode": "private"}
    )
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}

    row = next(s for s in client.get("/api/sources").json() if s["id"] == "slack:enneo")
    assert row["enabled"] is False
    assert row["default_claude_mode"] == "private"


def test_patch_source_rejects_invalid_claude_mode(client: TestClient):
    resp = client.patch("/api/sources/slack:enneo", json={"default_claude_mode": "invalid"})
    assert resp.status_code == 400


def test_patch_source_404s_for_unknown_source(client: TestClient):
    resp = client.patch("/api/sources/does-not-exist", json={"enabled": False})
    assert resp.status_code == 404


def test_patch_source_can_clear_default_project_id_with_null(client: TestClient):
    project_id = client.post("/api/projects", json={"name": "p1", "path": "/tmp/p1"}).json()["id"]
    client.patch("/api/sources/slack:enneo", json={"default_project_id": project_id})
    row = next(s for s in client.get("/api/sources").json() if s["id"] == "slack:enneo")
    assert row["default_project_id"] == project_id

    client.patch("/api/sources/slack:enneo", json={"default_project_id": None})
    row = next(s for s in client.get("/api/sources").json() if s["id"] == "slack:enneo")
    assert row["default_project_id"] is None


def test_patch_source_partial_update_preserves_other_fields(client: TestClient):
    client.patch("/api/sources/slack:enneo", json={"default_claude_mode": "auto"})
    client.patch("/api/sources/slack:enneo", json={"enabled": False})

    row = next(s for s in client.get("/api/sources").json() if s["id"] == "slack:enneo")
    assert row["enabled"] is False
    assert row["default_claude_mode"] == "auto"  # untouched by the second PATCH


# --- config (notifications) ----------------------------------------------------


def test_config_get_returns_app_defaults_with_no_overrides(client: TestClient):
    resp = client.get("/api/config")
    assert resp.status_code == 200
    assert resp.json() == {
        "notifications": {
            "urgency_threshold": 3,
            "prod_action_required_always_notifies": True,
        },
        "locale": "en",
    }


def test_config_patch_overrides_persist_and_round_trip(client: TestClient):
    resp = client.patch("/api/config", json={"notifications": {"urgency_threshold": 2}})
    assert resp.status_code == 200
    assert resp.json()["notifications"]["urgency_threshold"] == 2
    # prod_action_required_always_notifies untouched by a partial patch
    assert resp.json()["notifications"]["prod_action_required_always_notifies"] is True

    resp = client.get("/api/config")
    assert resp.json()["notifications"]["urgency_threshold"] == 2


def test_config_patch_both_fields(client: TestClient):
    resp = client.patch(
        "/api/config",
        json={
            "notifications": {
                "urgency_threshold": 1,
                "prod_action_required_always_notifies": False,
            }
        },
    )
    assert resp.json() == {
        "notifications": {
            "urgency_threshold": 1,
            "prod_action_required_always_notifies": False,
        },
        "locale": "en",
    }
    assert client.get("/api/config").json() == resp.json()


# --- locale (SPEC.md §8: user-selectable UI locale) -------------------------


def test_config_patch_locale_round_trips(client: TestClient):
    resp = client.patch("/api/config", json={"locale": "en"})
    assert resp.status_code == 200
    assert resp.json()["locale"] == "en"

    resp = client.get("/api/config")
    assert resp.json()["locale"] == "en"


def test_config_patch_rejects_unknown_locale(client: TestClient):
    resp = client.patch("/api/config", json={"locale": "xx-not-real"})
    assert resp.status_code == 400

    # rejected patch must not have persisted -- a subsequent GET still shows
    # the prior (default) value, not the invalid one.
    resp = client.get("/api/config")
    assert resp.json()["locale"] == "en"
