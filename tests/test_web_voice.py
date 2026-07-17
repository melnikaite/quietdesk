"""Tests for the voice endpoints (SPEC.md §9):
`POST /api/tasks/{id}/voice_message` ("voice as text": transcribe -> Gemma
polish -> the same reply/local_query/agent_task dispatch a typed message
uses) and `POST /api/tasks/{id}/voice_reply` ("voice as voice": synthesize
via xtts, gated behind `config.voice.tts_enabled`).

STT/TTS are monkeypatched at the `quietdesk.web.app` import site so these
are fast/deterministic; `quietdesk.voice.stt`/`.tts` have their own
mocked-transport unit tests plus live smoke tests in
tests/test_voice_stt.py / tests/test_voice_tts.py.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from quietdesk.config import AppConfig
from quietdesk.voice.stt import STTError
from quietdesk.voice.tts import TTSError
from quietdesk.web.app import create_app
from scripts.generate_fixtures import main as generate_fixtures_main


class FakeAgentBridge:
    def __init__(self):
        self._sessions: dict[str, str] = {}
        self._counter = 0

    async def start_session(self, task_id: str, cwd: str) -> str:
        if task_id not in self._sessions:
            self._counter += 1
            self._sessions[task_id] = f"fake-session-{self._counter}"
        return self._sessions[task_id]

    async def send_turn(self, *args, **kwargs):
        raise NotImplementedError

    async def resume(self, session_id: str) -> None:
        return None


class FakeTurnQueue:
    def __init__(self):
        self.enqueued: list[dict] = []
        self._next_id = 0

    async def enqueue(self, session_id, prompt, model, mode, *, origin="interactive", route=None):
        self._next_id += 1
        self.enqueued.append({"session_id": session_id, "prompt": prompt, "route": route})
        return self._next_id


class FakeLLMClient:
    """Routes based on prompt content: the polish prompt vs. the router
    prompt have distinct instruction text, so this fakes both plausibly."""

    def __init__(self, intent: str, polished_text: str = "Polished: following up on pricing."):
        self._route_response = json.dumps({"intent": intent, "reasoning": "fake"})
        self._polished_text = polished_text
        self.calls: list[str] = []

    async def chat(self, messages, **kwargs) -> str:
        content = messages[0]["content"]
        self.calls.append(content)
        if "speech-to-text transcript" in content:
            return self._polished_text
        return self._route_response


WAV_BYTES = b"RIFF....WAVEfmt fake-audio-bytes-for-testing"


@pytest.fixture()
def make_client(tmp_path: Path):
    import asyncio

    opened: list[TestClient] = []

    def _factory(intent: str = "agent_task", *, tts_enabled: bool = False) -> TestClient:
        db_path = tmp_path / f"test-{len(opened)}.db"
        asyncio.run(generate_fixtures_main(db_path, reset=True))
        config = AppConfig(data_dir=tmp_path)
        config.voice.tts_enabled = tts_enabled
        bridge = FakeAgentBridge()
        queue = FakeTurnQueue()
        llm = FakeLLMClient(intent)
        app = create_app(config, db_path, agent_bridge=bridge, turn_queue=queue, llm_client=llm)
        client = TestClient(app)
        client.__enter__()
        client.bridge = bridge
        client.queue = queue
        client.llm = llm
        client.db_path = db_path
        opened.append(client)
        return client

    yield _factory
    for c in opened:
        c.__exit__(None, None, None)


def _first_open_task_id(client: TestClient) -> str:
    return client.get("/api/tasks").json()[0]["id"]


# --- voice_message ("voice as text") -----------------------------------------


def test_voice_message_transcribes_polishes_and_routes(make_client, monkeypatch):
    async def fake_transcribe(http_client, config, audio_path):
        return "uh following up on pricing question"

    monkeypatch.setattr("quietdesk.web.app.transcribe", fake_transcribe)

    client = make_client("agent_task")
    task_id = _first_open_task_id(client)

    resp = client.post(
        f"/api/tasks/{task_id}/voice_message",
        files={"file": ("voice.wav", WAV_BYTES, "audio/wav")},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["routed"] == "agent_task"
    assert body["transcript"] == "uh following up on pricing question"
    assert body["polished_text"] == "Polished: following up on pricing."
    assert len(client.queue.enqueued) == 1
    # the polished text (not the raw transcript) is what actually got queued.
    assert "Polished: following up on pricing." in client.queue.enqueued[0]["prompt"]


def test_voice_message_saves_the_audio_file_under_media_dir(make_client, monkeypatch):
    async def fake_transcribe(http_client, config, audio_path):
        assert audio_path.exists()
        assert audio_path.read_bytes() == WAV_BYTES
        assert audio_path.parent == config.media_dir
        return "hello"

    monkeypatch.setattr("quietdesk.web.app.transcribe", fake_transcribe)

    client = make_client("local_query")
    task_id = _first_open_task_id(client)
    resp = client.post(
        f"/api/tasks/{task_id}/voice_message",
        files={"file": ("note.wav", WAV_BYTES, "audio/wav")},
    )
    assert resp.status_code == 200


def test_voice_message_local_query_route_never_enqueues(make_client, monkeypatch):
    async def fake_transcribe(http_client, config, audio_path):
        return "what did Maria say?"

    monkeypatch.setattr("quietdesk.web.app.transcribe", fake_transcribe)

    client = make_client("local_query")
    task_id = _first_open_task_id(client)
    resp = client.post(
        f"/api/tasks/{task_id}/voice_message",
        files={"file": ("voice.wav", WAV_BYTES, "audio/wav")},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["routed"] == "local_query"
    assert "answer" in body
    assert not client.queue.enqueued


def test_voice_message_stt_failure_returns_502(make_client, monkeypatch):
    async def fake_transcribe(http_client, config, audio_path):
        raise STTError("could not reach whisper")

    monkeypatch.setattr("quietdesk.web.app.transcribe", fake_transcribe)

    client = make_client("agent_task")
    task_id = _first_open_task_id(client)
    resp = client.post(
        f"/api/tasks/{task_id}/voice_message",
        files={"file": ("voice.wav", WAV_BYTES, "audio/wav")},
    )
    assert resp.status_code == 502
    assert not client.queue.enqueued


def test_voice_message_404s_for_unknown_task(make_client, monkeypatch):
    monkeypatch.setattr(
        "quietdesk.web.app.transcribe", lambda *a, **kw: pytest.fail("should not be called")
    )
    client = make_client("agent_task")
    resp = client.post(
        "/api/tasks/does-not-exist/voice_message",
        files={"file": ("voice.wav", WAV_BYTES, "audio/wav")},
    )
    assert resp.status_code == 404


def test_voice_message_unwired_app_is_an_honest_501(tmp_path: Path):
    import asyncio

    db_path = tmp_path / "test.db"
    asyncio.run(generate_fixtures_main(db_path, reset=True))
    config = AppConfig(data_dir=tmp_path)
    app = create_app(config, db_path)
    with TestClient(app) as client:
        task_id = client.get("/api/tasks").json()[0]["id"]
        resp = client.post(
            f"/api/tasks/{task_id}/voice_message",
            files={"file": ("voice.wav", WAV_BYTES, "audio/wav")},
        )
    assert resp.status_code == 501


# --- voice_reply ("voice as voice") -------------------------------------------


def test_voice_reply_disabled_by_default_returns_403(make_client):
    client = make_client("agent_task", tts_enabled=False)
    task_id = _first_open_task_id(client)
    resp = client.post(f"/api/tasks/{task_id}/voice_reply", json={"text": "on it"})
    assert resp.status_code == 403
    assert "opt-in" in resp.json()["detail"]


def test_voice_reply_enabled_returns_synthesized_audio(make_client, monkeypatch):
    async def fake_synthesize(config, text, voice=None):
        assert text == "on it, tomorrow"
        return b"RIFF-fake-wav-bytes"

    monkeypatch.setattr("quietdesk.web.app.synthesize", fake_synthesize)

    client = make_client("agent_task", tts_enabled=True)
    task_id = _first_open_task_id(client)
    resp = client.post(f"/api/tasks/{task_id}/voice_reply", json={"text": "on it, tomorrow"})
    assert resp.status_code == 200
    assert resp.content == b"RIFF-fake-wav-bytes"
    assert resp.headers["content-type"] == "audio/wav"


def test_voice_reply_404s_for_unknown_task(make_client):
    client = make_client("agent_task", tts_enabled=True)
    resp = client.post("/api/tasks/does-not-exist/voice_reply", json={"text": "hi"})
    assert resp.status_code == 404


def test_voice_reply_synthesis_failure_returns_502(make_client, monkeypatch):
    async def fake_synthesize(config, text, voice=None):
        raise TTSError("xtts-server unreachable")

    monkeypatch.setattr("quietdesk.web.app.synthesize", fake_synthesize)

    client = make_client("agent_task", tts_enabled=True)
    task_id = _first_open_task_id(client)
    resp = client.post(f"/api/tasks/{task_id}/voice_reply", json={"text": "hi"})
    assert resp.status_code == 502
