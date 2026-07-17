"""Tests for `POST /api/tasks/{task_id}/claude_mode` (SPEC.md privacy)."""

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


def _task_id_by_title_substr(client: TestClient, substr: str) -> str:
    tasks = client.get("/api/tasks").json()
    return next(t["id"] for t in tasks if substr in t["title"])


def test_set_claude_mode_valid(client: TestClient):
    task_id = _task_id_by_title_substr(client, "#eng-updates")
    resp = client.post(f"/api/tasks/{task_id}/claude_mode", json={"mode": "private"})
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "claude_mode": "private", "claude_mode_source": "manual"}

    detail = client.get(f"/api/tasks/{task_id}").json()
    assert detail["task"]["claude_mode"] == "private"
    assert detail["task"]["claude_mode_source"] == "manual"


def test_set_claude_mode_rejects_invalid_mode(client: TestClient):
    task_id = _task_id_by_title_substr(client, "#eng-updates")
    resp = client.post(f"/api/tasks/{task_id}/claude_mode", json={"mode": "public"})
    assert resp.status_code == 400


def test_set_claude_mode_404s_for_unknown_task(client: TestClient):
    resp = client.post("/api/tasks/does-not-exist/claude_mode", json={"mode": "auto"})
    assert resp.status_code == 404
