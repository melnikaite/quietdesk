"""Async client for the local model via LocalAI's OpenAI-compatible endpoint.

This bundles the "stability kit" needed to get reliable structured output out
of a small quantized local model (hard-won knowledge from other projects
running the same LocalAI setup — see
``~/.claude/new-project-conventions.md`` and SPEC.md §4.8). The kit was
originally hardened against ``gemma-4-e4b-it-qat-q4_0`` and the project has
since switched to ``qwen3-vl-8b-instruct``; each item below says which parts
are still-relevant precautions vs. which were specific to the old model:

- ``reasoning_effort: "none"`` is sent on every request. This was mandatory
  for Gemma ("low" didn't help and anything higher burned the completion
  budget on hidden thinking instead of the actual answer). Qwen has no
  thinking mode, so the setting is now a no-op rather than a fix for
  anything — kept because it costs nothing and remains harmless, not
  because it's still doing work.
- If ``content`` comes back empty, some LocalAI/llama.cpp builds route the
  actual text into ``reasoning_content`` instead (an artifact of how the
  chat template handles the "none" effort setting on a thinking-capable
  model) — fall back to reading that field. This was a Gemma-era
  workaround; since Qwen has no thinking mode, this path should never
  trigger in practice anymore, but the fallback is deliberately left in
  place rather than deleted — it costs nothing to keep and protects against
  the same failure mode resurfacing on a future model swap.
- Markdown code fences (```` ```json ... ``` ```` or ```` ``` ... ``` ````)
  wrapping the JSON are stripped before parsing, since a small local model
  tends to wrap JSON in fences unless told very explicitly not to, and
  sometimes even then.
- Chat-template control tokens are stripped out of *input* documents before
  they're embedded in a prompt — a real Slack/email message could
  legitimately contain these literal strings, and left in place they can
  confuse the local model's chat template into believing a new turn has
  started. The regex below strips both Gemma's turn tokens
  (``<start_of_turn>``, ``<end_of_turn>``) and ChatML-style tokens used by
  Qwen and others (``<|im_start|>``, ``<|im_end|>``, ``<|endoftext|>``) —
  deliberately kept model-agnostic so a future model swap doesn't silently
  reopen this gap.
- ``response_format`` (OpenAI ``json_schema`` mode): manually verified
  against the live server that LocalAI's endpoint accepts this parameter
  without error, but does **not** reliably enforce it against the local
  model — a request with a schema requiring several fields came back with
  only one of them populated and no error raised (observed against
  ``gemma-4-e4b-it-qat-q4_0``; not re-verified against ``qwen3-vl-8b-instruct``).
  Structured output therefore relies on prompting + the repair loop in
  ``classify/classifier.py``, not on this parameter. ``chat()`` still
  forwards ``response_schema`` as a best-effort ``response_format`` hint
  (harmless, occasionally helps on other models/backends) but callers must
  never treat it as a guarantee.
"""

from __future__ import annotations

import json
import re
from typing import Any

import httpx

from quietdesk.config import AppConfig

# Chat-template control tokens that must never reach the model embedded
# inside an untrusted input document (message text, thread title, ...) — a
# real message could legitimately contain these literal substrings, and left
# in place they risk being interpreted by the local model as real turn
# boundaries rather than as quoted text. Covers both Gemma's turn tokens
# (<start_of_turn>/<end_of_turn>) and Qwen's ChatML-style tokens
# (<|im_start|>/<|im_end|>/<|endoftext|>) plus a couple of other common
# special tokens (<bos>/<eos>) — kept broad and model-agnostic on purpose so
# switching the configured model again doesn't require touching this regex.
_CONTROL_TOKEN_RE = re.compile(
    r"<\|im_start\|>|<\|im_end\|>|<start_of_turn>|<end_of_turn>|<\|endoftext\|>|<bos>|<eos>"
)

# A response that is entirely a ```json ... ``` or ``` ... ``` fence, with
# nothing else outside it.
_FENCE_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```\s*$", re.DOTALL)


class LLMError(RuntimeError):
    """Raised on preflight failure or an unrecoverable transport error."""


def sanitize_input_text(text: str) -> str:
    """Strip chat-template control tokens out of an untrusted input document.

    Apply this to every piece of external text (message body, thread title,
    user chat input, ...) embedded into a prompt — never to the prompt
    scaffolding/instructions themselves.
    """
    return _CONTROL_TOKEN_RE.sub("", text)


def strip_code_fences(content: str) -> str:
    """Strip a wrapping ```json ... ``` or ``` ... ``` fence, if present."""
    stripped = content.strip()
    match = _FENCE_RE.match(stripped)
    if match:
        return match.group(1).strip()
    return stripped


def parse_json_response(content: str) -> Any:
    """Parse the model's raw text into JSON, tolerating markdown fences.

    A bare JSON array is wrapped as ``{"items": [...]}`` — every current
    callsite in this codebase (Classification, RouterDecision) expects an
    object, so this keeps ``json.loads`` + validation uniform; a caller that
    genuinely wants a list back should read ``result["items"]``.

    Raises ``json.JSONDecodeError`` on unparseable content — callers (the
    classifier/router repair loops) are expected to catch that.
    """
    cleaned = strip_code_fences(content)
    data = json.loads(cleaned)
    if isinstance(data, list):
        return {"items": data}
    return data


class LLMClient:
    """Thin async wrapper around LocalAI's OpenAI-compatible chat endpoint."""

    def __init__(self, config: AppConfig, http_client: httpx.AsyncClient | None = None) -> None:
        self._config = config
        self._base_url = config.llm.base_url.rstrip("/")
        self._model = config.llm.model
        self._client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(config.llm.timeout_seconds)
        )
        self._owns_client = http_client is None

    def _auth_headers(self) -> dict[str, str]:
        """`base_url` need not be local (SPEC.md §4) -- send `Authorization`
        only when an `api_key` is actually configured, so an unauthenticated
        local LocalAI server (the common case) sees no header at all."""
        if self._config.llm.api_key is None:
            return {}
        return {"Authorization": f"Bearer {self._config.llm.api_key.get_secret_value()}"}

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> LLMClient:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def preflight(self) -> None:
        """Verify the configured model is actually served, at startup.

        ``GET {base_url}/models`` and raise ``LLMError`` if the configured
        model isn't listed. Call this once at startup, not per request —
        it's a network round trip and the model list doesn't change at
        runtime.
        """
        url = f"{self._base_url}/models"
        try:
            resp = await self._client.get(url, headers=self._auth_headers())
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise LLMError(f"LLM preflight failed: could not reach {url}: {exc}") from exc

        data = resp.json()
        model_ids = {m.get("id") for m in data.get("data", [])}
        if self._model not in model_ids:
            raise LLMError(
                f"LLM preflight failed: configured model {self._model!r} not found at "
                f"{url} (available: {sorted(filter(None, model_ids))})"
            )

    async def chat(
        self,
        messages: list[dict[str, str]],
        response_schema: dict | None = None,
    ) -> str:
        """Send a chat completion request and return the raw text content.

        ``response_schema`` is forwarded as a best-effort ``response_format``
        hint — see the module docstring for why it must never be relied on
        for actual conformance. Real schema enforcement is prompting (see
        ``classify/prompts.py``) plus the repair loop (``classify/classifier.py``).
        """
        body: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "reasoning_effort": self._config.llm.reasoning_effort,
        }
        if response_schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "response", "schema": response_schema},
            }

        url = f"{self._base_url}/chat/completions"
        try:
            resp = await self._client.post(url, json=body, headers=self._auth_headers())
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise LLMError(f"LLM chat request failed: {exc}") from exc

        data = resp.json()
        choice = data["choices"][0]["message"]
        content = choice.get("content") or ""
        if not content.strip():
            # Some LocalAI/llama.cpp builds put the text in reasoning_content
            # even with reasoning_effort="none", for a thinking-capable model.
            # This was observed on gemma-4-e4b-it-qat-q4_0; qwen3-vl-8b-instruct
            # has no thinking mode, so this path should no longer trigger --
            # the fallback stays regardless, since it costs nothing and is a
            # cheap defense against the same issue on a future model swap.
            content = choice.get("reasoning_content") or ""
        return content
