import asyncio
from unittest.mock import AsyncMock

import pytest
from mcp import types

from flagpilot.tools.base import Blocked, ToolFailure
from flagpilot.tools.cli_tools import CLIProvider
from flagpilot.tools.mcp_tools import MCPProvider


@pytest.fixture
def cli(tmp_path, monkeypatch):
    # A real subprocess exercises argv boundaries, exit codes, and cancellation.
    path = tmp_path / "flagsmith"
    path.write_text("""#!/usr/bin/env python3
import json, sys, time
args = sys.argv[1:]
if args[-1] == '--help':
    path = args[:-1]
    children = {(): ['flag','project','api','auth'], ('flag',): ['get','enable'],
                ('project',): ['list'], ('auth',): ['token']}
    kids = children.get(tuple(path), [])
    print('Usage:\\n  flagsmith ' + ' '.join(path + (['[command]'] if kids else
          (['<feature>'] if path[0] == 'flag' else []) + ['[flags]'])))
    print('Available Commands:')
    for k in kids: print('  '+ k +'   description')
    print('Global Flags:\\n  -p, --project string   project name\\n      --organisation string   org'
          '\\n      --environment string   env\\n      --api-url string   host'
          '\\n      --json   JSON output\\n      --yes   confirm')
elif 'slow' in args: time.sleep(15)
elif 'fail' in args: sys.exit(3)
else: print(json.dumps(args))
""")
    path.chmod(0o755)
    import os

    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    return CLIProvider(3)


def test_discover_help_and_execute(cli):
    async def run():
        assert len(await cli.list_tools()) == 3
        result = await cli.execute_tool("cli_discover_commands", {})
        assert set(result) == {"flag", "project", "auth"}
        help_info = await cli.execute_tool("cli_get_help", {"path": ["flag", "get"]})
        assert "<feature>" in help_info["usage"]
        assert "api-url" not in str(help_info)
        args = {"path": ["flag", "get"], "args": ["name with spaces", "--project", "2"]}
        assert await cli.execute_tool("cli_execute", args) == [
            "flag",
            "get",
            *args["args"],
            "--json",
        ]

    asyncio.run(run())


@pytest.mark.parametrize(
    "path,args",
    [
        (["api"], []),
        (["auth", "token"], []),
        (["flag"], ["enable", "a"]),
        (["flag", "get"], ["a", "--api-url", "other"]),
        (["flag", "get"], ["a", "--project"]),
        (["flag", "get"], ["a", "--project", "--yes"]),
        (["flag", "get"], ["a", "--value", "1"]),
        (["flag", "get"], ["a", "b"]),
        (["flag", "get"], ["@file"]),
        (["flag", "enable"], ["a"]),
        (["flag", "get"], ["-pX"]),
    ],
)
def test_cli_blocks(cli, path, args):
    with pytest.raises(Blocked):
        asyncio.run(cli.execute_tool("cli_execute", {"path": path, "args": args}))


def test_cli_failure_and_timeout(cli):
    async def run():
        with pytest.raises(ToolFailure, match="status 3"):
            await cli.execute_tool(
                "cli_execute", {"path": ["flag", "get"], "args": ["fail"]}
            )
        cli.timeout = 0.1
        with pytest.raises(TimeoutError):
            await cli.execute_tool(
                "cli_execute", {"path": ["flag", "get"], "args": ["slow"]}
            )

    asyncio.run(run())


def test_mcp_discovery_execution_and_error():
    schema = {
        "type": "object",
        "properties": {"project_id": {"type": "integer"}},
        "required": ["project_id"],
    }

    def page(names, cursor=None):
        return types.ListToolsResult(
            tools=[types.Tool(name=n, inputSchema=schema) for n in names],
            nextCursor=cursor,
        )

    session = AsyncMock()
    session.list_tools.side_effect = [
        page(["get_project", "get_unknown"], "p2"),
        page(["create_feature"]),
    ]
    session.call_tool.return_value = types.CallToolResult(
        content=[], structuredContent={"name": "demo"}
    )
    provider = MCPProvider(session, 2)

    async def run():
        assert [t.name for t in await provider.list_tools()] == [
            "mcp_get_project",
            "mcp_create_feature",
        ]
        assert session.list_tools.await_args.kwargs["params"].cursor == "p2"
        for name, args in [
            ("mcp_get_unknown", {}),
            ("mcp_get_project", {"project_id": "1"}),
        ]:
            with pytest.raises(Blocked):
                await provider.execute_tool(name, args)
        session.call_tool.assert_not_called()
        args = {"project_id": 1}
        op = await provider.inspect("mcp_create_feature", args)
        assert op.write and op.scope == {"project": 1}
        assert await provider.execute_tool("mcp_get_project", args) == {"name": "demo"}
        session.call_tool.assert_awaited_once_with("get_project", args)
        session.call_tool.return_value = types.CallToolResult(isError=True, content=[])
        with pytest.raises(ToolFailure):
            await provider.execute_tool("mcp_get_project", args)

    asyncio.run(run())


def test_real_sdk_over_mock_http(monkeypatch):
    import json

    import httpx
    from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS

    from flagpilot.tools import mcp_tools

    calls = []

    async def handler(request):
        assert str(request.url) == "http://localhost:8002/mcp"
        assert request.headers["authorization"] == "Api-Key private-test"
        msg = json.loads(request.content)
        method = msg["method"]
        calls.append(method)
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "initialize":
            result = {
                "protocolVersion": SUPPORTED_PROTOCOL_VERSIONS[-1],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "test-sdk-peer", "version": "1"},
            }
        elif method == "tools/list":
            result = {
                "tools": [{"name": "get_project", "inputSchema": {"type": "object"}}]
            }
        else:
            assert method == "tools/call"
            result = {
                "content": [{"type": "text", "text": "actual HTTP mock response"}]
            }
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": msg["id"], "result": result}
        )

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        headers={"Authorization": "Api-Key private-test"},
    )

    def configured_client(**kwargs):
        assert kwargs["headers"] == {"Authorization": "Api-Key private-test"}
        assert not kwargs["follow_redirects"]
        return client

    monkeypatch.setattr(mcp_tools.httpx, "AsyncClient", configured_client)

    async def run():
        async with mcp_tools.connect(
            "private-test", 2, "http://localhost:8002/mcp"
        ) as provider:
            await provider.list_tools()
            assert await provider.execute_tool("mcp_get_project", {}) == [
                "actual HTTP mock response"
            ]
        assert client.is_closed

    asyncio.run(run())
    assert calls[:2] == ["initialize", "notifications/initialized"]
    assert calls[-1] == "tools/call"


def test_cli_uses_configured_flagsmith_url(cli, monkeypatch):
    seen = {}
    original = asyncio.create_subprocess_exec

    async def capture(*argv, **kwargs):
        seen["url"] = kwargs["env"].get("FLAGSMITH_API_URL")
        return await original(*argv, **kwargs)

    cli.api_url = "http://localhost:8000/api/v1"
    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    asyncio.run(cli.list_tools())
    assert seen["url"] == "http://localhost:8000/api/v1"


def test_cli_approved_command_arguments(cli):
    args = {
        "path": ["flag", "enable"],
        "args": [
            "dark_mode",
            "--organisation",
            "5",
            "--project",
            "8",
            "--environment",
            "dev",
        ],
    }

    async def run():
        op = await cli.inspect("cli_execute", args)
        assert op.write and op.scope == {
            "organisation": "5",
            "project": "8",
            "environment": "dev",
        }
        assert await cli.execute_tool("cli_execute", args) == [
            *args["path"],
            *args["args"],
            "--json",
            "--yes",
        ]

    asyncio.run(run())


def test_read_cannot_gain_mutation_switch_from_new_help(cli):
    async def run():
        info = await cli._help(("flag", "get"))
        info.options["enable"] = (False, "--enable   enable the flag")
        with pytest.raises(Blocked):
            await cli.inspect(
                "cli_execute", {"path": ["flag", "get"], "args": ["demo", "--enable"]}
            )

    asyncio.run(run())
