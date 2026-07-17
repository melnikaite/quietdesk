"""Time-gap segmentation for non-threaded message streams (SPEC.md §3) — e.g.
a Slack channel where messages don't carry a `thread_ts`, so a collector
needs to invent pseudo-thread boundaries itself.

The actual algorithm lives in `quietdesk.collectors.base.segment_by_time_gap`
(it's already wired into `SlackCollector` and covered by its tests); this
module wraps it with the more ergonomic object-list shape used elsewhere
(`list[T]` in, `list[list[T]]` out) so callers don't have to deal in raw
`(id, timestamp)` tuples. Two independent implementations existed briefly
after this project's parallel build streams landed — this is the reconciled,
single-source-of-truth version.

MVP grouping is **1 thread = 1 task**; this module only produces the initial
pseudo-thread segments a collector feeds into `storage.ensure_thread` (each
segment becomes one `thread_key`). It intentionally does not implement any
automatic cross-thread merge — `merge_tasks` / `split_task` are manual
corrections to a possibly-wrong segmentation, implemented in `service.py`.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Protocol, TypeVar, runtime_checkable

from quietdesk.collectors.base import segment_by_time_gap as _segment_by_time_gap


@runtime_checkable
class _HasTimestamp(Protocol):
    @property
    def ts(self) -> object: ...  # datetime; kept loose to accept any comparable value


T = TypeVar("T", bound=_HasTimestamp)


def segment_by_time_gap(messages: list[T], gap_minutes: int = 45) -> list[list[T]]:
    """Split a flat list of messages into pseudo-thread segments.

    A new segment starts whenever the gap between one message and the next
    (by `.ts`) exceeds `gap_minutes`. Messages are sorted by `.ts` first —
    callers don't need to pre-sort — and the input list is not mutated.
    Returns `[]` for an empty input; a single segment if the whole list fits
    within the gap threshold throughout.
    """
    if not messages:
        return []

    ordered = sorted(messages, key=lambda m: m.ts)
    pairs = [(str(id(m)), m.ts) for m in ordered]
    segment_of = _segment_by_time_gap(pairs, gap=timedelta(minutes=gap_minutes))

    segments: list[list[T]] = []
    current_key: str | None = None
    for m in ordered:
        key = segment_of[str(id(m))]
        if key != current_key:
            segments.append([])
            current_key = key
        segments[-1].append(m)
    return segments
