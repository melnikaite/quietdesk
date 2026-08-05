"""Reply composition (SPEC.md §6 "response style corpus" / §11 `draft_reply`).

Today `draft_reply` (service.py / mcp/server.py) writes whatever text it is
given verbatim into the outbox -- there is no LLM step at all, so the user
has to type the actual reply. `compose_reply` is an opt-in drafting aid: it
takes the user's rough intent (a short instruction or bullet points), the
thread's recent context, and a "style corpus" of the user's own past sent
messages on the same channel, and asks the local model to expand that
into a polished reply in the user's own voice.

Same shape as `classify/local_query.py`'s `answer_local_query` /
`polish_voice_transcript` -- a single plain-text (not JSON) call to the
local model that must never raise. On any LLM failure this returns the user's original,
unpolished intent text unchanged rather than raising or blocking the draft
flow -- an unpolished-but-present draft beats losing the message entirely,
same rationale as `polish_voice_transcript`'s fallback.

Strictly a drafting aid: the composed text still only ever reaches the
outbox as a `status='draft'` row (via the existing `service.draft_reply`)
and still requires an explicit `send_reply` call to actually go out --
CLAUDE.md's "outbound messages never leave silently" invariant is untouched
by this module.
"""

from __future__ import annotations

import logging

import aiosqlite

from quietdesk.classify.llm_client import LLMClient, sanitize_input_text
from quietdesk.config import AppConfig

logger = logging.getLogger(__name__)

STYLE_CORPUS_LIMIT = 5
"""How many past sent messages on the same channel to pull as a style
corpus -- a handful is enough to convey tone/greeting/sign-off habits
without ballooning the prompt (this model's char-budget concerns, SPEC.md
§4.4, apply here too even though this path has no repair loop)."""

THREAD_CONTEXT_TAIL_MESSAGES = 20
"""Same rationale as web/app.py's `_CONTEXT_TAIL_MESSAGES_PER_THREAD`:
composing a reply needs recent gist, not a full-thread transcript."""

_COMPOSE_INSTRUCTIONS = """\
You draft a reply to a work conversation thread on the user's behalf, in the
user's own voice. You are given three things: the recent THREAD CONTEXT
(what the other participant(s) said), the user's ROUGH INTENT -- a short
instruction or bullet points, not a literal message -- and a STYLE CORPUS of
a handful of the user's own past sent messages on this same channel.

Expand the rough intent into a complete, natural reply that fits the thread.
Match the style corpus's tone, formality, greeting/sign-off habits, and
typical length -- but never copy any style-corpus message's actual content,
it is there only to show HOW the user writes, not WHAT to say. Stay strictly
faithful to the stated intent: never add commitments, facts, dates, or
claims the user didn't ask for, and never invent context that isn't in the
thread. Output ONLY the drafted reply text -- no preamble, no quotes, no
markdown, no explanation. This produces a DRAFT ONLY: it will be shown to
the user for review before anything is sent, never sent automatically.\
"""


def build_compose_prompt(user_intent: str, thread_context: str, style_corpus: list[str]) -> str:
    corpus_block = (
        "\n".join(f"- {sanitize_input_text(m)}" for m in style_corpus)
        if style_corpus
        else "(none available)"
    )
    return (
        f"{_COMPOSE_INSTRUCTIONS}\n\n"
        f"--- Thread context ---\n{sanitize_input_text(thread_context)}\n--- End context ---\n\n"
        f"--- Style corpus (the user's own past sent messages on this channel) ---\n"
        f"{corpus_block}\n--- End style corpus ---\n\n"
        f"User's rough intent: {sanitize_input_text(user_intent)}\n"
    )


async def compose_reply(
    llm_client: LLMClient,
    config: AppConfig,
    user_intent: str,
    thread_context: str,
    style_corpus: list[str],
) -> str:
    """Composes a polished reply draft from a rough intent, thread context,
    and a style corpus of the user's own past sent messages.

    Returns the raw (sanitized) model response text. On any LLM failure
    (unreachable server, transport error, an empty response), returns
    `user_intent` unchanged rather than raising -- never crash/block a
    drafting aid over a broken local model; a rough-but-present draft
    still beats losing the message entirely.
    """
    if not user_intent.strip():
        return user_intent

    prompt = build_compose_prompt(user_intent, thread_context, style_corpus)
    try:
        raw = await llm_client.chat([{"role": "user", "content": prompt}])
    except Exception as exc:  # noqa: BLE001 - never let a broken/unreachable LLM raise here
        logger.warning("compose_reply failed, falling back to raw intent text: %s", exc)
        return user_intent

    composed = raw.strip()
    return composed if composed else user_intent


async def fetch_style_corpus(
    conn: aiosqlite.Connection, thread_id: str, limit: int = STYLE_CORPUS_LIMIT
) -> list[str]:
    """Pulls up to `limit` of the user's own past sent messages on this
    thread's channel (same `threads.source`), most recent first, from TWO
    sources merged by recency:

    - `outbox` (status='sent') -- replies actually sent through quietdesk.
    - `messages` where `from_me = 1` -- real messages the local user sent
      on this channel directly (Slack/Telegram/etc), collected and
      identified via each collector's deterministic `whoami()`-based
      authorship signal (models.py's `IncomingMessage.from_me`, SPEC.md's
      vacation-mode section). Before that signal existed, `outbox` was the
      only record of "mine" at all; a source/collector that doesn't
      compute `from_me` yet just contributes nothing extra here, same as
      before.

    Scoped to the channel rather than just this one thread since a user's
    tone on a channel doesn't reset per-thread, and a brand-new thread
    would otherwise always have an empty corpus.
    """
    thread_row = await (
        await conn.execute("SELECT source FROM threads WHERE id = ?", (thread_id,))
    ).fetchone()
    if thread_row is None:
        return []

    rows = await (
        await conn.execute(
            """
            SELECT text FROM (
                SELECT o.text AS text, o.sent_at AS ts FROM outbox o
                JOIN threads t ON t.id = o.thread_id
                WHERE t.source = ? AND o.status = 'sent' AND o.text IS NOT NULL AND o.text != ''
                UNION ALL
                SELECT m.text AS text, m.ts AS ts FROM messages m
                JOIN threads t ON t.id = m.thread_id
                WHERE t.source = ? AND m.from_me = 1 AND m.text IS NOT NULL AND m.text != ''
            )
            ORDER BY ts DESC LIMIT ?
            """,
            (thread_row["source"], thread_row["source"], limit),
        )
    ).fetchall()
    return [r["text"] for r in rows]


async def fetch_thread_context(
    conn: aiosqlite.Connection, thread_id: str, tail: int = THREAD_CONTEXT_TAIL_MESSAGES
) -> str:
    """Compact recent-messages block for one thread -- same shape as
    web/app.py's `_summarize_task_context`, but scoped to a single thread
    rather than a whole task's threads (composing a reply only needs the
    conversation it's replying into)."""
    rows = await (
        await conn.execute("SELECT * FROM messages WHERE thread_id = ? ORDER BY ts", (thread_id,))
    ).fetchall()
    tail_rows = rows[-tail:] if tail else rows
    return "\n".join(
        f"[{r['ts']}] {r['author_display'] or r['author']}: {r['text']}" for r in tail_rows
    )
