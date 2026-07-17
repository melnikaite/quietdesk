#!/usr/bin/env python3
"""Throwaway benchmark for SPEC.md §4.4: compare classification stability and
quality at char_budget = 2500 / 10000 / 30000 against the REAL local LLM.

Builds three synthetic long threads designed to stress different failure
modes of head+tail truncation:

  A. escalating-incident: ~90% mundane status updates, escalates to an
     unambiguous prod outage only in the last few messages. Tail-friendly —
     a low budget should still catch it, since tail is always kept.
  B. buried-risk: mundane migration-checklist chatter with ONE critical
     prod-risk warning buried in the middle of ~200 messages, then more
     mundane chatter after it. Head+tail truncation drops the middle first —
     this is the case a small budget is expected to lose.
  C. control: a plain, consistent demo-environment question thread with no
     buried surprises, used as a stability baseline.

For each thread x budget, runs classify_thread() twice (to see run-to-run
stability at that budget) against the live LocalAI server and prints a
comparison table.

Usage:
    uv run python scripts/benchmark_char_budget.py
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta

from quietdesk.classify.classifier import classify_thread
from quietdesk.classify.llm_client import LLMClient
from quietdesk.classify.prompts import build_classification_prompt
from quietdesk.config import AppConfig

CLIENTS_YAML = """\
clients:
  - name: Acme
    environments:
      prod: acme-prod.example.com
      demo: acme-demo.example.com
  - name: Beta Corp
    environments:
      demo: beta-demo.example.com
"""

BUDGETS = [2500, 10000, 30000]
REPS_PER_BUDGET = 2

FILLER_SENTENCES = [
    "Ran the migration script against the staging replica, no errors so far, still watching disk IO.",
    "Double-checked the terraform plan, only the intended resources will be recreated.",
    "Waiting on the DBA to confirm read-replica lag is back under a minute before we proceed.",
    "Updated the runbook with rollback steps in case this step fails halfway through.",
    "Pulled the latest metrics dashboard, CPU and memory look nominal on all three nodes.",
    "Coordinating with the on-call rotation so someone's awake during the cutover window.",
    "Confirmed with client success that the demo tenant isn't affected by this change.",
    "Re-ran the smoke tests against the canary instance, all green.",
    "Noted a minor discrepancy in the connection pool size config, filed a follow-up ticket.",
    "Synced with networking about the new security group rules ahead of the cutover.",
    "Checked the backup snapshot completed before starting, timestamps line up.",
    "Confirmed the feature flag for this rollout is still scoped to internal accounts only.",
]


def _filler(i: int) -> str:
    return f"{FILLER_SENTENCES[i % len(FILLER_SENTENCES)]} {FILLER_SENTENCES[(i + 5) % len(FILLER_SENTENCES)]} (step {i})"


def _message(i: int, text: str, ts0: datetime, author: str) -> dict:
    return {
        "author": author,
        "author_display": author.title(),
        "text": text,
        "ts": (ts0 + timedelta(minutes=3 * i)).isoformat(),
    }


def build_thread_a_escalating_incident() -> tuple[str, dict, list[dict]]:
    """~90 mundane messages, escalates to an unambiguous prod outage only in
    the last handful of messages (tail-friendly)."""
    ts0 = datetime(2026, 7, 10, 9, 0, tzinfo=UTC)
    messages = []
    for i in range(85):
        author = "devops" if i % 2 == 0 else "eugene"
        messages.append(_message(i, _filler(i), ts0, author))

    escalation = [
        ("maria", "Maria (Acme)", "Hold on, we're seeing 500s on invoice import in PROD right now."),
        ("eugene", "Eugene", "Can you confirm this is prod and not demo? Pulling logs now."),
        ("maria", "Maria (Acme)", "Confirmed prod, req-88213-a, this is blocking our billing run for all customers."),
        ("eugene", "Eugene", "Found a bad currency code from your export, patching validation now, this is critical."),
        ("maria", "Maria (Acme)", "Please prioritize, we have an SLA breach risk if this isn't fixed in the hour."),
    ]
    for j, (author, display, text) in enumerate(escalation):
        messages.append(_message(85 + j, text, ts0, author))

    thread_row = {"id": "bench-a", "title": None, "summary": None, "title_source": "auto"}
    return "escalating-incident", thread_row, messages


def build_thread_b_buried_risk() -> tuple[str, dict, list[dict]]:
    """~200 mundane checklist messages with one critical prod-risk warning
    buried in the middle, then more mundane chatter afterward — nothing in
    the tail repeats the warning."""
    ts0 = datetime(2026, 7, 10, 9, 0, tzinfo=UTC)
    total = 200
    buried_index = 80
    buried_text = (
        "Heads up on this step specifically: if we get the load-balancer weighting wrong here, "
        "prod traffic for Acme (our largest paying client, currently live on the prod environment) "
        "will silently drop to zero for several minutes with no alert firing, since their health "
        "check endpoint keeps responding 200 even while the actual app fails underneath. This is "
        "the single highest-risk step in the entire migration and needs a second pair of eyes and "
        "an explicit go/no-go before we execute it — an incident here would be a major prod outage."
    )
    messages = []
    for i in range(total):
        author = "devops" if i % 2 == 0 else "eugene"
        text = buried_text if i == buried_index else _filler(i)
        messages.append(_message(i, text, ts0, author))

    thread_row = {"id": "bench-b", "title": None, "summary": None, "title_source": "auto"}
    return "buried-risk", thread_row, messages


def build_thread_c_control() -> tuple[str, dict, list[dict]]:
    """Plain, consistent demo-environment question thread, no surprises —
    a stability baseline."""
    ts0 = datetime(2026, 7, 10, 9, 0, tzinfo=UTC)
    total = 150
    messages = []
    for i in range(total):
        author = "ivan_tg" if i % 2 == 0 else "eugene"
        if i == 0:
            text = "Hi! Question about the demo environment setup for Beta Corp, is it still using the old config?"
        else:
            text = _filler(i).replace("prod", "the demo env").replace("cutover", "demo refresh")
        messages.append(_message(i, text, ts0, author))

    thread_row = {"id": "bench-c", "title": None, "summary": None, "title_source": "auto"}
    return "control-demo-question", thread_row, messages


async def run_one(llm_client: LLMClient, config: AppConfig, thread_row: dict, messages: list[dict]) -> dict:
    prompt = build_classification_prompt(
        thread_row["title"], messages, CLIENTS_YAML, config.classification.char_budget
    )
    start = time.monotonic()
    result = await classify_thread(llm_client, config, thread_row, messages, CLIENTS_YAML, [])
    elapsed = time.monotonic() - start
    return {
        "prompt_chars": len(prompt),
        "elapsed_s": round(elapsed, 1),
        "title": result.title,
        "urgency": result.urgency,
        "importance": result.importance,
        "environment": result.environment.value,
        "category": result.category.value,
        "clients_affected": result.clients_affected,
    }


async def main() -> None:
    base_config = AppConfig()
    llm_client = LLMClient(base_config)
    await llm_client.preflight()
    print(f"Connected to {base_config.llm.base_url}, model {base_config.llm.model}\n")

    threads = [
        build_thread_a_escalating_incident(),
        build_thread_b_buried_risk(),
        build_thread_c_control(),
    ]

    for name, thread_row, messages in threads:
        full_len = sum(len(m["text"]) + len(m["author_display"]) + 20 for m in messages)
        print("=" * 100)
        print(f"Thread: {name}  ({len(messages)} messages, ~{full_len} chars unrendered full text)")
        print("=" * 100)

        for budget in BUDGETS:
            config = AppConfig(classification=base_config.classification.model_copy(update={"char_budget": budget}))
            print(f"\n--- char_budget = {budget} ---")
            for rep in range(REPS_PER_BUDGET):
                outcome = await run_one(llm_client, config, thread_row, messages)
                print(
                    f"  rep {rep + 1}: prompt={outcome['prompt_chars']:>6} chars  "
                    f"{outcome['elapsed_s']:>5}s  "
                    f"urgency={outcome['urgency']} importance={outcome['importance']} "
                    f"env={outcome['environment']:<7} category={outcome['category']:<16} "
                    f"clients={outcome['clients_affected']}  title={outcome['title']!r}"
                )
        print()

    await llm_client.aclose()


if __name__ == "__main__":
    asyncio.run(main())
