"""Real-protocol smoke test for quietdesk.mcp.server.

Uses the `mcp` package's own in-memory client/server transport
(`mcp.shared.memory.create_connected_server_and_client_session`) to drive
the actual MCP protocol (initialize, list_tools, call_tool) against a real
`ClientSession`, rather than calling the tool functions directly in-process.
"""

from __future__ import annotations

import contextlib

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from quietdesk.mcp.server import build_server
from scripts.generate_fixtures import main as generate_fixtures_main


def _tool_data(result):
    """Extract the tool's return value from a CallToolResult.

    FastMCP populates `structuredContent` alongside the text `content`
    blocks: a bare dict return comes back as that dict directly, while a
    list return is wrapped as {"result": [...]} (a JSON Schema top-level
    array isn't representable as an object, so FastMCP boxes it). Prefer
    structuredContent over re-parsing the text blocks — the text/JSON split
    across multiple content blocks for list returns isn't the payload shape.
    """
    assert not result.isError, f"tool call reported an error: {result}"
    assert result.structuredContent is not None, "no structuredContent on tool result"
    data = result.structuredContent
    if set(data.keys()) == {"result"}:
        return data["result"]
    return data


@pytest.fixture
async def seeded_db_path(tmp_path):
    db_path = tmp_path / "mcp_smoke.db"
    await generate_fixtures_main(db_path, reset=True)
    return db_path


async def test_list_tools_exposes_all_spec_tools(seeded_db_path, tmp_path):
    server = build_server(seeded_db_path, tmp_path / "memory")
    async with create_connected_server_and_client_session(server) as client:
        tools = await client.list_tools()
        names = {t.name for t in tools.tools}
        assert names == {
            "list_tasks",
            "get_thread_context",
            "draft_reply",
            "send_reply",
            "mark_read",
            "add_reaction",
            "remove_reaction",
            "set_priority",
            "merge_tasks",
            "split_task",
            "move_to_done",
            "add_manual_item",
            "remember",
            "list_related_tasks",
            "dismiss_related_suggestion",
            "set_claude_mode",
            "list_projects",
            "create_project",
            "update_project",
            "delete_project",
            "set_task_project",
            "restart_session",
            "list_prompt_components",
            "set_prompt_component_enabled",
            "run_self_review",
            "list_self_review_proposals",
        }


async def test_list_tasks_over_real_mcp_protocol(seeded_db_path, tmp_path):
    server = build_server(seeded_db_path, tmp_path / "memory")
    async with create_connected_server_and_client_session(server) as client:
        result = await client.call_tool("list_tasks", {"status": "open"})
        tasks = _tool_data(result)
        assert isinstance(tasks, list)
        assert len(tasks) == 5  # the fixture generator seeds 5 open tasks
        assert all(t["status"] == "open" for t in tasks)


async def test_get_thread_context_over_real_mcp_protocol(seeded_db_path, tmp_path):
    server = build_server(seeded_db_path, tmp_path / "memory")
    async with create_connected_server_and_client_session(server) as client:
        listed = _tool_data((await client.call_tool("list_tasks", {"status": "open"})))
        incident = next(t for t in listed if "Acme" in t["title"] and t["category"] == "incident")

        result = await client.call_tool("get_thread_context", {"task_id": incident["id"]})
        ctx = _tool_data(result)
        assert ctx["task"]["id"] == incident["id"]
        assert len(ctx["threads"]) == 1
        assert len(ctx["threads"][0]["messages"]) == 4


async def test_draft_reply_and_send_reply_with_no_sender_over_real_mcp_protocol(
    seeded_db_path, tmp_path
):
    server = build_server(seeded_db_path, tmp_path / "memory")  # no sender_registry -> {}
    async with create_connected_server_and_client_session(server) as client:
        listed = _tool_data(await client.call_tool("list_tasks", {"status": "open"}))
        task = next(t for t in listed if "Acme" in t["title"])
        ctx = _tool_data(
            await client.call_tool("get_thread_context", {"task_id": task["id"]})
        )
        thread_id = ctx["threads"][0]["id"]

        draft = _tool_data(
            await client.call_tool(
                "draft_reply",
                {"task_id": task["id"], "thread_id": thread_id, "text": "on it"},
            )
        )
        assert draft["status"] == "draft"

        sent = _tool_data(
            await client.call_tool("send_reply", {"outbox_id": draft["outbox_id"]})
        )
        assert sent["status"] == "failed"
        assert "no sender registered" in sent["error"]


async def test_remember_over_real_mcp_protocol(seeded_db_path, tmp_path):
    memory_dir = tmp_path / "memory"
    server = build_server(seeded_db_path, memory_dir)
    async with create_connected_server_and_client_session(server) as client:
        result = await client.call_tool("remember", {"fact": "client Acme is prod"})
        assert _tool_data(result)["status"] == "ok"

    notes = (memory_dir / "notes.md").read_text(encoding="utf-8")
    assert "client Acme is prod" in notes


async def test_list_related_tasks_and_dismiss_over_real_mcp_protocol(seeded_db_path, tmp_path):
    from quietdesk.storage import connect
    from quietdesk.tasks.refs import record_thread_refs

    conn = await connect(seeded_db_path)
    server = build_server(seeded_db_path, tmp_path / "memory")
    async with create_connected_server_and_client_session(server) as client:
        listed = _tool_data(await client.call_tool("list_tasks", {"status": "open"}))
        acme_task = next(t for t in listed if "Acme" in t["title"])
        eng_task = next(t for t in listed if "eng-updates" in t["title"])

        acme_ctx = _tool_data(
            await client.call_tool("get_thread_context", {"task_id": acme_task["id"]})
        )
        eng_ctx = _tool_data(
            await client.call_tool("get_thread_context", {"task_id": eng_task["id"]})
        )
        pr_text = "see https://github.com/enneo/assistant/pull/9"
        await record_thread_refs(conn, acme_ctx["threads"][0]["id"], pr_text)
        await record_thread_refs(conn, eng_ctx["threads"][0]["id"], pr_text)

        related = _tool_data(
            await client.call_tool("list_related_tasks", {"task_id": acme_task["id"]})
        )
        assert [r["task_id"] for r in related] == [eng_task["id"]]

        dismissed = _tool_data(
            await client.call_tool(
                "dismiss_related_suggestion",
                {"task_id": acme_task["id"], "other_task_id": eng_task["id"]},
            )
        )
        assert dismissed["status"] == "ok"

        related_after = _tool_data(
            await client.call_tool("list_related_tasks", {"task_id": acme_task["id"]})
        )
        assert related_after == []
    await conn.close()


# --- prompt inspector / self-review tools (SPEC.md §6) -----------------------


async def test_list_prompt_components_over_real_mcp_protocol(seeded_db_path, tmp_path):
    server = build_server(seeded_db_path, tmp_path / "memory")
    async with create_connected_server_and_client_session(server) as client:
        result = await client.call_tool("list_prompt_components", {})
        rows = _tool_data(result)
        # the fixture generator seeds one 'base' and one 'few_shot' row.
        assert len(rows) == 2
        assert {r["kind"] for r in rows} == {"base", "few_shot"}
        assert all(r["prompt_name"] == "classifier" for r in rows)


async def test_list_prompt_components_filters_by_prompt_name(seeded_db_path, tmp_path):
    server = build_server(seeded_db_path, tmp_path / "memory")
    async with create_connected_server_and_client_session(server) as client:
        result = await client.call_tool("list_prompt_components", {"prompt_name": "router"})
        assert _tool_data(result) == []


async def test_set_prompt_component_enabled_toggles_and_persists(seeded_db_path, tmp_path):
    server = build_server(seeded_db_path, tmp_path / "memory")
    async with create_connected_server_and_client_session(server) as client:
        rows = _tool_data(await client.call_tool("list_prompt_components", {}))
        component_id = rows[0]["id"]

        toggled = _tool_data(
            await client.call_tool(
                "set_prompt_component_enabled", {"component_id": component_id, "enabled": False}
            )
        )
        assert toggled == {"status": "ok", "id": component_id, "enabled": False}

        rows_after = _tool_data(await client.call_tool("list_prompt_components", {}))
        assert next(r for r in rows_after if r["id"] == component_id)["enabled"] is False


async def test_set_prompt_component_enabled_reports_failure_for_unknown_id(
    seeded_db_path, tmp_path
):
    server = build_server(seeded_db_path, tmp_path / "memory")
    async with create_connected_server_and_client_session(server) as client:
        result = _tool_data(
            await client.call_tool(
                "set_prompt_component_enabled", {"component_id": 999999, "enabled": True}
            )
        )
        assert result["status"] == "failed"


async def test_run_self_review_over_real_mcp_protocol(seeded_db_path, tmp_path):
    """This calls the real LocalAI endpoint (run_self_review has no LLM
    injection point over MCP -- it loads config itself, matching how e.g.
    a live daemon would run it). Skips gracefully if LocalAI isn't
    reachable, matching this codebase's other live-dependent tests."""
    import httpx

    from quietdesk.config import load_config

    config = load_config()
    try:
        resp = httpx.get(f"{config.llm.base_url}/models", timeout=5.0)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        pytest.skip(f"LocalAI not reachable for run_self_review: {exc}")

    server = build_server(seeded_db_path, tmp_path / "memory")
    async with create_connected_server_and_client_session(server) as client:
        result = await client.call_tool("run_self_review", {})
        proposals = _tool_data(result)
        assert isinstance(proposals, list)


# --- streamable-http transport (a real subprocess + real HTTP client) -------


def _free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def test_streamable_http_transport_end_to_end(seeded_db_path, tmp_path):
    """SPEC.md/mcp/server.py's own docstring flagged HTTP as "unverified
    here" -- this actually launches `python -m quietdesk.mcp.server
    --transport streamable-http` as a real subprocess and drives it with the
    `mcp` package's real streamable-http client, over a real HTTP connection,
    not the in-memory transport the other tests here use."""
    import asyncio
    import sys

    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    port = _free_port()
    memory_dir = tmp_path / "memory"
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "quietdesk.mcp.server",
        "--db",
        str(seeded_db_path),
        "--memory-dir",
        str(memory_dir),
        "--transport",
        "streamable-http",
        "--port",
        str(port),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        # Poll for readiness rather than a fixed sleep -- the server logs
        # "Uvicorn running" once it's actually accepting connections.
        url = f"http://127.0.0.1:{port}/mcp"
        for _ in range(50):
            if proc.returncode is not None:
                output = (await proc.stdout.read()).decode() if proc.stdout else ""
                pytest.fail(f"MCP server subprocess exited early:\n{output}")
            try:
                async with streamable_http_client(url) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        break
            except Exception:
                await asyncio.sleep(0.2)
        else:
            pytest.fail("MCP streamable-http server never became ready")

        async with streamable_http_client(url) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                assert "list_tasks" in {t.name for t in tools.tools}

                result = await session.call_tool("list_tasks", {"status": "open"})
                assert not result.isError
                tasks = _tool_data(result)
                assert isinstance(tasks, list)
                assert len(tasks) == 5
    finally:
        proc.terminate()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        if proc.returncode is None:
            proc.kill()
