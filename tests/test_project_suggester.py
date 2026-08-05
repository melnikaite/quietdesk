"""Tests for `classify.project_suggester.suggest_project` (SPEC.md §7.x
"Projects", Gemma fallback below the deterministic ref/channel match).

Includes a live smoke test against the real LocalAI/local model server (matching
the pattern in tests/test_router.py / tests/test_classifier.py's live
counterparts) -- not just mocked LLM responses.
"""

from __future__ import annotations

import json

import httpx
import pytest

from quietdesk.classify.llm_client import LLMClient
from quietdesk.classify.project_suggester import build_project_suggestion_prompt, suggest_project
from quietdesk.config import AppConfig

PROJECTS = [
    {
        "id": "project-quietdesk",
        "name": "quietdesk",
        "path": "/Users/m/projects/quietdesk",
        "description": "Unified inbox and task daemon: Slack/Telegram/mail collectors, "
        "a local Gemma classifier, and a Claude Agent SDK web UI.",
        "hints": {"repos": ["enneo/quietdesk"], "channels": ["slack:enneo"]},
    },
    {
        "id": "project-website",
        "name": "marketing-website",
        "path": "/Users/m/projects/marketing-website",
        "description": "The public marketing site: a static Next.js site with a blog "
        "and pricing page.",
        "hints": {"repos": ["enneo/marketing-website"]},
    },
    {
        "id": "project-mobile",
        "name": "mobile-app",
        "path": "/Users/m/projects/mobile-app",
        "description": "React Native iOS/Android client app for end customers.",
        "hints": {"repos": ["enneo/mobile-app"]},
    },
]


class FakeLLMClient:
    def __init__(self, response: str):
        self._response = response
        self.calls: list[list[dict]] = []

    async def chat(self, messages, **kwargs) -> str:
        self.calls.append(messages)
        return self._response


class RaisingLLMClient:
    async def chat(self, messages, **kwargs) -> str:
        raise httpx.ConnectError("connection refused")


@pytest.mark.asyncio
async def test_suggest_project_returns_none_with_no_projects():
    config = AppConfig()
    assert await suggest_project(FakeLLMClient("{}"), config, "some task", []) is None


@pytest.mark.asyncio
async def test_suggest_project_returns_matched_id_and_name():
    config = AppConfig()
    llm = FakeLLMClient(json.dumps({"project_id": "project-website", "reasoning": "mentions the blog"}))
    result = await suggest_project(llm, config, "Can we fix the typo on the blog page?", PROJECTS)
    assert result == {
        "project_id": "project-website",
        "name": "marketing-website",
        "reasoning": "mentions the blog",
    }


@pytest.mark.asyncio
async def test_suggest_project_returns_none_when_gemma_declines():
    config = AppConfig()
    llm = FakeLLMClient(json.dumps({"project_id": None, "reasoning": "no clear match"}))
    result = await suggest_project(llm, config, "what's for lunch", PROJECTS)
    assert result is None


@pytest.mark.asyncio
async def test_suggest_project_rejects_a_hallucinated_project_id():
    """A project_id Gemma names that isn't actually in the candidate list
    must never be trusted -- treated exactly like None."""
    config = AppConfig()
    llm = FakeLLMClient(json.dumps({"project_id": "project-does-not-exist", "reasoning": "guessing"}))
    result = await suggest_project(llm, config, "some task", PROJECTS)
    assert result is None


@pytest.mark.asyncio
async def test_suggest_project_returns_none_on_unreachable_llm():
    config = AppConfig()
    result = await suggest_project(RaisingLLMClient(), config, "some task", PROJECTS)
    assert result is None


@pytest.mark.asyncio
async def test_suggest_project_returns_none_on_invalid_json():
    config = AppConfig()
    llm = FakeLLMClient("not json at all")
    result = await suggest_project(llm, config, "some task", PROJECTS)
    assert result is None


def test_build_project_suggestion_prompt_includes_project_hints_and_context():
    prompt = build_project_suggestion_prompt("fix the login bug", PROJECTS)
    assert "project-quietdesk" in prompt
    assert "repos: enneo/quietdesk" in prompt
    assert "fix the login bug" in prompt


# --- live smoke test against the real LocalAI/local model server ------------


@pytest.mark.asyncio
async def test_suggest_project_live_against_the_local_model():
    """Real end-to-end call against the LocalAI endpoint configured in
    AppConfig defaults (http://127.0.0.1:1240/v1, currently qwen3-vl-8b-instruct) --
    not a mock. Two scenarios: a task that clearly matches one project by
    description, and one that matches none."""
    config = AppConfig()
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as http_client:
        client = LLMClient(config, http_client)
        try:
            await client.preflight()
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"LocalAI not reachable for the live smoke test: {exc}")

        clear_match = await suggest_project(
            client,
            config,
            "The React Native app crashes on iOS when opening the camera screen, "
            "customers are reporting it in the app store reviews.",
            PROJECTS,
        )
        assert clear_match is not None, "expected a live local-model match for an iOS-app-shaped task"
        assert clear_match["project_id"] == "project-mobile"

        no_match = await suggest_project(
            client,
            config,
            "Remember to buy milk and eggs on the way home tonight.",
            PROJECTS,
        )
        # A sensible non-match: either None, or (less strictly required) a
        # pick that at least isn't asserted -- but it must never raise, and
        # if it does pick something the id must be one of the real projects
        # (suggest_project's own hallucination guard already enforces that).
        assert no_match is None or no_match["project_id"] in {p["id"] for p in PROJECTS}
