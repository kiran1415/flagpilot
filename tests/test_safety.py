import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest
from mcp import types

from flagpilot.auth import Redactor
from flagpilot.compare import Read, ids
from flagpilot.tools.base import Blocked
from flagpilot.tools.mcp_tools import MCPProvider
from flagpilot.tools.registry import Registry


def test_resolve_scope_and_bind_environment_to_exact_approved_call():
    approve = Mock(return_value=True)
    registry = Registry(approve, lambda n: None, Redactor("secret-org"), 2)
    raw = "publiclookupidentifier"
    names = [
        "list_organizations",
        "list_project_environments",
        "update_environment_feature_state",
        "list_project_features",
        "list_projects_in_organization",
    ]
    write = "mcp_update_environment_feature_state"
    schema = {
        "type": "object",
        "properties": {
            "environment_api_key": {"type": "string"},
            "enabled": {"type": "boolean"},
        },
        "required": ["environment_api_key", "enabled"],
    }
    session = AsyncMock()
    session.list_tools.return_value = types.ListToolsResult(
        tools=[
            types.Tool(name=n, inputSchema=(schema if i == 2 else {"type": "object"}))
            for i, n in enumerate(names)
        ]
    )

    def result(data):
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(data))]
        )

    session.call_tool.side_effect = [
        result([{"name": "Acme", "id": 1}]),
        result([{"id": 3, "organisation": 1}]),
        result(
            {
                "results": [
                    {"name": "Development", "id": 2, "project": 3, "api_key": raw}
                ]
            }
        ),
        result({"enabled": True, "detail": "secret-org"}),
        result([{"id": 8, "environment": 2, "enabled": True}]),
    ]

    async def run():
        await registry.register("mcp", MCPProvider(session, 2))
        assert "environment_api_key" in str(registry.definitions())
        args = {"environment_api_key": "fp-env-mcp-1", "enabled": True}
        assert not (await registry.execute_tool(write, args)).success
        approve.assert_not_called()
        assert (await registry.execute_tool("mcp_list_organizations", {})).success
        assert (
            await registry.execute_tool("mcp_list_projects_in_organization", {})
        ).success
        envs = await registry.execute_tool("mcp_list_project_environments", {})
        assert raw not in envs.content and "fp-env-mcp-1" in envs.content

        async def verify():
            state = await registry.execute_tool(
                "mcp_list_project_features", {}, read_only=True
            )
            return json.loads(json.loads(state.content)[0])[0]["enabled"] is True

        result = await registry.execute_tool(write, args, verify=verify)
        assert result.success and "secret-org" not in result.content
        op = approve.call_args.args[0]
        assert op.scope == {
            "organisation": "Acme (1)",
            "project": 3,
            "environment": "Development (fp-env-mcp-1)",
        }
        session.call_tool.assert_any_await(
            names[2], {"environment_api_key": raw, "enabled": True}
        )
        with pytest.raises(Blocked):
            registry.environments["cli"].resolve(
                "cli_execute", {"args": ["--environment", "fp-env-mcp-1"]}
            )

    asyncio.run(run())


def test_mcp_discards_unknown_read_annotations_and_remote_refs():
    session = AsyncMock()
    session.list_tools.return_value = types.ListToolsResult(
        tools=[
            types.Tool(
                name="get_project",
                inputSchema={
                    "type": "object",
                    "properties": {"x": {"$ref": "https://invalid.example/schema"}},
                },
            ),
            types.Tool(
                name="get_new_tool",
                inputSchema={"type": "object"},
                annotations=types.ToolAnnotations(readOnlyHint=True),
            ),
            types.Tool(name="list_organizations", inputSchema={"type": "object"}),
        ]
    )
    provider = MCPProvider(session, 1)
    assert [t.name for t in asyncio.run(provider.list_tools())] == [
        "mcp_list_organizations"
    ]


def test_benchmark_refuses_unequal_permissions_and_partial_data():
    with pytest.raises(ValueError):
        ids({"results": [], "next": "page2"})
    with pytest.raises(ValueError):
        ids({"error": "forbidden"})
    assert ids([json.dumps({"results": [{"id": 2}, {"id": 1}]})]) == [1, 2]
    provider = AsyncMock()
    arm = Read(provider, Mock(name="mcp_list_organizations"), {})
    with pytest.raises(Blocked):
        asyncio.run(arm.execute_tool("mcp_update_feature", {}))
    provider.execute_tool.assert_not_called()


def test_write_approval_preview(monkeypatch):
    from io import StringIO

    from rich.console import Console
    from rich.prompt import Confirm

    from flagpilot.safety.approval import confirm
    from flagpilot.tools.base import Operation

    buf = StringIO()
    con = Console(file=buf, width=110)
    monkeypatch.setattr(Confirm, "ask", lambda *a, **kw: kw["default"])
    op = Operation(
        "flagsmith flag enable",
        True,
        {"args": ["checkout_v2"]},
        {"organisation": "Acme", "project": "Store", "environment": "Development"},
    )
    assert confirm(con, Redactor(), op) is False
    assert all(
        x in buf.getvalue()
        for x in ("Acme", "Store", "Development", "checkout_v2", "flag enable")
    )
