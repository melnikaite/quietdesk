"""Priority scoring and classification-write rules for `tasks` (SPEC.md §4.6,
§4.7, §14.5).

Two independent rules govern how automatic classification touches a task's
priority-relevant fields (`urgency`, `importance`, `environment`, `category`,
`priority_score`):

1. **Manual is fully sticky.** Once `priority_source == 'manual'` (a user
   explicitly set the priority), automatic reclassification never lowers,
   raises, or overrides any priority-relevant field — SPEC.md §4.6: "once a
   priority is set manually, automatic reclassification never lowers or
   overrides it." Non-priority fields (currently: `clients_affected`) are
   still refreshed from the latest classification.
2. **Auto only ever raises.** When `priority_source == 'auto'`, a new
   classification is applied *only* if its computed score is strictly
   higher than the task's current `priority_score`; if it's equal or lower,
   the existing priority-relevant fields are left exactly as they are.
   SPEC.md §4.6: "Automatic priority changes only ever raise the priority."
   This prevents a thread that briefly looked urgent from being silently
   downgraded the moment it calms down — a human may already be acting on
   the earlier, higher signal.
"""

from __future__ import annotations

import json
from typing import Any

from quietdesk.models import Classification, Environment, PrioritySource

# Environment is the dominant tier in the priority formula (see
# `compute_priority_score`). `unknown` sits above `demo`: when the
# classifier can't tell whether a client/thread is prod or demo, treating it
# as "possibly serious" is the safer failure mode than silently burying it
# alongside routine demo chatter.
_ENVIRONMENT_TIER: dict[Environment, int] = {
    Environment.prod: 2,
    Environment.unknown: 1,
    Environment.demo: 0,
}


def compute_priority_score(urgency: int, importance: int, environment: Environment | str) -> float:
    """Deterministic priority ranking score.

    Formula (proposed for sign-off, SPEC.md §14.5):

        score = tier(environment) * 100 + urgency * 10 + importance

        tier(prod) = 2, tier(unknown) = 1, tier(demo) = 0

    Rationale:
    - **Environment dominates.** SPEC.md §4.6 requires that a prod incident
      always outranks everything else. Multiplying the environment tier by
      100 guarantees this for *any* prod task versus *any* non-prod task:
      `urgency * 10 + importance` is at most 3*10+3 = 33 (both are 1-3), well
      under the 100-point gap between adjacent tiers, so it can never let a
      non-prod task's urgency/importance push it above a prod task's.
    - **`unknown` ranks between `demo` and `prod`, not below `demo`.** An
      unknown environment is a "we don't have enough information" signal,
      not "we know this is low-stakes" — so it should still be able to
      surface above routine demo traffic rather than being silently treated
      as equivalent to it.
    - **Urgency outweighs importance as the in-tier tiebreaker** (x10 vs
      x1): "how time-critical" is the more actionable signal for ordering a
      notification/task list than "how high-stakes", though both still
      contribute (two tasks only tie if urgency AND importance are both
      identical).

    Resulting ranges: demo 1-33, unknown 101-133, prod 201-233 — non-
    overlapping by construction, so a task's tier is recoverable from its
    score alone if ever needed.

    Returns a float (not int) to leave room for a future fractional
    adjustment — e.g. a small nudge from a sender/channel prior (SPEC.md
    §6) — without a schema change.
    """
    tier = _ENVIRONMENT_TIER[Environment(environment)]
    return float(tier * 100 + urgency * 10 + importance)


def _field(row: Any, name: str, default: Any = None) -> Any:
    try:
        value = row[name]
    except (KeyError, IndexError, TypeError):
        value = getattr(row, name, default)
    return value if value is not None else default


def apply_classification(existing_task_row: Any, new_classification: Classification) -> dict[str, Any]:
    """Compute the fields to write back to `tasks` for a (re)classification.

    Returns a dict of column -> new value, ready to feed an `UPDATE tasks
    SET ...` — never mutates `existing_task_row`. Always includes
    `clients_affected_json` (a non-priority field, refreshed regardless of
    `priority_source`). Priority-relevant fields (`urgency`, `importance`,
    `environment`, `category`, `priority_score`) are included only when the
    write rules above (module docstring) allow the change.
    """
    updates: dict[str, Any] = {
        "clients_affected_json": json.dumps(new_classification.clients_affected),
    }

    priority_source = _field(existing_task_row, "priority_source", PrioritySource.auto.value)
    if priority_source == PrioritySource.manual.value:
        # Rule 1: manual is fully sticky — priority-relevant fields are
        # never touched by automatic classification.
        return updates

    existing_score = float(_field(existing_task_row, "priority_score", 0.0) or 0.0)
    new_score = compute_priority_score(
        new_classification.urgency, new_classification.importance, new_classification.environment
    )

    if new_score > existing_score:
        # Rule 2: auto only ever raises — adopt the new tuple wholesale.
        updates.update(
            urgency=new_classification.urgency,
            importance=new_classification.importance,
            environment=new_classification.environment.value,
            category=new_classification.category.value,
            priority_score=new_score,
        )
    # else: new_score <= existing_score — leave urgency/importance/
    # environment/category/priority_score untouched (Rule 2).

    return updates
