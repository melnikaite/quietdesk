"""Tests for the web endpoints wrapping projects (SPEC.md §7.x "Projects"):
CRUD, `set_task_project`'s `session_restart_required` surfacing through
HTTP, `restart_session` + a follow-up turn actually landing in a new
project's cwd, and the `project_suggestion` endpoint's deterministic-match
and Gemma-fallback paths.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from quietdesk.agent.bridge import ClaudeAgentBridge
from quietdesk.config import AppConfig
from quietdesk.storage import connect
from quietdesk.web.app import create_app
from scripts.generate_fixtures import main as generate_fixtures_main


# --- fakes (mirrors tests/test_web_turns.py's shapes) ------------------------


class FakeLLMClient:
    """Returns a canned RouterDecision JSON regardless of prompt content."""

    def __init__(self, intent: str = "agent_task", reasoning: str = "fake"):
        self._response = json.dumps({"intent": intent, "reasoning": reasoning})
        self.calls: list[list[dict]] = []

    async def chat(self, messages: list[dict[str, str]], **kwargs) -> str:
        self.calls.append(messages)
        return self._response


class NeverCalledLLMClient:
    """A fake that fails the test if the router/suggester ever actually calls
    it -- used to prove the deterministic project match skips Gemma
    entirely."""

    async def chat(self, messages: list[dict[str, str]], **kwargs) -> str:
        raise AssertionError("LLM should not have been called (deterministic match should skip it)")


class SuggestingLLMClient:
    """Returns a canned project-suggestion JSON (for the project_suggestion
    endpoint's Gemma-fallback path) -- never used as a router, so `chat` only
    needs to serve that one shape here."""

    def __init__(self, project_id: str, reasoning: str = "matches by description"):
        self._response = json.dumps({"project_id": project_id, "reasoning": reasoning})

    async def chat(self, messages: list[dict[str, str]], **kwargs) -> str:
        return self._response


class FakeTurnQueue:
    def __init__(self):
        self.enqueued: list[dict] = []
        self._next_id = 0

    async def enqueue(self, session_id, prompt, model, mode, *, origin="interactive", route=None):
        self._next_id += 1
        self.enqueued.append(
            {
                "session_id": session_id,
                "prompt": prompt,
                "model": model,
                "mode": mode,
                "origin": origin,
                "route": route,
            }
        )
        return self._next_id


class LazyClaudeAgentBridge:
    """Wraps the real `ClaudeAgentBridge` but defers opening its DB
    connection until the first call actually happens.

    `create_app(...)` is called (and the bridge instance built) before
    `TestClient(app).__enter__()` starts running the app's lifespan inside
    its own persistent event loop, so a connection opened eagerly at
    construction time would be bound to the wrong loop. Deferring the
    `connect()` call to the first `start_session`/`send_turn`/`resume` means
    it happens inside a real request, i.e. inside the TestClient's portal
    loop -- the same loop `app.state.db` itself was opened in.
    """

    def __init__(self, db_path: Path):
        self._db_path = db_path
        self._real: ClaudeAgentBridge | None = None

    async def _ensure(self) -> ClaudeAgentBridge:
        if self._real is None:
            conn = await connect(self._db_path)
            self._real = ClaudeAgentBridge(conn)
        return self._real

    async def start_session(self, task_id: str, cwd: str) -> str:
        real = await self._ensure()
        return await real.start_session(task_id, cwd)

    async def send_turn(self, *args, **kwargs):
        real = await self._ensure()
        async for event in real.send_turn(*args, **kwargs):
            yield event

    async def resume(self, session_id: str) -> None:
        real = await self._ensure()
        await real.resume(session_id)


# --- fixtures -----------------------------------------------------------------


@pytest.fixture()
def client(tmp_path: Path):
    db_path = tmp_path / "test.db"
    import asyncio

    asyncio.run(generate_fixtures_main(db_path, reset=True))
    config = AppConfig(data_dir=tmp_path)
    app = create_app(config, db_path)
    with TestClient(app) as c:
        c.db_path = db_path
        yield c


def _task_id_by_title_substr(client: TestClient, substr: str) -> str:
    tasks = client.get("/api/tasks").json()
    return next(t["id"] for t in tasks if substr in t["title"])


# --- projects CRUD -------------------------------------------------------------


def test_projects_crud_round_trip(client: TestClient):
    resp = client.post(
        "/api/projects",
        json={
            "name": "quietdesk",
            "path": "/Users/m/projects/quietdesk",
            "description": "unified inbox",
            "hints": {"repos": ["enneo/quietdesk"]},
        },
    )
    assert resp.status_code == 200
    project_id = resp.json()["id"]

    listed = client.get("/api/projects").json()
    assert [p["id"] for p in listed] == [project_id]
    assert listed[0]["hints"]["repos"] == ["enneo/quietdesk"]

    resp = client.patch(f"/api/projects/{project_id}", json={"description": "updated"})
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
    listed = client.get("/api/projects").json()
    assert listed[0]["description"] == "updated"
    assert listed[0]["path"] == "/Users/m/projects/quietdesk"  # untouched field preserved

    resp = client.delete(f"/api/projects/{project_id}")
    assert resp.status_code == 200
    assert client.get("/api/projects").json() == []


def test_patch_unknown_project_404s(client: TestClient):
    resp = client.patch("/api/projects/does-not-exist", json={"name": "x"})
    assert resp.status_code == 404


def test_delete_unknown_project_404s(client: TestClient):
    resp = client.delete("/api/projects/does-not-exist")
    assert resp.status_code == 404


def test_set_task_project_surfaces_session_restart_required(client: TestClient):
    project_id = client.post("/api/projects", json={"name": "p1", "path": "/tmp/p1"}).json()["id"]
    # The Acme task has a pre-seeded active session whose cwd is the sandbox
    # path, which differs from /tmp/p1 -- flips session_restart_required.
    task_id = _task_id_by_title_substr(client, "Acme: invoice import")

    resp = client.post(f"/api/tasks/{task_id}/project", json={"project_id": project_id})
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "session_restart_required": True}

    detail = client.get(f"/api/tasks/{task_id}").json()
    assert detail["task"]["project_id"] == project_id


def test_set_task_project_no_restart_when_no_session(client: TestClient):
    project_id = client.post("/api/projects", json={"name": "p1", "path": "/tmp/p1"}).json()["id"]
    task_id = _task_id_by_title_substr(client, "#eng-updates")  # no session in fixtures

    resp = client.post(f"/api/tasks/{task_id}/project", json={"project_id": project_id})
    assert resp.json() == {"status": "ok", "session_restart_required": False}


def test_set_task_project_404s_for_unknown_task(client: TestClient):
    resp = client.post("/api/tasks/does-not-exist/project", json={"project_id": None})
    assert resp.status_code == 404


def test_set_task_project_can_clear_with_null(client: TestClient):
    project_id = client.post("/api/projects", json={"name": "p1", "path": "/tmp/p1"}).json()["id"]
    task_id = _task_id_by_title_substr(client, "#eng-updates")
    client.post(f"/api/tasks/{task_id}/project", json={"project_id": project_id})

    resp = client.post(f"/api/tasks/{task_id}/project", json={"project_id": None})
    assert resp.json() == {"status": "ok", "session_restart_required": False}
    detail = client.get(f"/api/tasks/{task_id}").json()
    assert detail["task"]["project_id"] is None


def test_restart_session_404s_when_no_active_session(client: TestClient):
    task_id = _task_id_by_title_substr(client, "#eng-updates")  # no session
    resp = client.post(f"/api/tasks/{task_id}/restart_session")
    assert resp.status_code == 404


# --- restart_session end-to-end: a follow-up turn lands in the NEW project's cwd --


def test_restart_session_then_turn_lands_in_new_project_cwd(tmp_path: Path):
    import asyncio

    db_path = tmp_path / "test.db"
    asyncio.run(generate_fixtures_main(db_path, reset=True))
    config = AppConfig(data_dir=tmp_path)

    bridge = LazyClaudeAgentBridge(db_path)
    queue = FakeTurnQueue()
    llm = FakeLLMClient("agent_task")
    app = create_app(config, db_path, agent_bridge=bridge, turn_queue=queue, llm_client=llm)

    with TestClient(app) as client:
        task_id = _task_id_by_title_substr(client, "Acme: invoice import")  # has a pre-seeded session

        import sqlite3

        conn = sqlite3.connect(db_path)
        old_session = conn.execute(
            "SELECT session_id, cwd FROM sessions WHERE task_id = ? AND active = 1", (task_id,)
        ).fetchone()
        conn.close()
        assert old_session is not None

        new_project_path = str(tmp_path / "new-project-cwd")
        project_id = client.post(
            "/api/projects", json={"name": "p1", "path": new_project_path}
        ).json()["id"]

        resp = client.post(f"/api/tasks/{task_id}/project", json={"project_id": project_id})
        assert resp.json()["session_restart_required"] is True

        resp = client.post(f"/api/tasks/{task_id}/restart_session")
        assert resp.status_code == 200

        resp = client.post(f"/api/tasks/{task_id}/turns", json={"text": "let's continue here"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["routed"] == "agent_task"
        new_session_id = body["session_id"]
        assert new_session_id != old_session[0]

        conn = sqlite3.connect(db_path)
        active_rows = conn.execute(
            "SELECT session_id, cwd FROM sessions WHERE task_id = ? AND active = 1", (task_id,)
        ).fetchall()
        conn.close()
        assert len(active_rows) == 1
        assert active_rows[0][0] == new_session_id
        assert active_rows[0][1] == new_project_path


# --- claude_mode gating uses the same cwd resolution -------------------------


def test_agent_task_turn_uses_assigned_project_path_as_cwd(tmp_path: Path):
    """The `POST .../turns` agent_task branch resolves cwd from the task's
    assigned project (not just the restart_session flow above)."""
    import asyncio

    db_path = tmp_path / "test.db"
    asyncio.run(generate_fixtures_main(db_path, reset=True))
    config = AppConfig(data_dir=tmp_path)

    class RecordingFakeBridge:
        def __init__(self):
            self.calls: list[tuple[str, str]] = []

        async def start_session(self, task_id: str, cwd: str) -> str:
            self.calls.append((task_id, cwd))
            return "fake-session"

        async def send_turn(self, *a, **kw):
            raise NotImplementedError

        async def resume(self, session_id: str) -> None:
            return None

    bridge = RecordingFakeBridge()
    queue = FakeTurnQueue()
    llm = FakeLLMClient("agent_task")
    app = create_app(config, db_path, agent_bridge=bridge, turn_queue=queue, llm_client=llm)

    with TestClient(app) as client:
        task_id = _task_id_by_title_substr(client, "#eng-updates")
        project_path = str(tmp_path / "some-real-repo")
        project_id = client.post("/api/projects", json={"name": "p1", "path": project_path}).json()["id"]
        client.post(f"/api/tasks/{task_id}/project", json={"project_id": project_id})

        client.post(f"/api/tasks/{task_id}/turns", json={"text": "hello"})

    assert bridge.calls[-1] == (task_id, project_path)


def test_agent_task_turn_falls_back_to_sandbox_cwd_without_a_project(tmp_path: Path):
    import asyncio

    db_path = tmp_path / "test.db"
    asyncio.run(generate_fixtures_main(db_path, reset=True))
    config = AppConfig(data_dir=tmp_path)

    class RecordingFakeBridge:
        def __init__(self):
            self.calls: list[tuple[str, str]] = []

        async def start_session(self, task_id: str, cwd: str) -> str:
            self.calls.append((task_id, cwd))
            return "fake-session"

        async def send_turn(self, *a, **kw):
            raise NotImplementedError

        async def resume(self, session_id: str) -> None:
            return None

    bridge = RecordingFakeBridge()
    queue = FakeTurnQueue()
    llm = FakeLLMClient("agent_task")
    app = create_app(config, db_path, agent_bridge=bridge, turn_queue=queue, llm_client=llm)

    with TestClient(app) as client:
        task_id = _task_id_by_title_substr(client, "#eng-updates")
        client.post(f"/api/tasks/{task_id}/turns", json={"text": "hello"})

    expected_sandbox = str(Path(config.data_dir) / "sessions" / task_id)
    assert bridge.calls[-1] == (task_id, expected_sandbox)


# --- project_suggestion --------------------------------------------------------


def test_project_suggestion_404s_for_unknown_task(client: TestClient):
    resp = client.get("/api/tasks/does-not-exist/project_suggestion")
    assert resp.status_code == 404


def test_project_suggestion_null_when_no_projects_exist(client: TestClient):
    task_id = _task_id_by_title_substr(client, "#eng-updates")
    resp = client.get(f"/api/tasks/{task_id}/project_suggestion")
    assert resp.status_code == 200
    assert resp.json() is None


def test_project_suggestion_null_when_task_already_has_a_project(client: TestClient):
    project_id = client.post("/api/projects", json={"name": "p1", "path": "/tmp/p1"}).json()["id"]
    task_id = _task_id_by_title_substr(client, "#eng-updates")
    client.post(f"/api/tasks/{task_id}/project", json={"project_id": project_id})

    resp = client.get(f"/api/tasks/{task_id}/project_suggestion")
    assert resp.status_code == 200
    assert resp.json() is None


def test_project_suggestion_deterministic_match_skips_gemma(tmp_path: Path):
    """A channel-hint match must be returned without ever calling the LLM --
    verified here with an LLM fake that raises if invoked at all."""
    import asyncio

    db_path = tmp_path / "test.db"
    asyncio.run(generate_fixtures_main(db_path, reset=True))
    config = AppConfig(data_dir=tmp_path)
    app = create_app(config, db_path, llm_client=NeverCalledLLMClient())

    with TestClient(app) as client:
        project_id = client.post(
            "/api/projects",
            json={"name": "quietdesk", "path": "/tmp/quietdesk", "hints": {"channels": ["slack:enneo"]}},
        ).json()["id"]
        task_id = _task_id_by_title_substr(client, "Acme: invoice import")  # slack:enneo source

        resp = client.get(f"/api/tasks/{task_id}/project_suggestion")
        assert resp.status_code == 200
        body = resp.json()
        assert body == {"project_id": project_id, "name": "quietdesk", "reasoning": "matched by channel/repo"}


def test_project_suggestion_falls_back_to_gemma_without_a_deterministic_match(tmp_path: Path):
    import asyncio

    db_path = tmp_path / "test.db"
    asyncio.run(generate_fixtures_main(db_path, reset=True))
    config = AppConfig(data_dir=tmp_path)

    with TestClient(create_app(config, db_path)) as setup_client:
        project_id = setup_client.post(
            "/api/projects", json={"name": "unrelated-project", "path": "/tmp/unrelated"}
        ).json()["id"]

    app = create_app(config, db_path, llm_client=SuggestingLLMClient(project_id))
    with TestClient(app) as client:
        task_id = _task_id_by_title_substr(client, "#eng-updates")  # no thread_refs, no channel hint match

        resp = client.get(f"/api/tasks/{task_id}/project_suggestion")
        assert resp.status_code == 200
        body = resp.json()
        assert body["project_id"] == project_id
        assert body["name"] == "unrelated-project"


def test_project_suggestion_null_when_llm_client_not_wired(client: TestClient):
    # `client` fixture builds create_app(config, db_path) with no llm_client.
    client.post("/api/projects", json={"name": "unrelated-project", "path": "/tmp/unrelated"})
    task_id = _task_id_by_title_substr(client, "#eng-updates")

    resp = client.get(f"/api/tasks/{task_id}/project_suggestion")
    assert resp.status_code == 200
    assert resp.json() is None
