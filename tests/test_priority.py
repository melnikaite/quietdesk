"""Tests for the priority formula and the classification-write rules
(SPEC.md §4.6/§4.7/§14.5): a prod incident must always outrank any non-prod
task, manual priorities are fully sticky, and auto-classification only ever
raises the priority, never lowers it.
"""

from __future__ import annotations

from quietdesk.models import Category, Classification, Environment, PrioritySource
from quietdesk.tasks.priority import apply_classification, compute_priority_score


def test_weakest_prod_score_outranks_strongest_non_prod_scores():
    weakest_prod = compute_priority_score(1, 1, Environment.prod)
    strongest_demo = compute_priority_score(3, 3, Environment.demo)
    strongest_unknown = compute_priority_score(3, 3, Environment.unknown)

    assert weakest_prod > strongest_demo
    assert weakest_prod > strongest_unknown


def test_unknown_environment_ranks_between_demo_and_prod():
    assert compute_priority_score(3, 3, Environment.demo) < compute_priority_score(1, 1, Environment.unknown)
    assert compute_priority_score(3, 3, Environment.unknown) < compute_priority_score(1, 1, Environment.prod)


def test_urgency_outweighs_importance_as_in_tier_tiebreaker():
    higher_urgency = compute_priority_score(3, 1, Environment.demo)
    higher_importance = compute_priority_score(1, 3, Environment.demo)
    assert higher_urgency > higher_importance


def test_score_accepts_environment_as_plain_string_too():
    assert compute_priority_score(2, 2, "prod") == compute_priority_score(2, 2, Environment.prod)


def _classification(**overrides) -> Classification:
    base = dict(
        title="t",
        urgency=2,
        importance=2,
        environment=Environment.demo,
        category=Category.question,
        clients_affected=[],
    )
    base.update(overrides)
    return Classification(**base)


def test_apply_classification_manual_priority_is_fully_sticky():
    existing = {
        "priority_source": PrioritySource.manual.value,
        "urgency": 1,
        "importance": 1,
        "environment": "demo",
        "category": "fyi",
        "priority_score": compute_priority_score(1, 1, Environment.demo),
    }
    new = _classification(
        urgency=3, importance=3, environment=Environment.prod, category=Category.incident, clients_affected=["Acme"]
    )

    updates = apply_classification(existing, new)

    assert "urgency" not in updates
    assert "importance" not in updates
    assert "environment" not in updates
    assert "category" not in updates
    assert "priority_score" not in updates
    # Non-priority fields are still refreshed even when manual.
    assert updates["clients_affected_json"] == '["Acme"]'


def test_apply_classification_auto_raises_when_new_score_is_higher():
    existing = {
        "priority_source": "auto",
        "urgency": 1,
        "importance": 1,
        "environment": "demo",
        "category": "fyi",
        "priority_score": compute_priority_score(1, 1, Environment.demo),
    }
    new = _classification(urgency=3, importance=3, environment=Environment.prod, category=Category.incident)

    updates = apply_classification(existing, new)

    assert updates["urgency"] == 3
    assert updates["importance"] == 3
    assert updates["environment"] == "prod"
    assert updates["category"] == "incident"
    assert updates["priority_score"] == compute_priority_score(3, 3, Environment.prod)


def test_apply_classification_auto_never_lowers_priority():
    existing_score = compute_priority_score(3, 3, Environment.prod)
    existing = {
        "priority_source": "auto",
        "urgency": 3,
        "importance": 3,
        "environment": "prod",
        "category": "incident",
        "priority_score": existing_score,
    }
    new = _classification(urgency=1, importance=1, environment=Environment.demo, category=Category.fyi)

    updates = apply_classification(existing, new)

    assert "urgency" not in updates
    assert "importance" not in updates
    assert "environment" not in updates
    assert "category" not in updates
    assert "priority_score" not in updates
    # clients_affected is not priority-relevant — still refreshed.
    assert "clients_affected_json" in updates


def test_apply_classification_auto_leaves_score_untouched_on_tie():
    score = compute_priority_score(2, 2, Environment.demo)
    existing = {
        "priority_source": "auto",
        "urgency": 2,
        "importance": 2,
        "environment": "demo",
        "category": "question",
        "priority_score": score,
    }
    # Identical urgency/importance/environment -> identical score, not "higher".
    new = _classification(urgency=2, importance=2, environment=Environment.demo, category=Category.fyi)

    updates = apply_classification(existing, new)
    assert "category" not in updates
    assert "priority_score" not in updates


def test_apply_classification_first_classification_always_applies():
    # A brand-new task row has priority_score=0 (schema default) — any real
    # classification should raise it.
    existing = {"priority_source": "auto", "priority_score": 0}
    new = _classification(urgency=1, importance=1, environment=Environment.demo)

    updates = apply_classification(existing, new)
    assert updates["priority_score"] == compute_priority_score(1, 1, Environment.demo)
