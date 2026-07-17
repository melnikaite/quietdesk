"""Tests for `POST/DELETE /api/messages/{id}/reactions` and
`GET /api/reactions/frequent` (SPEC.md §8/§11) -- the HTTP surface over the
already-existing `service.add_reaction`/`remove_reaction`, plus per-emoji
usage tracking (migration 0009_reaction_frequency.sql).
"""

from __future__ import annotations

import sqlite3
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


def _first_message_id(client: TestClient) -> int:
    task = client.get("/api/tasks").json()[0]
    detail = client.get(f"/api/tasks/{task['id']}").json()
    return detail["threads"][0]["messages"][0]["id"]


def test_post_reaction_adds_it_and_it_shows_up_in_task_detail(client):
    task = client.get("/api/tasks").json()[0]
    message_id = _first_message_id(client)

    resp = client.post(f"/api/messages/{message_id}/reactions", json={"emoji": "👍"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["forwarded_to_source"] is False  # no sender_registry wired

    detail = client.get(f"/api/tasks/{task['id']}").json()
    all_reactions = [r for t in detail["threads"] for m in t["messages"] for r in m["reactions"]]
    assert any(r["emoji"] == "👍" for r in all_reactions)


def test_post_reaction_404s_for_unknown_message(client):
    resp = client.post("/api/messages/999999/reactions", json={"emoji": "👍"})
    assert resp.status_code == 404


def test_delete_reaction_removes_it(client):
    task = client.get("/api/tasks").json()[0]
    message_id = _first_message_id(client)
    client.post(f"/api/messages/{message_id}/reactions", json={"emoji": "🎉"})

    resp = client.delete(f"/api/messages/{message_id}/reactions/🎉")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"

    detail = client.get(f"/api/tasks/{task['id']}").json()
    all_reactions = [r for t in detail["threads"] for m in t["messages"] for r in m["reactions"]]
    assert not any(r["emoji"] == "🎉" for r in all_reactions)


def test_delete_reaction_404s_for_unknown_message(client):
    resp = client.delete("/api/messages/999999/reactions/👍")
    assert resp.status_code == 404


def test_frequent_reactions_ranks_by_use_count(client):
    message_id = _first_message_id(client)

    for _ in range(3):
        client.post(f"/api/messages/{message_id}/reactions", json={"emoji": "👍"})
        client.delete(f"/api/messages/{message_id}/reactions/👍")
    for _ in range(1):
        client.post(f"/api/messages/{message_id}/reactions", json={"emoji": "🎉"})

    resp = client.get("/api/reactions/frequent")
    assert resp.status_code == 200
    frequent = resp.json()
    emojis_in_order = [r["emoji"] for r in frequent]
    assert emojis_in_order.index("👍") < emojis_in_order.index("🎉")
    thumbs = next(r for r in frequent if r["emoji"] == "👍")
    assert thumbs["use_count"] == 3


def test_frequent_reactions_respects_limit(client):
    message_id = _first_message_id(client)
    for emoji in ["👍", "🎉", "❤️", "😂", "🙏", "🔥", "👀"]:
        client.post(f"/api/messages/{message_id}/reactions", json={"emoji": emoji})

    resp = client.get("/api/reactions/frequent", params={"limit": 3})
    assert len(resp.json()) == 3


class _FakeSender:
    """Minimal fake matching the `Sender` protocol's reaction methods,
    used to prove `create_app(..., sender_registry=...)` actually reaches
    `service.add_reaction`/`remove_reaction` (SPEC.md §11)."""

    source_id = "slack:enneo"
    manifest = None

    def __init__(self):
        self.added: list[tuple[str, str]] = []
        self.removed: list[tuple[str, str]] = []

    async def send_reply(self, thread_key, text, reply_to_external_id):
        raise NotImplementedError

    async def send_voice(self, thread_key, audio_path, reply_to_external_id):
        raise NotImplementedError

    async def add_reaction(self, message_external_id, emoji):
        self.added.append((message_external_id, emoji))

    async def remove_reaction(self, message_external_id, emoji):
        self.removed.append((message_external_id, emoji))

    async def mark_read(self, thread_key, up_to_external_id):
        raise NotImplementedError


def test_sender_registry_wiring_forwards_reactions_to_the_source(tmp_path: Path):
    import asyncio

    db_path = tmp_path / "sender-test.db"
    asyncio.run(generate_fixtures_main(db_path, reset=True))
    config = AppConfig(data_dir=tmp_path)
    fake_sender = _FakeSender()
    app = create_app(config, db_path, sender_registry={"slack:enneo": fake_sender})

    with TestClient(app) as c:
        task = next(t for t in c.get("/api/tasks").json() if "Acme" in t["title"])
        detail = c.get(f"/api/tasks/{task['id']}").json()
        message = detail["threads"][0]["messages"][0]

        resp = c.post(f"/api/messages/{message['id']}/reactions", json={"emoji": "🙌"})
        assert resp.status_code == 200
        assert resp.json()["forwarded_to_source"] is True
        assert fake_sender.added == [(message["external_id"], "🙌")]

        resp = c.delete(f"/api/messages/{message['id']}/reactions/🙌")
        assert resp.status_code == 200
        assert resp.json()["forwarded_to_source"] is True
        assert fake_sender.removed == [(message["external_id"], "🙌")]


def test_reaction_use_count_persists_across_add_and_delete(client):
    """Deleting a reaction must not undo its recorded usage -- use_count
    tracks how often the emoji was ever chosen, not the message's current
    reaction state."""
    message_id = _first_message_id(client)
    client.post(f"/api/messages/{message_id}/reactions", json={"emoji": "✅"})
    client.delete(f"/api/messages/{message_id}/reactions/✅")

    conn = sqlite3.connect(client.db_path)
    row = conn.execute(
        "SELECT use_count FROM reaction_uses WHERE emoji = ?", ("✅",)
    ).fetchone()
    conn.close()
    assert row == (1,)
