"""Cross-channel correlation (SPEC.md §4.9).

The same topic often arrives through more than one source: an email adds me
as a PR reviewer, a Slack message separately links the same PR; a Slack
thread is ongoing, then someone DMs a permalink to it asking for a reply.
This module extracts two categories of reference from message text so
`service.list_related_tasks` can *suggest* — never auto-merge — that two
tasks are about the same thing:

- **External refs** (`extract_external_refs`): a deterministic regex sweep
  for identifiers whose format is shared across sources (a GitHub/GitLab
  PR URL, a Jira ticket key, a Zoom/Meet link). No LLM involved — these are
  structured formats a parser handles more cheaply and reliably than a
  model would. Confidence is inherently fuzzy (two different people could
  mention the same PR for unrelated reasons), so this only ever produces a
  *suggestion*.
- **Self-thread links** (`resolve_self_links`): a message contains a
  Slack/Telegram deep link that resolves to a thread already ingested from
  the same account. This is the one high-confidence case — it's the same
  conversation, not a maybe — computed by inverting exactly the deep-link
  construction each collector uses (`collectors.slack.make_external_id`/
  `_permalink`, `collectors.telegram.make_external_id`/`make_deep_link`), so
  keep those in sync if either collector's link format ever changes.
"""

from __future__ import annotations

import re

import aiosqlite

# --- external refs (pure regex, no DB) --------------------------------------

_GITHUB_RE = re.compile(
    r"https?://github\.com/([\w.-]+)/([\w.-]+)/(pull|issues)/(\d+)", re.IGNORECASE
)
_GITLAB_RE = re.compile(
    r"https?://gitlab\.com/([\w./-]+?)/-/(merge_requests|issues)/(\d+)", re.IGNORECASE
)
_JIRA_RE = re.compile(r"\b([A-Z][A-Z0-9]{1,9}-\d+)\b")
_ZOOM_RE = re.compile(r"https?://(?:[\w-]+\.)?zoom\.us/j/(\d+)", re.IGNORECASE)
_MEET_RE = re.compile(r"https?://meet\.google\.com/([a-z]{3}-[a-z]{4}-[a-z]{3})", re.IGNORECASE)


def extract_external_refs(text: str) -> list[tuple[str, str]]:
    """Returns deduplicated `(ref_type, normalized_ref_value)` pairs found in
    `text`. Never raises on malformed/absent matches — returns `[]`."""
    refs: list[tuple[str, str]] = []

    for owner, repo, kind, num in _GITHUB_RE.findall(text):
        refs.append(("github_pr" if kind == "pull" else "github_issue", f"github:{owner}/{repo}/{kind}/{num}"))

    for path, kind, num in _GITLAB_RE.findall(text):
        refs.append(("gitlab_mr" if kind == "merge_requests" else "gitlab_issue", f"gitlab:{path}/{kind}/{num}"))

    for key in _JIRA_RE.findall(text):
        refs.append(("jira_ticket", f"jira:{key}"))

    for meeting_id in _ZOOM_RE.findall(text):
        refs.append(("zoom_meeting", f"zoom:{meeting_id}"))

    for code in _MEET_RE.findall(text):
        refs.append(("google_meet", f"meet:{code.lower()}"))

    seen: set[tuple[str, str]] = set()
    deduped: list[tuple[str, str]] = []
    for ref in refs:
        if ref not in seen:
            seen.add(ref)
            deduped.append(ref)
    return deduped


# --- self-thread links (needs a DB lookup) ----------------------------------

_SLACK_PERMALINK_RE = re.compile(
    r"https?://[\w-]+\.slack\.com/archives/([A-Z0-9]+)/p(\d+)", re.IGNORECASE
)
_TELEGRAM_DEEPLINK_RE = re.compile(r"t\.me/c/(\d+)/(\d+)")


def _slack_permalink_to_external_id(channel_id: str, p_digits: str) -> str:
    """Inverts `collectors.slack.make_external_id`/permalink construction:
    Slack's `p<digits>` is the message ts with its decimal point removed,
    always 6 digits after the point."""
    ts = f"{p_digits[:-6]}.{p_digits[-6:]}"
    return f"{channel_id}:{ts}"


def _telegram_deeplink_to_external_id(bare_id: str, message_id: str) -> str:
    """Inverts `collectors.telegram.make_external_id`/`make_deep_link`'s
    `_bare_channel_id`: channels/supergroups are internally `-100<bare_id>`."""
    dialog_id = int(f"-100{bare_id}")
    return f"{dialog_id}:{message_id}"


async def resolve_self_links(conn: aiosqlite.Connection, text: str) -> list[str]:
    """Finds Slack/Telegram deep links in `text` that resolve to a thread
    already ingested (from any configured source of that kind), and returns
    the deduplicated list of matching `thread_id`s. A link to a
    not-yet-ingested or different-workspace message simply resolves to
    nothing — that's expected, not an error."""
    thread_ids: list[str] = []

    for channel_id, p_digits in _SLACK_PERMALINK_RE.findall(text):
        external_id = _slack_permalink_to_external_id(channel_id, p_digits)
        row = await (
            await conn.execute(
                "SELECT thread_id FROM messages WHERE source LIKE 'slack:%' AND external_id = ?",
                (external_id,),
            )
        ).fetchone()
        if row is not None:
            thread_ids.append(row["thread_id"])

    for bare_id, message_id in _TELEGRAM_DEEPLINK_RE.findall(text):
        external_id = _telegram_deeplink_to_external_id(bare_id, message_id)
        row = await (
            await conn.execute(
                "SELECT thread_id FROM messages WHERE source LIKE 'telegram:%' AND external_id = ?",
                (external_id,),
            )
        ).fetchone()
        if row is not None:
            thread_ids.append(row["thread_id"])

    seen: set[str] = set()
    deduped: list[str] = []
    for tid in thread_ids:
        if tid not in seen:
            seen.add(tid)
            deduped.append(tid)
    return deduped


# --- combined ingestion-time step -------------------------------------------


async def record_thread_refs(conn: aiosqlite.Connection, thread_id: str, text: str) -> None:
    """Extracts every ref (external + resolved self-links) from `text` and
    records it against `thread_id`. Call this once per ingested message (or
    per batch of new message text) — a later daemon polling loop is the
    intended caller; `service.list_related_tasks` reads what this writes.
    Idempotent: re-running on the same text is a no-op (UNIQUE constraint,
    ON CONFLICT DO NOTHING)."""
    refs = list(extract_external_refs(text))

    for other_thread_id in await resolve_self_links(conn, text):
        if other_thread_id != thread_id:
            refs.append(("self_thread_link", other_thread_id))

    for ref_type, ref_value in refs:
        await conn.execute(
            "INSERT INTO thread_refs (thread_id, ref_type, ref_value) VALUES (?, ?, ?) "
            "ON CONFLICT (thread_id, ref_type, ref_value) DO NOTHING",
            (thread_id, ref_type, ref_value),
        )
    if refs:
        await conn.commit()
