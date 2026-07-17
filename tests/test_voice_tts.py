"""Tests for `quietdesk.voice.tts.synthesize` (SPEC.md §9, v2+ opt-in).

Unit tests use `httpx.MockTransport` against the REAL, verified xtts-server
shape (`POST /v1/synthesize` -> chunked headerless PCM with
x-sample-rate/x-bit-depth/x-channels headers -- confirmed live against the
actual running instance while writing this module, see `voice/tts.py`'s
module docstring). A live smoke test at the bottom probes reachability first
(`probe_reachable`) and only runs the real synthesis call if the server is
actually up, per this stream's instructions.

`synthesize()` constructs its own `httpx.AsyncClient` internally (it isn't
given one, per its signature) -- unit tests intercept that construction by
monkeypatching `httpx.AsyncClient` to a factory that injects
`httpx.MockTransport`, capturing the *original* class first so the factory
doesn't recurse into itself.
"""

from __future__ import annotations

import struct

import httpx
import pytest

from quietdesk.config import AppConfig
from quietdesk.voice.tts import TTSError, probe_reachable, synthesize

_RealAsyncClient = httpx.AsyncClient


def _mock_async_client_factory(handler):
    def _factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return _RealAsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    return _factory


def _fake_pcm_response(request: httpx.Request) -> httpx.Response:
    pcm = struct.pack("<10h", *range(10))
    return httpx.Response(
        200,
        content=pcm,
        headers={
            "content-type": "audio/pcm",
            "x-sample-rate": "24000",
            "x-bit-depth": "16",
            "x-channels": "1",
        },
    )


@pytest.mark.asyncio
async def test_synthesize_wraps_pcm_response_in_a_valid_wav(monkeypatch):
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = request.content
        return _fake_pcm_response(request)

    monkeypatch.setattr(httpx, "AsyncClient", _mock_async_client_factory(handler))

    config = AppConfig()
    audio = await synthesize(config, "hello there")

    assert captured["url"] == f"{config.voice.tts_base_url}/v1/synthesize"
    assert b"hello there" in captured["body"]
    # a valid minimal WAV: RIFF header + WAVE + fmt chunk + data chunk.
    assert audio[:4] == b"RIFF"
    assert audio[8:12] == b"WAVE"
    assert audio[12:16] == b"fmt "
    assert audio[36:40] == b"data"
    pcm_in_wav = audio[44:]
    assert len(pcm_in_wav) == 20  # 10 int16 samples


@pytest.mark.asyncio
async def test_synthesize_passes_speaker_when_voice_given(monkeypatch):
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.content
        return _fake_pcm_response(request)

    monkeypatch.setattr(httpx, "AsyncClient", _mock_async_client_factory(handler))

    config = AppConfig()
    await synthesize(config, "hi", voice="Sofia Hellen")
    assert b"Sofia Hellen" in captured["body"]


@pytest.mark.asyncio
async def test_synthesize_raises_tts_error_on_http_failure(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "boom"})

    monkeypatch.setattr(httpx, "AsyncClient", _mock_async_client_factory(handler))

    config = AppConfig()
    with pytest.raises(TTSError):
        await synthesize(config, "hi")


# --- live reachability probe + smoke test against the real xtts-server ------


@pytest.mark.asyncio
async def test_probe_reachable_against_real_server_or_absence():
    """Never raises regardless of whether xtts-server is actually running --
    this IS the reachability check other tests/callers should use."""
    config = AppConfig()
    reachable = await probe_reachable(config)
    print(f"\nxtts-server reachable at {config.voice.tts_base_url}: {reachable}")
    assert isinstance(reachable, bool)


@pytest.mark.asyncio
async def test_synthesize_live_against_real_xtts_server():
    config = AppConfig()
    if not await probe_reachable(config):
        pytest.skip(f"xtts-server not reachable at {config.voice.tts_base_url}")

    audio = await synthesize(config, "This is a live synthesis test.")
    print(f"\nlive synthesize() returned {len(audio)} bytes")
    assert audio[:4] == b"RIFF"
    assert audio[8:12] == b"WAVE"
    assert len(audio) > 44  # header plus at least some PCM data
