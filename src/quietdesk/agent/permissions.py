"""Permission gating for Claude Agent SDK tool calls.

See SPEC.md §7 ("Permissions") and §13.4 (the required headless-deny test).

Two modes, matching `quietdesk.models.PermissionMode`:

- **headless** (daemon-driven turns): a narrow allowlist. Everything else is
  an *immediate* deny -- this decision never awaits anything, so it can never
  hang waiting for input that will never come.
- **interactive** (my turns): default allow-all, with a pluggable async
  resolver hook (`set_interactive_resolver`) that a later stream wires up to
  a real UI control over SSE. Until that's wired, interactive mode allows
  everything by default -- this is a documented placeholder, not a security
  boundary.

Important adapter note (see `quietdesk.agent.bridge` module docstring for
the full story): the real `claude_agent_sdk` CLI has its own internal
heuristics that can auto-approve some tool calls (e.g. certain "obviously
safe" Bash invocations) *without ever invoking* the `can_use_tool` callback
this gate backs. Relying on this gate alone is therefore not sufficient for
a hard headless deny -- `bridge.py` also restricts
`ClaudeAgentOptions.tools` to `headless_builtin_tools()` so disallowed
built-in tools are never offered to the model at all in headless mode. This
gate is still wired as `can_use_tool` for defense-in-depth (e.g. MCP tools,
which aren't affected by the `tools` restriction) and is the sole source of
truth for interactive-mode gating.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from quietdesk.models import PermissionMode

# Prefix-matched with a trailing "*"; exact match otherwise. MCP tool names
# aren't finalized yet (stream E owns the MCP server), so this accepts a
# configurable allowlist with simple prefix matching per the task brief.
DEFAULT_HEADLESS_ALLOWLIST: tuple[str, ...] = ("Read", "mcp__quietdesk__*")

# (tool_name, tool_input) -> allow?
InteractiveResolver = Callable[[str, dict], Awaitable[bool]]


@dataclass(frozen=True)
class PermissionDecision:
    allow: bool
    reason: str = ""


class PermissionGate:
    """Decides allow/deny for a single tool call, independent of the SDK.

    Deliberately has no `claude_agent_sdk` import: `decide()` returns a
    plain `PermissionDecision`, and `bridge.py` adapts that to whatever
    shape the real SDK's `can_use_tool` callback expects. Keeps this
    testable without spawning a CLI subprocess and keeps the gate itself
    swappable if the agent vendor ever changes.
    """

    def __init__(self, headless_allowlist: tuple[str, ...] = DEFAULT_HEADLESS_ALLOWLIST) -> None:
        self._headless_allowlist = headless_allowlist
        self._interactive_resolver: InteractiveResolver | None = None

    def set_interactive_resolver(self, resolver: InteractiveResolver | None) -> None:
        """Register (or clear, with None) the interactive allow/deny hook.

        Placeholder until a later stream wires this to a real UI control
        over SSE (SPEC.md §7/§8). With no resolver registered, interactive
        mode defaults to allow-all.
        """
        self._interactive_resolver = resolver

    def headless_builtin_tools(self) -> list[str]:
        """Non-wildcard allowlist entries -- built-in tool names only.

        Fed to `ClaudeAgentOptions.tools` in headless mode so disallowed
        built-in tools (Bash, Write, ...) are never offered to the model at
        all, not merely denied at call time. See module docstring.
        """
        return [entry for entry in self._headless_allowlist if not entry.endswith("*")]

    def _headless_allowed(self, tool_name: str) -> bool:
        for pattern in self._headless_allowlist:
            if pattern.endswith("*"):
                if tool_name.startswith(pattern[:-1]):
                    return True
            elif tool_name == pattern:
                return True
        return False

    async def decide(
        self, tool_name: str, tool_input: dict, mode: PermissionMode
    ) -> PermissionDecision:
        if mode == PermissionMode.headless:
            # Synchronous allowlist check -- no `await` on the deny path, so
            # this can never hang (SPEC.md §13.4).
            if self._headless_allowed(tool_name):
                return PermissionDecision(True, "headless allowlist")
            return PermissionDecision(
                False, f"headless mode: {tool_name!r} is not in the allowlist"
            )

        # Interactive mode.
        if self._interactive_resolver is not None:
            try:
                allowed = await self._interactive_resolver(tool_name, tool_input)
            except Exception as exc:  # noqa: BLE001 - a bad resolver must not hang/crash the turn
                return PermissionDecision(False, f"interactive resolver raised: {exc}")
            return PermissionDecision(bool(allowed), "interactive resolver decision")

        # No UI wired yet -- documented placeholder (see set_interactive_resolver).
        return PermissionDecision(True, "interactive default-allow (no resolver registered)")
