"""Prompt construction for the classifier, router, and rolling-summary calls.

All prompts route external/untrusted text (message bodies, thread titles,
user chat input) through ``sanitize_input_text`` before embedding it, since a
real message could contain literal chat-template control tokens that would
otherwise confuse the local model (see ``classify/llm_client.py``).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from quietdesk.classify.llm_client import sanitize_input_text

# How many of the earliest messages to keep verbatim in the head+tail
# fallback (thread subject is always kept separately, on top of these).
_HEAD_MESSAGE_COUNT = 2


def _field(row: Any, name: str, default: Any = None) -> Any:
    """Read a field off either a mapping/sqlite Row or an attribute-style
    object (IncomingMessage and friends) — callers may pass either."""
    try:
        value = row[name]
    except (KeyError, IndexError, TypeError):
        value = getattr(row, name, default)
    return value if value is not None else default


def _format_message(row: Any) -> str:
    author = _field(row, "author_display") or _field(row, "author", "unknown")
    text = sanitize_input_text(str(_field(row, "text", "")))
    ts = _field(row, "ts", "")
    return f"[{ts}] {author}: {text}"


def _render_messages(messages: Sequence[Any]) -> list[str]:
    return [_format_message(row) for row in messages]


# How many of the most recent messages' authorship (from_me) to spell out
# verbatim in the addressing/authorship context block -- enough to tell
# "the last word here was someone else's" without repeating the whole thread.
_AUTHORSHIP_TAIL_COUNT = 3


def _build_addressing_context(messages: Sequence[Any]) -> str:
    """Deterministic, collector-computed grounding for the two vacation-mode
    judgment fields (`Classification.resolved_by_other`/
    `.requires_user_decision`, CLAUDE.md): which messages have
    `mentions_me == 'direct'` (an explicit @mention/To of the user, or any
    message in a 1:1 DM/thread -- see `models.MentionKind`) and whether the
    most recent message(s) are `from_me`.

    Deliberately never decides "resolved" or "addressed to me" itself --
    that natural-language judgment stays the LLM's job (see
    `_CLASSIFICATION_INSTRUCTIONS`); this only states the ground-truth facts
    the judgment should be grounded in. `mentions_me`/`from_me` are `None`
    when a collector doesn't compute the signal yet (see `models.py`) --
    rendered here as "unknown", kept distinct from a confirmed "none"/"not
    you" so the prompt never overclaims a signal that isn't actually there.
    """
    direct_mentions: list[str] = []
    for row in messages:
        if _field(row, "mentions_me") == "direct":
            author = _field(row, "author_display") or _field(row, "author", "unknown")
            ts = _field(row, "ts", "")
            direct_mentions.append(f"- [{ts}] {author} directly addressed you (@mention or 1:1 DM/email)")

    lines = ["Messages that directly addressed you (@mention, or a 1:1 DM/email):"]
    if direct_mentions:
        lines.extend(direct_mentions)
    else:
        lines.append("- none known (either genuinely none, or this collector doesn't compute the signal yet)")

    lines.append("Most recent message(s), author identity:")
    for row in list(messages)[-_AUTHORSHIP_TAIL_COUNT:]:
        author = _field(row, "author_display") or _field(row, "author", "unknown")
        ts = _field(row, "ts", "")
        # `from_me` may arrive as a genuine Python bool (an in-memory
        # IncomingMessage) OR as SQLite's 0/1 INTEGER (a raw row fetched
        # from `messages` -- `1 is True` is False in Python, so comparing
        # by identity here would silently misclassify every DB-sourced
        # row as "unknown"). Normalize through bool() first; None (the
        # collector-hasn't-computed-this-yet case) must stay None, not
        # become bool(None) == False.
        from_me = _field(row, "from_me")
        from_me = None if from_me is None else bool(from_me)
        if from_me is True:
            who = "you"
        elif from_me is False:
            who = "someone else, not you"
        else:
            who = "unknown -- authorship not computed for this message"
        lines.append(f"- [{ts}] {author} ({who})")

    return "\n".join(lines)


def _fit_head_tail(lines: list[str], char_budget: int) -> str:
    """Head+tail fallback: keep the first few messages plus as many of the
    most recent ones as fit, dropping the ones in between (SPEC.md §4.4)."""
    if not lines:
        return ""

    head = lines[:_HEAD_MESSAGE_COUNT]
    used = sum(len(line) + 1 for line in head)

    tail: list[str] = []
    for line in reversed(lines[_HEAD_MESSAGE_COUNT:]):
        cost = len(line) + 1
        if used + cost > char_budget:
            break
        tail.insert(0, line)
        used += cost

    omitted = len(lines) - len(head) - len(tail)
    parts = list(head)
    if omitted > 0:
        parts.append(f"... [{omitted} earlier message(s) omitted for length] ...")
    parts.extend(tail)
    return "\n".join(parts)


def _fit_summary_tail(summary: str, lines: list[str], char_budget: int) -> str:
    """Alternative long-thread fallback: a rolling summary of everything
    older, plus as much of the recent tail as fits (SPEC.md §4.4) — used
    instead of head+tail when a `threads.summary` is available."""
    header = "[Summary of earlier messages in this thread]\n" + sanitize_input_text(summary)
    header += "\n[Most recent messages]\n"
    used = len(header)

    tail: list[str] = []
    for line in reversed(lines):
        cost = len(line) + 1
        if used + cost > char_budget:
            break
        tail.insert(0, line)
        used += cost

    return header + "\n".join(tail)


def build_classification_prompt(
    thread_title: str | None,
    messages: Sequence[Any],
    clients_yaml: str,
    char_budget: int,
    *,
    summary: str | None = None,
) -> str:
    """Build the classification prompt for one thread.

    Default path: the whole thread, if its rendered text fits in
    `char_budget` characters. Above that budget, two fallbacks (SPEC.md
    §4.4):

    - if `summary` (the thread's rolling `threads.summary`) is given, use
      summary + recent tail instead of raw truncation;
    - otherwise, head+tail: the first couple of messages (subject/opening
      context) plus as many of the most recent messages as fit.

    `char_budget` bounds the *thread content* specifically, not the fixed
    instruction/clients-mapping scaffolding around it.
    """
    lines = _render_messages(messages)
    full_text = "\n".join(lines)

    if len(full_text) <= char_budget:
        thread_body = full_text
    elif summary:
        thread_body = _fit_summary_tail(summary, lines, char_budget)
    else:
        thread_body = _fit_head_tail(lines, char_budget)

    title_line = f"Thread subject: {sanitize_input_text(thread_title)}\n" if thread_title else ""
    addressing_context = _build_addressing_context(messages)

    return (
        f"{_CLASSIFICATION_INSTRUCTIONS}\n"
        f"--- Client/environment mapping (clients.yaml) ---\n{clients_yaml}\n"
        f"--- End mapping ---\n\n"
        f"--- Addressing/authorship signals (deterministic, ground truth) ---\n"
        f"{addressing_context}\n"
        f"--- End addressing/authorship signals ---\n\n"
        f"--- Thread ---\n{title_line}{thread_body}\n--- End thread ---\n"
    )


_CLASSIFICATION_INSTRUCTIONS = """\
You are a message-triage classifier for a single user's unified work inbox.
Given one conversation thread and a static client/environment mapping,
output a single JSON object with exactly these keys:

- "title": short human-readable summary of the thread (max ~8 words)
- "urgency": integer 1-3 (1=low, 2=normal, 3=high/time-critical)
- "importance": integer 1-3 (1=low, 2=normal, 3=high-stakes)
- "clients_affected": array of client name strings from the mapping below \
(empty array if none apply)
- "environment": one of "demo", "prod", "unknown"
- "category": one of "question", "incident", "fyi", "action_required", "spam"
- "resolved_by_other": boolean, true only if the thread's most recent \
activity clearly indicates the matter was already resolved/handled by \
someone OTHER than the local user (explicit resolution language -- \
"fixed", "done", "closing this", "all set", etc -- said by someone who is \
not the local user). Use the "Most recent message(s), author identity" \
facts below as ground truth for who said it; false if unclear or if the \
local user is the one who said it.
- "requires_user_decision": boolean, true if someone explicitly asked the \
LOCAL USER PERSONALLY -- by name, by @mention, or in a 1:1 DM/direct \
email -- to decide, confirm, approve, or verify something themselves. Use \
the "directly addressed you" facts below as ground truth for this. This \
field OVERRIDES "resolved_by_other": if a message both looks resolved AND \
explicitly asks the local user to personally confirm/decide/verify \
something, set requires_user_decision=true (and it does not matter what \
resolved_by_other is set to) -- a thread that explicitly needs the user's \
own decision must never be treated as settled.

Output ONLY the JSON object — no markdown code fences, no explanation, no
text before or after it.\
"""


_ROUTER_INSTRUCTIONS = """\
You are a routing classifier for a personal work-inbox assistant. Given the
user's chat input and the current task's context, decide which of three
destinations it should go to. Output ONLY a JSON object of the form:

{"intent": "<reply|local_query|agent_task>", "reasoning": "<one short sentence>"}

Destinations:
- "reply": the user wants to draft an outbound reply to send back into the
  source thread (e.g. "tell her I'll check tomorrow", "reply that we're on it").
- "local_query": a question purely about locally-stored data — a thread
  summary, who said what, why something was prioritized, translating a
  message, listing tasks. Answerable instantly from the local database, with
  no external tools and no multi-step reasoning.
- "agent_task": anything else — multi-step reasoning, using tools, looking
  things up, taking an action beyond drafting a reply, or anything that
  doesn't clearly and entirely fit one of the other two.

If you are not confident which destination fits, choose "agent_task" — it
is always the safe default when the right destination is unclear.\
"""


def build_router_prompt(user_text: str, task_context: str) -> str:
    """Build the 3-way reply/local_query/agent_task router prompt (SPEC.md
    §5). Biased toward `agent_task` on uncertainty, per the instructions
    above — that is the deliberately safe default."""
    return (
        f"{_ROUTER_INSTRUCTIONS}\n\n"
        f"--- Task context ---\n{sanitize_input_text(task_context)}\n--- End context ---\n\n"
        f"User input: {sanitize_input_text(user_text)}\n"
    )


_SUMMARY_INSTRUCTIONS = """\
You maintain a rolling summary of a long conversation thread for a triage
classifier that never sees the full history. Update the summary below to
fold in the new messages. Keep it short (a few sentences), factual, and
focused on: what's being asked or reported, key decisions, open items, and
any client/environment/urgency signal. Output ONLY the updated summary text
— no preamble, no markdown, no JSON.\
"""


def build_summary_update_prompt(previous_summary: str | None, new_messages: Sequence[Any]) -> str:
    """Build the prompt to regenerate a thread's rolling `threads.summary`
    incrementally as new messages arrive (SPEC.md §4.4)."""
    lines = _render_messages(new_messages)
    prev = sanitize_input_text(previous_summary) if previous_summary else (
        "(no summary yet — this is the first update for this thread)"
    )
    return (
        f"{_SUMMARY_INSTRUCTIONS}\n\n"
        f"Previous summary:\n{prev}\n\n"
        f"New messages:\n" + "\n".join(lines) + "\n"
    )
