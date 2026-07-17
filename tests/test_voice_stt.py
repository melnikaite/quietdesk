"""Tests for `quietdesk.voice.stt.transcribe` (SPEC.md §9).

Unit tests use `httpx.MockTransport` to exercise the real multipart-request
plumbing and response parsing without touching the network. A live smoke
test at the bottom proves the same plumbing against the real LocalAI/Whisper
server -- a synthesized short WAV tone (via Python's stdlib `wave` module)
stands in for a real speech sample, since the goal is proving the HTTP
multipart round trip and response parsing work, not transcription accuracy
of a tone.
"""

from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

import httpx
import pytest

from quietdesk.config import AppConfig
from quietdesk.voice.stt import STTError, transcribe


def _write_test_wav(path: Path, *, seconds: float = 1.0, sample_rate: int = 16000) -> None:
    n = int(sample_rate * seconds)
    with wave.open(str(path), "w") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n):
            value = int(3000 * math.sin(2 * math.pi * 440 * i / sample_rate))
            frames += struct.pack("<h", value)
        f.writeframes(bytes(frames))


@pytest.mark.asyncio
async def test_transcribe_posts_multipart_and_returns_text(tmp_path: Path):
    audio_path = tmp_path / "voice.wav"
    _write_test_wav(audio_path)

    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["content_type"] = request.headers.get("content-type", "")
        captured["body"] = request.content
        return httpx.Response(200, json={"text": "hello from whisper"})

    config = AppConfig()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        text = await transcribe(http_client, config, audio_path)

    assert text == "hello from whisper"
    assert captured["url"] == f"{config.llm.base_url}/audio/transcriptions"
    assert captured["content_type"].startswith("multipart/form-data")
    assert b'name="model"' in captured["body"]
    assert config.voice.stt_model.encode() in captured["body"]
    assert b'name="file"' in captured["body"]
    assert b"voice.wav" in captured["body"]


@pytest.mark.asyncio
async def test_transcribe_raises_on_http_error(tmp_path: Path):
    audio_path = tmp_path / "voice.wav"
    _write_test_wav(audio_path)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "boom"})

    config = AppConfig()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        with pytest.raises(STTError):
            await transcribe(http_client, config, audio_path)


@pytest.mark.asyncio
async def test_transcribe_raises_on_missing_text_field(tmp_path: Path):
    audio_path = tmp_path / "voice.wav"
    _write_test_wav(audio_path)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"unexpected": "shape"})

    config = AppConfig()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        with pytest.raises(STTError):
            await transcribe(http_client, config, audio_path)


@pytest.mark.asyncio
async def test_transcribe_raises_for_missing_file(tmp_path: Path):
    config = AppConfig()
    async with httpx.AsyncClient() as http_client:
        with pytest.raises(STTError):
            await transcribe(http_client, config, tmp_path / "does-not-exist.wav")


# --- live smoke test against the real LocalAI/Whisper server -----------------


@pytest.mark.asyncio
async def test_transcribe_live_against_real_whisper(tmp_path: Path):
    config = AppConfig()
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as http_client:
        try:
            resp = await http_client.get(f"{config.llm.base_url}/models")
            resp.raise_for_status()
            model_ids = {m.get("id") for m in resp.json().get("data", [])}
        except httpx.HTTPError as exc:
            pytest.skip(f"LocalAI not reachable for the live smoke test: {exc}")
        if config.voice.stt_model not in model_ids:
            pytest.skip(f"{config.voice.stt_model!r} not loaded at {config.llm.base_url}")

        audio_path = tmp_path / "tone.wav"
        _write_test_wav(audio_path, seconds=2.0)

        text = await transcribe(http_client, config, audio_path)
        print(f"\nlive transcribe() of a synthesized tone returned: {text!r}")
        # A pure sine tone has no real speech content -- this only proves the
        # HTTP multipart round trip and response parsing work end-to-end
        # against the real server, not transcription accuracy. Whisper
        # typically returns some (possibly nonsensical or empty) text rather
        # than erroring on non-speech audio.
        assert isinstance(text, str)
