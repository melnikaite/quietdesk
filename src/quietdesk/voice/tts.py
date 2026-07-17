"""Text-to-speech via xtts-server (SPEC.md §9, v2+, strictly opt-in).

Unlike most "typical xtts-server fork" guesses, this was checked against the
actual running instance on this machine (`GET /openapi.json`, `GET
/v1/health`, `GET /v1/speakers`, and a live `POST /v1/synthesize` call --
see the synthesis report / `tests/test_voice_tts.py`'s live smoke test) --
the shape below is VERIFIED, not assumed:

- `GET /v1/health` -> `{"ok": true, "device": ..., "sample_rate": 24000,
  "default_speaker": "...", ...}` -- a cheap reachability probe.
- `GET /v1/speakers` -> `{"speakers": ["Claribel Dervla", "Sofia Hellen",
  ...]}` -- named built-in voices, not a voice-cloned-from-audio API in this
  build (there IS a `reference_audio` field on the synthesize request, but
  no upload endpoint was found to register a new cloned voice from audio --
  treat cloning-from-a-sample as unverified/future work).
- `POST /v1/synthesize` with JSON body `{"text": ..., "lang": "en",
  "speaker": <name-or-null>, "reference_audio": <path-or-null>,
  "stream_chunk_size": 20, "session_id": <str-or-null>}` -> a **chunked,
  headerless** response: `content-type: audio/pcm`, mono 16-bit PCM at
  whatever sample rate `x-sample-rate` reports (24000 on this machine) --
  there is no WAV header on the wire.

`synthesize()` collects the full streamed PCM response and wraps it in a
minimal WAV container (using the `x-sample-rate`/`x-bit-depth`/`x-channels`
response headers) so callers get a self-describing, directly-playable file
rather than a bare PCM blob the caller would otherwise have to know the
format of out-of-band.
"""

from __future__ import annotations

import struct

import httpx

from quietdesk.config import AppConfig


class TTSError(RuntimeError):
    """Raised on a transport error or an unusable response."""


def _wrap_pcm_as_wav(pcm: bytes, *, sample_rate: int, bits_per_sample: int, channels: int) -> bytes:
    """Wrap headerless PCM bytes in a minimal WAV (RIFF) container."""
    block_align = channels * (bits_per_sample // 8)
    byte_rate = sample_rate * block_align
    data_size = len(pcm)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,  # fmt chunk size (PCM)
        1,  # audio format = PCM
        channels,
        sample_rate,
        byte_rate,
        block_align,
        bits_per_sample,
        b"data",
        data_size,
    )
    return header + pcm


def _auth_headers(config: AppConfig) -> dict[str, str]:
    """xtts-server is a separate process/port from the classifier LLM (SPEC.md
    §4) and gets its own optional bearer token for a remote/authenticated
    deployment; omitted entirely for the common local, unauthenticated case."""
    if config.voice.tts_api_key is None:
        return {}
    return {"Authorization": f"Bearer {config.voice.tts_api_key.get_secret_value()}"}


async def probe_reachable(config: AppConfig, timeout_seconds: float = 3.0) -> bool:
    """Cheap `GET /v1/health` reachability check -- callers (tests, and
    anything that wants to skip gracefully rather than fail hard) should use
    this before assuming the optional xtts server is up."""
    base_url = config.voice.tts_base_url.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_seconds)) as client:
            resp = await client.get(f"{base_url}/v1/health", headers=_auth_headers(config))
            resp.raise_for_status()
            return bool(resp.json().get("ok"))
    except (httpx.HTTPError, ValueError):
        return False


async def synthesize(config: AppConfig, text: str, voice: str | None = None) -> bytes:
    """POST `text` to xtts-server's `/v1/synthesize` and return a WAV file's
    bytes (the raw stream is headerless PCM; this wraps it in a minimal WAV
    container using the response's format headers).

    `voice` is passed through as the `speaker` field (one of `GET
    /v1/speakers`'s names) when given; `None` uses the server's default
    speaker. Gating on `config.voice.tts_enabled` (SPEC.md §9's "strictly
    opt-in and off by default") is the caller's responsibility -- the
    `voice_reply` endpoint in `web/app.py` checks the flag and returns an
    explicit 403 when disabled; this function itself always attempts the
    call, so it stays independently testable/mockable.
    """
    base_url = config.voice.tts_base_url.rstrip("/")
    url = f"{base_url}/v1/synthesize"
    payload: dict[str, object] = {"text": text, "lang": "en"}
    if voice:
        payload["speaker"] = voice

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as client:
            async with client.stream(
                "POST", url, json=payload, headers=_auth_headers(config)
            ) as resp:
                resp.raise_for_status()
                sample_rate = int(resp.headers.get("x-sample-rate", "24000"))
                bits_per_sample = int(resp.headers.get("x-bit-depth", "16"))
                channels = int(resp.headers.get("x-channels", "1"))
                chunks = [chunk async for chunk in resp.aiter_bytes()]
    except httpx.HTTPError as exc:
        raise TTSError(f"TTS request to {url} failed: {exc}") from exc

    pcm = b"".join(chunks)
    return _wrap_pcm_as_wav(
        pcm, sample_rate=sample_rate, bits_per_sample=bits_per_sample, channels=channels
    )
