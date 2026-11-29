import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from flagpilot.agent.graph import Agent
from flagpilot.agent.model import ModelReply
from flagpilot.auth import Redactor
from flagpilot.config import Config
from flagpilot.tools.base import Blocked, Operation, Tool
from flagpilot.tools.registry import Registry


class Provider:
    def __init__(self, prefix, result):
        self.prefix = prefix
        self.run = AsyncMock(return_value=result)

    async def list_tools(self):
        return [
            Tool(f"{self.prefix}_{verb}", verb, {"type": "object"})
            for verb in ("read", "write")
        ]

    async def inspect(self, name, args):
        if args.get("bad"):
            raise Blocked("Invalid target.")
        return Operation(
            name,
            name.endswith("_write"),
            args,
            {"organisation": 7, "project": 5, "environment": 9},
        )

    async def execute_tool(self, name, arguments):
        return await self.run(name, arguments)


def call(name, id="c1", **arguments):
    return {
        "id": id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


async def make(replies, approve=True, limit=8):
    config = Config(provider="openai", model="from-user", max_iterations=limit)
    registry = Registry(
        Mock(return_value=approve), Mock(), Redactor("private-session-key"), 2
    )
    cli = Provider("cli", "cli response")
    mcp = Provider(
        "mcp", {"password": "unrecognizable-secret", "x": "private-session-key"}
    )
    await registry.register("cli", cli)
    await registry.register("mcp", mcp)
    model = Mock()
    model.complete = AsyncMock(side_effect=replies)
    return Agent(model, registry, config), cli, mcp


def test_combined_reads_and_history_redaction():
    async def run():
        agent, cli, mcp = await make(
            [
                ModelReply("", [call("cli_read"), call("mcp_read", "c2")]),
                ModelReply("Found both"),
                ModelReply("Follow-up"),
            ]
        )
        assert await agent.ask("show both private-session-key") == "Found both"
        assert await agent.ask("which?") == "Follow-up"
        cli.run.assert_awaited_once()
        mcp.run.assert_awaited_once()
        agent.registry.approve.assert_not_called()
        for serialized in (
            str(agent.history),
            str(agent.model.complete.await_args_list),
        ):
            assert (
                "private-session-key" not in serialized
                and "unrecognizable-secret" not in serialized
            )
            assert "Found both" in serialized and "cli response" in serialized

    asyncio.run(run())


@pytest.mark.parametrize("approved", [False, True])
def test_write_gate_and_rejection_stops_batch(approved):
    # Exercise the normal graph entry point. Raw model tool calls are now read-only.
    from test_workflows import CONFIG, OBJECTIVE, proposal, session

    async def run():
        deployment, registry, _ = await session(Mock(return_value=approved))
        agent = Agent(
            Mock(complete=AsyncMock(return_value=proposal())), registry, CONFIG
        )
        answer = await agent.ask(OBJECTIVE)
        if approved:
            assert "COMPLETED" in answer and registry.approve.call_count == 2
            assert (
                registry.approve.call_args_list[0].args[0].arguments
                == deployment.submissions[0][1]
            )
            assert len(deployment.submissions) == 2
        else:
            assert "declined" in answer and registry.approve.call_count == 1
            assert not deployment.submissions

    asyncio.run(run())


def test_uncertain_write_never_falls_back():
    from test_workflows import CONFIG, OBJECTIVE, proposal, session

    async def run():
        deployment, registry, _ = await session()
        deployment.timeout = True
        model = Mock(complete=AsyncMock(return_value=proposal()))
        agent = Agent(model, registry, CONFIG)
        # Register the alternate after planning, as if it recovered during the write.
        alternate = Provider("cli", {})

        async def prepare(*args):
            api, plan = await original(*args)
            await registry.register("cli", alternate)
            return api, plan

        original = agent.workflows.prepare
        agent.workflows.prepare = prepare
        assert "uncertain" in (await agent.ask(OBJECTIVE)).lower()
        alternate.run.assert_not_called()
        model.complete.assert_awaited_once()
        assert len(deployment.submissions) == 2
        assert deployment.reads[-1][0] == "list_project_features"

    asyncio.run(run())


def test_read_fallback_and_limit():
    async def run():
        agent, cli, mcp = await make(
            [ModelReply("", [call("mcp_read")]), ModelReply("", [call("cli_read")])],
            limit=2,
        )
        mcp.run.side_effect = RuntimeError("private-session-key")
        assert "limit" in await agent.ask("read")
        cli.run.assert_awaited_once()
        assert "private-session-key" not in str(agent.history)

    asyncio.run(run())


def test_schema_unknown_and_model_errors():
    async def run():
        agent, cli, mcp = await make(
            [
                ModelReply("", [call("cli_write", bad=True), call("no_tool", "c2")]),
                TimeoutError(),
            ]
        )
        assert "timed out" in await agent.ask("go")
        assert "Unknown" in str(agent.history)
        cli.run.assert_not_called()
        agent.registry.approve.assert_not_called()

    asyncio.run(run())
