"""Thread classification via the local Gemma model.

Implements the mandatory repair loop (SPEC.md §4.8): on invalid JSON or a
failed `Classification(**data)` validation, retry with the validation error
folded into the prompt, up to `config.classification.repair_attempts` times.
If every attempt fails, fall back to a safe, clearly-marked default rather
than dropping the thread silently.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from quietdesk.classify.llm_client import LLMClient, parse_json_response
from quietdesk.classify.prompts import build_classification_prompt
from quietdesk.config import AppConfig
from quietdesk.models import Category, Classification, Environment

logger = logging.getLogger(__name__)

# JSON-schema hint passed to LLMClient.chat() — folded into the request as a
# best-effort response_format, never relied on for enforcement (see
# classify/llm_client.py's module docstring). Real conformance comes from the
# prompt text plus this module's repair loop.
CLASSIFICATION_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "urgency": {"type": "integer", "minimum": 1, "maximum": 3},
        "importance": {"type": "integer", "minimum": 1, "maximum": 3},
        "clients_affected": {"type": "array", "items": {"type": "string"}},
        "environment": {"type": "string", "enum": [e.value for e in Environment]},
        "category": {
            "type": "string",
            "enum": [c.value for c in Category if c != Category.unknown],
        },
        "resolved_by_other": {"type": "boolean"},
        "requires_user_decision": {"type": "boolean"},
    },
    "required": ["title", "urgency", "importance", "environment", "category"],
}

# Process-lifetime counter of classifications that exhausted the repair loop
# and fell back to the safe default (SPEC.md §4.8's "counted failure
# metric"). Deliberately simple — a module-level counter, not a persisted
# metrics table; a caller wanting history can sample this or wrap
# classify_thread itself.
repair_failure_count = 0


def _field(row: Any, name: str, default: Any = None) -> Any:
    """Read a field off either a mapping/sqlite Row or an attribute-style
    object — thread_row may be either depending on the caller."""
    try:
        value = row[name]
    except (KeyError, IndexError, TypeError):
        value = getattr(row, name, default)
    return value if value is not None else default


async def fetch_few_shot_components(conn: Any, prompt_name: str = "classifier") -> list[str]:
    """Load enabled few_shot/prior `prompt_components` content for a prompt
    (SPEC.md §6). storage.py doesn't expose a dedicated accessor for this
    yet, so this is a small direct query against its connection — call it
    once per classification and pass the result into `classify_thread`.
    """
    cursor = await conn.execute(
        "SELECT content FROM prompt_components "
        "WHERE prompt_name = ? AND kind IN ('few_shot', 'prior') AND enabled = 1 "
        "ORDER BY id",
        (prompt_name,),
    )
    rows = await cursor.fetchall()
    return [row["content"] for row in rows]


def resolve_title_update(thread_row: Any, classification: Classification) -> str | None:
    """Return the title that should be written to `threads.title`, or None
    if the row should be left untouched.

    SPEC.md §4.2/§8: a manual thread rename is sticky. On first
    classification `threads.title_source` is still its default 'auto', so
    the classifier's title is applied; once a user manually renames the
    thread (`title_source='manual'`), reclassification never overwrites it
    again. `classify_thread` itself takes no DB connection, so actually
    writing this value to storage is the caller's job — this is a pure
    decision function.
    """
    title_source = _field(thread_row, "title_source", "auto")
    if title_source == "manual":
        return None
    return classification.title


def _fallback_classification(thread_row: Any) -> Classification:
    fallback_title = _field(thread_row, "title", None) or "Untitled"
    return Classification(
        title=fallback_title,
        urgency=2,
        importance=2,
        environment=Environment.unknown,
        category=Category.unknown,
        clients_affected=[],
    )


async def classify_thread(
    llm_client: LLMClient,
    config: AppConfig,
    thread_row: Any,
    messages: Sequence[Any],
    clients_yaml: str,
    few_shot_components: Sequence[str] = (),
) -> Classification:
    """Classify one thread, with a repair loop on invalid model output.

    `thread_row` needs `title` and `summary` fields (mapping- or attribute-
    style; see `_field`); `messages` are the thread's messages in
    chronological order (same row shape, needing `author`/`author_display`/
    `text`/`ts`). `few_shot_components` is the already-fetched list of
    enabled `prompt_components` content strings (see
    `fetch_few_shot_components`) — appended to the prompt as learned
    corrections.

    On repair-loop exhaustion, returns the safe fallback
    `Classification(urgency=2, importance=2, environment=unknown,
    category=unknown, clients_affected=[])` and increments
    `repair_failure_count`.
    """
    global repair_failure_count

    thread_title = _field(thread_row, "title", None)
    summary = _field(thread_row, "summary", None)

    base_prompt = build_classification_prompt(
        thread_title,
        messages,
        clients_yaml,
        config.classification.char_budget,
        summary=summary,
    )
    if few_shot_components:
        examples = "\n".join(f"- {component}" for component in few_shot_components)
        base_prompt += f"\n--- Learned corrections (apply if relevant) ---\n{examples}\n"

    chat_messages = [{"role": "user", "content": base_prompt}]
    last_error: str | None = None
    attempts = 1 + max(config.classification.repair_attempts, 0)

    for attempt in range(attempts):
        prompt_messages = chat_messages
        if last_error is not None:
            prompt_messages = chat_messages + [
                {
                    "role": "user",
                    "content": (
                        f"Your previous response was invalid: {last_error}\n"
                        "Return ONLY a corrected JSON object matching the required "
                        "schema, nothing else — no markdown fences, no explanation."
                    ),
                }
            ]

        raw = await llm_client.chat(prompt_messages, response_schema=CLASSIFICATION_RESPONSE_SCHEMA)
        try:
            data = parse_json_response(raw)
            return Classification(**data)
        except (ValueError, TypeError) as exc:
            # ValueError covers json.JSONDecodeError and pydantic's
            # ValidationError; TypeError covers e.g. a bare JSON array/scalar
            # that can't be splatted into Classification(**data).
            last_error = str(exc)
            logger.warning(
                "classification attempt %d/%d failed: %s", attempt + 1, attempts, last_error
            )

    repair_failure_count += 1
    logger.error(
        "classification repair loop exhausted after %d attempts for thread=%s, "
        "falling back to safe default: %s",
        attempts,
        _field(thread_row, "id", "?"),
        last_error,
    )
    return _fallback_classification(thread_row)
