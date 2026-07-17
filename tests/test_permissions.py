"""Unit tests for the permission gate (SPEC.md §7 / §13.4).

Pure logic, no SDK/subprocess involved -- fast and deterministic. The real,
live-SDK exercise of the same headless-deny requirement lives in
test_bridge_live.py (guarded by a timeout so a regression fails loudly
instead of hanging CI, per the task brief).
"""

from __future__ import annotations

import asyncio

import pytest

from quietdesk.agent.permissions import PermissionGate
from quietdesk.models import PermissionMode


@pytest.mark.asyncio
async def test_headless_denies_bash_immediately():
    gate = PermissionGate()

    decision = await asyncio.wait_for(
        gate.decide("Bash", {"command": "echo hi"}, PermissionMode.headless), timeout=2
    )

    assert decision.allow is False


@pytest.mark.asyncio
async def test_headless_allows_read():
    gate = PermissionGate()

    decision = await gate.decide("Read", {"file_path": "/tmp/x"}, PermissionMode.headless)

    assert decision.allow is True


@pytest.mark.asyncio
async def test_headless_allows_mcp_quietdesk_prefix():
    gate = PermissionGate()

    decision = await gate.decide(
        "mcp__quietdesk__list_tasks", {}, PermissionMode.headless
    )

    assert decision.allow is True


@pytest.mark.asyncio
async def test_headless_denies_unrelated_mcp_tool():
    gate = PermissionGate()

    decision = await gate.decide("mcp__other_vendor__do_thing", {}, PermissionMode.headless)

    assert decision.allow is False


def test_headless_builtin_tools_excludes_wildcards():
    gate = PermissionGate()

    assert gate.headless_builtin_tools() == ["Read"]


@pytest.mark.asyncio
async def test_interactive_default_allow_when_no_resolver():
    gate = PermissionGate()

    decision = await gate.decide("Bash", {"command": "rm -rf /"}, PermissionMode.interactive)

    assert decision.allow is True


@pytest.mark.asyncio
async def test_interactive_uses_registered_resolver():
    gate = PermissionGate()

    async def deny_everything(tool_name: str, tool_input: dict) -> bool:
        return False

    gate.set_interactive_resolver(deny_everything)

    decision = await gate.decide("Bash", {"command": "echo hi"}, PermissionMode.interactive)

    assert decision.allow is False
    assert "resolver" in decision.reason


@pytest.mark.asyncio
async def test_interactive_resolver_exception_denies_instead_of_raising():
    gate = PermissionGate()

    async def broken(tool_name: str, tool_input: dict) -> bool:
        raise RuntimeError("boom")

    gate.set_interactive_resolver(broken)

    decision = await gate.decide("Bash", {"command": "echo hi"}, PermissionMode.interactive)

    assert decision.allow is False


@pytest.mark.asyncio
async def test_clearing_resolver_restores_default_allow():
    gate = PermissionGate()

    async def deny_everything(tool_name: str, tool_input: dict) -> bool:
        return False

    gate.set_interactive_resolver(deny_everything)
    gate.set_interactive_resolver(None)

    decision = await gate.decide("Bash", {"command": "echo hi"}, PermissionMode.interactive)

    assert decision.allow is True
