"""Reply / local_query / agent_task input router (SPEC.md §5).

`route()` never lets a broken router response leave the caller without a
decision: on any failure (parse error, validation error, transport error) it
falls back to `agent_task`, the spec's designated safe default.
"""

from __future__ import annotations

import logging

from quietdesk.classify.llm_client import LLMClient, parse_json_response
from quietdesk.classify.prompts import build_router_prompt
from quietdesk.config import AppConfig
from quietdesk.models import RouterDecision, RouterIntent

logger = logging.getLogger(__name__)

# Explicit override prefixes (SPEC.md §5): "/g" forces local_query, "/r"
# forces reply. Checked before any LLM call.
_PREFIX_OVERRIDES: dict[str, RouterIntent] = {
    "/g": RouterIntent.local_query,
    "/r": RouterIntent.reply,
}


def apply_prefix_override(text: str) -> tuple[RouterIntent | None, str]:
    """Strip a leading `/g` or `/r` override prefix.

    Returns `(forced_intent, stripped_text)` if a recognized prefix starts
    the message, or `(None, text)` unchanged otherwise. The prefix must be
    its own leading token (followed by whitespace or end-of-string) so
    prose that merely mentions "/g" mid-sentence can't misfire.
    """
    stripped = text.lstrip()
    for prefix, intent in _PREFIX_OVERRIDES.items():
        if stripped == prefix or stripped.startswith(prefix + " ") or stripped.startswith(prefix + "\n"):
            rest = stripped[len(prefix) :].lstrip()
            return intent, rest
    return None, text


async def route(
    llm_client: LLMClient,
    config: AppConfig,
    user_text: str,
    task_context: str,
) -> RouterDecision:
    """Decide the destination for one chat input.

    Checks the `/g` / `/r` prefix override first; otherwise calls the local model with
    `build_router_prompt` and parses the result into a `RouterDecision`. Any
    failure along the way (unreachable LLM, invalid JSON, a decision that
    doesn't validate) defaults to `agent_task` — never a silent no-op.
    """
    forced_intent, _stripped_text = apply_prefix_override(user_text)
    if forced_intent is not None:
        return RouterDecision(
            intent=forced_intent,
            reasoning=f"explicit override prefix forced {forced_intent.value}",
        )

    prompt = build_router_prompt(user_text, task_context)
    try:
        raw = await llm_client.chat([{"role": "user", "content": prompt}])
        data = parse_json_response(raw)
        return RouterDecision(**data)
    except Exception as exc:
        # Deliberately broad: a broken/unreachable LLM must never leave the
        # router without a decision (SPEC.md §5) — any failure resolves to
        # the safe default, not a raised exception or a hang.
        logger.warning("router failure, defaulting to agent_task: %s", exc)
        return RouterDecision(intent=RouterIntent.agent_task, reasoning=f"router failure: {exc}")
