"""Shared collector/sender infrastructure.

Config convention
-----------------
There is no shared Pydantic "SourceCredentials" model here on purpose: each
collector/sender has a different, small set of secrets, and forcing them
through one shape would just mean half the fields are unused per source.
Instead, every collector/sender:

- declares its required secrets as explicit constructor parameters (so a
  missing secret is a `TypeError` at construction time, not a mystery), and
- for anything optional/structured (e.g. a channel/dialog list), accepts a
  plain `dict`/`list` built from the `sources` table row (see storage.py /
  SPEC.md §8) or `config.example.yaml` — whatever wires collectors up reads
  that row and unpacks it into these constructor parameters.

The one thing every source shares is: **never silently no-op when a secret
is missing.** `require()` below is the single place that turns "credential
absent" into a loud, specific, actionable exception.

Time-gap segmentation
---------------------
`segment_by_time_gap` is the non-threaded-message pseudo-thread grouping
described in SPEC.md §3 ("Slack messages posted outside a thread ... are
segmented into pseudo-threads by a time gap"). This is the canonical
implementation (source-agnostic, works on any list of `(id, timestamp)`
pairs); `quietdesk.tasks.grouping.segment_by_time_gap` wraps it with a more
ergonomic object-list interface for other callers.
"""

from __future__ import annotations

from datetime import datetime, timedelta

DEFAULT_SEGMENT_GAP = timedelta(minutes=45)
"""Default silence gap that starts a new pseudo-thread segment. SPEC.md §3
specifies a 30-60 minute band; 45 minutes is the midpoint."""


class CredentialError(RuntimeError):
    """Raised when a collector/sender is missing a required secret or is
    otherwise unable to authenticate.

    This must always be raised loudly rather than swallowed: a collector
    that catches this and returns `[]` (or a sender that catches it and
    returns silently) would look identical to "no new messages" / "sent
    successfully" from the caller's point of view, which is exactly the
    failure mode SPEC.md's read/write side-effect guarantees are designed
    to prevent.
    """


def require(config: dict, key: str, *, source: str) -> str:
    """Fetch a required, non-empty string from a config/credentials dict.

    Raises `CredentialError` with a specific, actionable message if `key`
    is absent, `None`, or empty — never returns a falsy value.
    """
    value = config.get(key)
    if not value:
        raise CredentialError(
            f"{source}: missing required credential/config key '{key}'. "
            f"Add it via the Settings UI (SPEC.md §8) or the `sources` "
            f"table row for this source before polling/sending."
        )
    return str(value)


def segment_by_time_gap(
    items: list[tuple[str, datetime]],
    gap: timedelta = DEFAULT_SEGMENT_GAP,
) -> dict[str, str]:
    """Group a chronological sequence of `(item_id, timestamp)` pairs into
    pseudo-thread segments.

    A new segment starts whenever the gap since the immediately preceding
    item (in the same call) exceeds `gap`. Returns `{item_id: segment_key}`
    where `segment_key` is the ISO-8601 timestamp of the first item in its
    segment — stable across re-polls as long as the segment's start message
    itself doesn't change, which is what makes it usable as (part of) a
    `thread_key`.

    Callers are responsible for partitioning by channel/chat first — this
    function operates on one already-scoped stream of items.
    """
    ordered = sorted(items, key=lambda pair: pair[1])
    current_segment: str | None = None
    prev_ts: datetime | None = None
    result: dict[str, str] = {}
    for item_id, ts in ordered:
        if prev_ts is None or (ts - prev_ts) > gap:
            current_segment = ts.isoformat()
        result[item_id] = current_segment  # type: ignore[assignment]
        prev_ts = ts
    return result
