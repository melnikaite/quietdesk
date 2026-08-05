"""Local-model-based project suggestion (SPEC.md §7.x "Projects").

Fallback tier below `quietdesk.service.resolve_project_for_thread`'s
deterministic ref/channel match: when nothing matches deterministically,
this asks the local model to pick the best-matching project from the
already-configured list, given the task's context. The local model only ever
*suggests* here -- nothing calls `service.set_task_project` on its own
behalf; the caller (the web layer) surfaces the suggestion for the user to
accept or ignore, exactly like a "mark done?" suggestion elsewhere in
this codebase.

Follows the same robustness pattern as `classify/router.py`: never raises,
never hangs, and defaults to "no answer" (`None`) on any failure -- an
unreachable LLM or a malformed response must never surface as an error to
the caller, just as a missing suggestion. A project id that the local model
names but that isn't actually in the `projects` list it was given is treated
exactly like `None` -- an LLM is never trusted to invent an id that doesn't
exist.
"""

from __future__ import annotations

import logging
from typing import Any

from quietdesk.classify.llm_client import LLMClient, parse_json_response, sanitize_input_text
from quietdesk.config import AppConfig

logger = logging.getLogger(__name__)

_INSTRUCTIONS = """\
You match a task from a personal work inbox to the local code project (repo)
it most likely belongs to, based on its content. Given the task's context and
a list of candidate projects (each with an id, name, optional repo/channel
hints, and a description), output ONLY a JSON object of the form:

{"project_id": "<id-or-null>", "reasoning": "<one short sentence>"}

Pick the single best-matching project's id if -- and only if -- the task
content clearly relates to it (mentions the project/repo by name, or the
kind of work described matches its description/hints closely). If nothing
clearly matches, set "project_id" to null rather than forcing a guess.
Output ONLY the JSON object -- no markdown code fences, no explanation, no
text before or after it.\
"""


def _format_project(project: dict[str, Any]) -> str:
    hints = project.get("hints") or {}
    hint_bits = []
    if hints.get("repos"):
        hint_bits.append(f"repos: {', '.join(hints['repos'])}")
    if hints.get("channels"):
        hint_bits.append(f"channels: {', '.join(hints['channels'])}")
    hint_line = f" ({'; '.join(hint_bits)})" if hint_bits else ""
    description = sanitize_input_text(project.get("description") or "")
    name = sanitize_input_text(project.get("name") or "")
    return f"- id={project['id']} name={name}{hint_line}: {description}"


def build_project_suggestion_prompt(task_context: str, projects: list[dict[str, Any]]) -> str:
    project_lines = "\n".join(_format_project(p) for p in projects)
    return (
        f"{_INSTRUCTIONS}\n\n"
        f"--- Candidate projects ---\n{project_lines}\n--- End projects ---\n\n"
        f"--- Task context ---\n{sanitize_input_text(task_context)}\n--- End context ---\n"
    )


async def suggest_project(
    llm_client: LLMClient,
    config: AppConfig,
    task_context: str,
    projects: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Ask the local model to pick the best-matching project for a task, or
    return None.

    `projects` is the already-fetched `service.list_projects` result. Returns
    `{"project_id": ..., "name": ..., "reasoning": ...}` on a valid match,
    or `None` if there are no candidates, the local model declines to pick
    one, or anything about the call/response is unusable.
    """
    if not projects:
        return None

    valid_ids = {p["id"] for p in projects}
    names_by_id = {p["id"]: p["name"] for p in projects}
    prompt = build_project_suggestion_prompt(task_context, projects)

    try:
        raw = await llm_client.chat([{"role": "user", "content": prompt}])
        data = parse_json_response(raw)
        project_id = data.get("project_id")
        reasoning = data.get("reasoning") or ""
    except Exception as exc:  # noqa: BLE001 - never let a broken/unreachable LLM raise here
        logger.warning("project suggestion failed, defaulting to no suggestion: %s", exc)
        return None

    if not project_id or project_id not in valid_ids:
        # Either the local model declined (null) or named an id that doesn't
        # actually exist in the list it was given -- both are treated as "no
        # answer", never a forced/hallucinated pick.
        return None

    return {"project_id": project_id, "name": names_by_id[project_id], "reasoning": reasoning}
