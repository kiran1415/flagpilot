"""Paired, read-only benchmark against the same SaaS credential."""

import json
from time import perf_counter

from rich.table import Table

from flagpilot.agent.model import Model
from flagpilot.auth import (
    Redactor,
    model_account,
    model_env,
    organisation_account,
    organisation_env,
    resolve_key,
)
from flagpilot.history import History
from flagpilot.tools.base import Blocked, ToolFailure
from flagpilot.tools.cli_tools import CLIProvider
from flagpilot.tools.mcp_tools import connect
from flagpilot.tools.registry import Registry
from flagpilot.workflows.resources import Resources


def ids(value):
    # MCP can return a structured object, an object wrapped in 'result', or
    # text blocks containing JSON. Reject partial pages or unknown envelopes.
    if isinstance(value, str):
        return ids(json.loads(value))
    if isinstance(value, dict):
        if value.get("next"):
            raise ValueError("Paginated result")
        for key in ("results", "result", "data", "items"):
            if key in value:
                found = ids(value[key])
                if value.get("count", len(found)) != len(found):
                    raise ValueError("Incomplete result")
                return found
        raise ValueError("Unknown result envelope")
    if isinstance(value, list):
        if len(value) == 1 and isinstance(value[0], str):
            return ids(value[0])
        if all(isinstance(row, dict) and type(row.get("id")) is int for row in value):
            result = sorted(row["id"] for row in value)
            if len(set(result)) != len(result):
                raise ValueError("Duplicate resource IDs")
            return result
    raise ValueError("Expected an organisation list")


class Read:
    """Expose exactly one discovered, preflighted read and its original schema."""

    def __init__(self, provider, tool, arguments):
        self.provider = provider
        self.tool = tool
        self.arguments = arguments
        self.calls = 0
        self.results = []
        self.seconds = 0.0

    async def list_tools(self):
        return [self.tool]

    async def inspect(self, name, arguments):
        if name != self.tool.name or arguments != self.arguments:
            raise Blocked("Use the specified organisation list call and arguments.")
        op = await self.provider.inspect(name, arguments)
        if op.write:
            raise Blocked("Benchmark permits only reads.")
        return op

    async def execute_tool(self, name, arguments):
        await self.inspect(name, arguments)
        self.calls += 1
        start = perf_counter()
        try:
            result = await self.provider.execute_tool(name, arguments)
            self.results.append(ids(result))
            return result
        finally:
            self.seconds += perf_counter() - start


class Usage:
    def __init__(self, model):
        self.model = model
        self.tokens = []
        self.costs = []

    async def complete(self, messages, definitions):
        try:
            reply = await self.model.complete(messages, definitions)
        except BaseException:
            self.tokens.append(None)
            self.costs.append(None)
            raise
        self.tokens.append(reply.tokens)
        self.costs.append(reply.cost)
        return reply


async def compare(
    config,
    console,
    runs,
    operation="organisations",
    organisation_id=None,
    project_id=None,
):
    from flagpilot.agent.graph import Agent

    if operation not in {"organisations", "projects", "environments", "features"}:
        raise ToolFailure("Choose organisations, projects, environments or features.")
    if (
        operation != "organisations"
        and not organisation_id
        or operation in {"environments", "features"}
        and not project_id
    ):
        raise ToolFailure(
            "Supply --organisation-id and, for environments or features, --project-id."
        )
    if (
        config.flagsmith_api_url != "https://api.flagsmith.com"
        or config.flagsmith_mcp_url != "https://mcp.flagsmith.com/mcp"
    ):
        raise ToolFailure(
            "Paired benchmarks require the matching Flagsmith SaaS API and MCP endpoints."
        )
    key = resolve_key(model_account(config), model_env(config), "LLM API key")
    org = resolve_key(
        organisation_account(config),
        organisation_env(config),
        "Flagsmith Organisation API key",
    )
    if not key or not org:
        raise ToolFailure(
            "Comparison requires both the LLM key and a Flagsmith SaaS Organisation key."
        )
    cli = CLIProvider(
        config.timeout, api_url=config.flagsmith_api_url, benchmark_key=org
    )
    redact = Redactor(key, org)
    model = Model(config, key)
    console.print(
        f"Comparing {operation} on Flagsmith SaaS with the same Organisation key."
    )
    async with connect(org, config.timeout, config.flagsmith_mcp_url) as mcp:
        cli_tools = {t.name: t for t in await cli.list_tools()}
        mcp_tools = {t.name: t for t in await mcp.list_tools()}
        # Resolve the same owner on both arms before benchmarking a narrower resource.
        for kind in (["organisations"] if operation != "organisations" else []) + (
            ["projects"] if operation in {"environments", "features"} else []
        ):
            calls = [
                Resources(None, p).list_call(
                    kind, organisation_id if kind == "projects" else None
                )
                for p in ("cli", "mcp")
            ]
            target_id = organisation_id if kind == "organisations" else project_id
            for provider, call in zip((cli, mcp), calls):
                if target_id not in ids(
                    await provider.execute_tool(call.name, call.args)
                ):
                    raise ToolFailure(
                        "Could not confirm shared access to the requested scope."
                    )
        cli_call, mcp_call = [
            Resources(None, p).list_call(operation, organisation_id, project_id)
            for p in ("cli", "mcp")
        ]
        if mcp_call.name not in mcp_tools:
            raise ToolFailure("Equivalent read unavailable.")
        arms = {
            "cli": Read(cli, cli_tools[cli_call.name], cli_call.args),
            "mcp": Read(mcp, mcp_tools[mcp_call.name], mcp_call.args),
        }
        try:
            for arm in arms.values():
                await arm.execute_tool(arm.tool.name, arm.arguments)
            expected = arms["cli"].results[0]
            if expected != arms["mcp"].results[0]:
                raise ValueError("Different resource IDs")
        except Exception:
            raise ToolFailure(
                "Could not verify equivalent, complete resource lists. Comparison skipped."
            ) from None
        totals = {}
        for prefix, arm in arms.items():
            usage = Usage(model)
            arm.calls, arm.seconds = 0, 0.0
            arm.results.clear()
            registry = Registry(
                lambda op: False,
                lambda name: console.print(name),
                redact,
                config.timeout,
            )
            await registry.register(prefix, arm)
            totals[prefix] = [usage, registry, 0, 0.0]
        for n in range(runs):
            for prefix in ("cli", "mcp") if n % 2 == 0 else ("mcp", "cli"):
                arm = arms[prefix]
                usage, registry, _, _ = totals[prefix]
                agent = Agent(usage, registry, config, workflows_enabled=False)
                start = perf_counter()
                arm.results.clear()
                answer = await agent.ask(
                    f"Use {arm.tool.name} with {json.dumps(arm.arguments)} to read {operation}. "
                    "Return only the sorted JSON array of integer resource IDs."
                )
                totals[prefix][3] += perf_counter() - start
                if any(result != expected for result in arm.results):
                    raise ToolFailure(
                        "The resource set changed during comparison. Results discarded."
                    )
                try:
                    output = json.loads(answer)
                except ValueError:
                    output = None
                correct = (
                    arm.results
                    and isinstance(output, list)
                    and all(type(x) is int for x in output)
                    and output == expected
                )
                totals[prefix][2] += int(bool(correct))
        table = Table(
            title=f"{operation.title()} listing · {runs} trial(s) per provider"
        )
        for heading in (
            "Provider",
            "Mean task (s)",
            "Mean tool (s)",
            "Tool calls",
            "Tokens",
            "Success",
            "Est. USD",
        ):
            table.add_column(heading)
        for prefix, (usage, _, wins, elapsed) in totals.items():
            arm = arms[prefix]
            History().benchmark(
                config.flagsmith_api_url,
                prefix,
                operation,
                f"{organisation_id}/{project_id}",
                wins,
                runs,
                elapsed / runs,
                None if None in usage.tokens else sum(usage.tokens) / runs,
                None if None in usage.costs else sum(usage.costs) / runs,
            )
            table.add_row(
                prefix,
                f"{elapsed / runs:.3f}",
                f"{arm.seconds / arm.calls:.3f}" if arm.calls else "—",
                str(arm.calls),
                str(sum(usage.tokens)) if None not in usage.tokens else "unknown",
                f"{wins}/{runs} ({100 * wins / runs:.0f}%)",
                f"{sum(usage.costs):.6f}" if None not in usage.costs else "unknown",
            )
        console.print(table)
