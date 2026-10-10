"""Speech-to-text via LocalAI's Whisper endpoint (SPEC.md §9).

Reuses the same LocalAI instance as the classifier/router LLM calls
(`config.llm.base_url`) -- Whisper is served at `{base_url}/audio/
transcriptions` under a different model name (`config.voice.stt_model`),
not a separate server. Verified live against the real endpoint (see
`tests/test_voice_stt.py`'s live smoke test): `GET {base_url}/models` lists
both the configured chat model (`qwen3-vl-8b-instruct`, previously
`gemma-4-e4b-it-qat-q4_0`) and `parakeet-cpp-tdt-0.6b-v3`, and a multipart
`POST {base_url}/audio/transcriptions` with `model=parakeet-cpp-tdt-0.6b-v3` and a
short WAV file returns `{"text": "..."}` (OpenAI's Whisper response shape).

This module deliberately takes a plain `httpx.AsyncClient` rather than an
`LLMClient` instance: `LLMClient` (`classify/llm_client.py`, out of this
stream's editable scope) is scoped to JSON `/chat/completions` requests and
exposes no public accessor for its underlying client, so reusing it here
would mean reaching into a private attribute. Both point at the same
`config.llm.base_url` server; callers construct a small dedicated
`httpx.AsyncClient` for this call (e.g. the `voice_message` endpoint in
`web/app.py` opens one with an `async with` block around the `transcribe`
call).
"""

from __future__ import annotations

from pathlib import Path

import httpx

from quietdesk.config import AppConfig


class STTError(RuntimeError):
    """Raised on a transport error, a missing file, or an unusable response.

    Transcription failures must never be swallowed silently -- the caller
    decides how to surface them (e.g. the `voice_message` endpoint turns
    this into a clear 502 rather than a fake success).
    """


_MIME_BY_SUFFIX = {
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".webm": "audio/webm",
}


async def transcribe(http_client: httpx.AsyncClient, config: AppConfig, audio_path: Path) -> str:
    """Transcribe the audio file at `audio_path` via LocalAI's OpenAI-
    compatible `/audio/transcriptions` endpoint (multipart `file` + `model`
    fields) and return the transcript text.

    Raises `STTError` on any failure (unreadable file, transport error, an
    HTTP error status, or a response with no usable `text` field) -- this
    function never swallows a failure itself.
    """
    base_url = config.llm.base_url.rstrip("/")
    url = f"{base_url}/audio/transcriptions"
    mime_type = _MIME_BY_SUFFIX.get(audio_path.suffix.lower(), "application/octet-stream")

    try:
        audio_bytes = audio_path.read_bytes()
    except OSError as exc:
        raise STTError(f"could not read audio file {audio_path}: {exc}") from exc

    files = {"file": (audio_path.name, audio_bytes, mime_type)}
    data = {"model": config.voice.stt_model}
    headers = {}
    if config.llm.api_key is not None:
        # Same server as classify/llm_client.py's chat calls (SPEC.md §4) --
        # an authenticated remote LocalAI needs the same bearer token here.
        headers["Authorization"] = f"Bearer {config.llm.api_key.get_secret_value()}"
    try:
        resp = await http_client.post(url, files=files, data=data, headers=headers)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise STTError(f"STT request to {url} failed: {exc}") from exc

    try:
        body = resp.json()
    except ValueError as exc:
        raise STTError(f"STT response from {url} was not valid JSON: {exc}") from exc

    text = body.get("text")
    if not isinstance(text, str):
        raise STTError(f"STT response from {url} had no usable 'text' field: {body!r}")
    return text
