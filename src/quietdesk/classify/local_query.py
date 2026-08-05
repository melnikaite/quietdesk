"""Local-query answering (SPEC.md §5) and voice-transcript polishing (§9).

`answer_local_query` answers a question about the wrapper's own locally-
stored data -- thread summary, who said what, why a priority was set,
translation, a short draft -- using ONLY the given task context. It never
consults Claude and its answer is never added to a Claude session's context
(SPEC.md §5): the web layer must not insert anything into `turns` for this
path.

Follows the same robustness pattern as `classify/router.py` and
`classify/project_suggester.py`, adapted for a plain-text (not JSON) answer:
no repair loop is needed since there's no schema to validate, but any LLM
failure must still never raise -- it returns a clear, honest string instead,
so a broken/unreachable local model can never crash the endpoint that calls
this.

`polish_voice_transcript` is a small, related helper for SPEC.md §9's "voice
as text" flow: lightly cleans up a raw STT transcript using thread context,
without changing its meaning. Kept in this module rather than a new file
since it's the same shape of "one plain-text call to the local model that
must never raise" as `answer_local_query`.
"""

from __future__ import annotations

import logging

from quietdesk.classify.llm_client import LLMClient, sanitize_input_text
from quietdesk.config import AppConfig

logger = logging.getLogger(__name__)

_UNREACHABLE_MESSAGE = "Couldn't reach the local model to answer that."

_LOCAL_QUERY_INSTRUCTIONS = """\
You answer a user's question about their own personal work inbox, using ONLY
the task context given below (thread summaries, participants, messages,
priority/category reasoning, translation requests, etc). Answer plainly and
concisely, in the same language as the question when that's reasonable
(e.g. translate on request). If the given context does not contain enough
information to answer, say so plainly instead of guessing -- never invent
facts that aren't in the context. Do not use tools and do not take any
action -- just answer directly in plain text (no JSON, no markdown code
fences).\
"""


def build_local_query_prompt(user_text: str, task_context: str) -> str:
    return (
        f"{_LOCAL_QUERY_INSTRUCTIONS}\n\n"
        f"--- Task context ---\n{sanitize_input_text(task_context)}\n--- End context ---\n\n"
        f"User question: {sanitize_input_text(user_text)}\n"
    )


async def answer_local_query(
    llm_client: LLMClient, config: AppConfig, user_text: str, task_context: str
) -> str:
    """Answer a local_query-routed chat input from `task_context` alone.

    Returns the raw (sanitized) model response text. On any LLM failure
    (unreachable server, transport error, an empty response) this returns
    `_UNREACHABLE_MESSAGE` rather than raising -- never crash the endpoint
    over an answerable-instantly feature failing to answer instantly.
    """
    prompt = build_local_query_prompt(user_text, task_context)
    try:
        raw = await llm_client.chat([{"role": "user", "content": prompt}])
    except Exception as exc:  # noqa: BLE001 - an unreachable/broken LLM must never raise here
        logger.warning("local_query answer failed: %s", exc)
        return _UNREACHABLE_MESSAGE

    answer = raw.strip()
    return answer if answer else _UNREACHABLE_MESSAGE


_POLISH_INSTRUCTIONS = """\
You lightly clean up a raw speech-to-text transcript of a voice message the
user is about to send, using the given thread context (participants,
language, tone) to fix obvious STT artifacts (misheard words, filler words,
missing punctuation) and nudge tone toward what fits the thread -- WITHOUT
changing its meaning or adding/removing any actual content. Output ONLY the
cleaned-up text, nothing else -- no preamble, no quotes, no markdown.\
"""


async def polish_voice_transcript(
    llm_client: LLMClient, config: AppConfig, transcript: str, task_context: str
) -> str:
    """Lightly polish a raw STT transcript using thread context (SPEC.md §9
    "voice as text": "transcribed, then polished by the local model using
    thread context ... producing an editable draft").

    On any LLM failure, returns the raw transcript unchanged rather than
    raising or blocking the voice_message endpoint -- an unpolished but
    correct draft beats losing the message entirely.
    """
    if not transcript.strip():
        return transcript

    prompt = (
        f"{_POLISH_INSTRUCTIONS}\n\n"
        f"--- Thread context ---\n{sanitize_input_text(task_context)}\n--- End context ---\n\n"
        f"Raw transcript: {sanitize_input_text(transcript)}\n"
    )
    try:
        raw = await llm_client.chat([{"role": "user", "content": prompt}])
    except Exception as exc:  # noqa: BLE001 - never let a broken/unreachable LLM raise here
        logger.warning("voice transcript polish failed, using raw transcript: %s", exc)
        return transcript

    polished = raw.strip()
    return polished if polished else transcript
