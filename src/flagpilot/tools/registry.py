import asyncio
import json
from dataclasses import dataclass, replace
from typing import Any

from flagpilot.safety.environments import Environments, Scope
from flagpilot.tools.base import Blocked, Provider, ToolFailure


@dataclass(frozen=True)
class Outcome:
    content: str
    stop: bool = False
    success: bool = False
    decision: str | None = None
    data: Any = None


class Registry:
    def __init__(self, approve, announce, redactor, timeout, *, dry_run=False):
        self.dry_run = dry_run
        self.approve = approve
        self.announce = announce
        self.redactor = redactor
        self.timeout = timeout
        self.tools = {}
        self.providers = {}
        self.environments = {prefix: Environments(prefix) for prefix in ("cli", "mcp")}
        self.scope = Scope()

    async def register(self, prefix: str, provider: Provider):
        async with asyncio.timeout(self.timeout):
            tools = await provider.list_tools()
        for tool in tools:
            if not tool.name.startswith(prefix + "_") or tool.name in self.tools:
                raise ToolFailure("Invalid provider namespace.")
        for tool in tools:
            self.tools[tool.name] = tool
            self.providers[tool.name] = provider

    def definitions(self):
        return [
            self.redactor.data(tool.definition(), schema=True)
            for tool in self.tools.values()
        ]

    async def inspect(self, name, arguments):
        provider = self.providers.get(name)
        if provider is None:
            raise Blocked("Unknown or unavailable tool.")
        environments = self.environments[name.split("_", 1)[0]]
        async with asyncio.timeout(self.timeout):
            op = await provider.inspect(name, arguments)
            submitted = environments.resolve(name, arguments)
            if op.write and name.startswith("mcp_"):
                op = replace(op, scope=self.scope.for_write(op, environments))
            elif op.write and op.scope.get("environment") in environments.labels:
                label = environments.labels[op.scope["environment"]]
                if label["project"] is not None and str(label["project"]) != str(
                    op.scope.get("project")
                ):
                    raise Blocked("Environment belongs to a different project.")
                op = replace(
                    op, scope={**op.scope, "environment": label["environment"]}
                )
            return op, submitted

    async def execute_tool(
        self, name, arguments, *, read_only=False, on_decision=None, verify=None
    ):
        try:
            op, submitted = await self.inspect(name, arguments)
            provider = self.providers[name]
            environments = self.environments[name.split("_", 1)[0]]
        except Blocked as exc:
            return Outcome(self.redactor.text(str(exc)))
        except Exception:
            return Outcome(
                "Could not validate the operation. No command was submitted."
            )
        self.announce(name if name == op.label else f"{name}  ·  {op.label}")
        if op.write:
            if self.dry_run:
                return Outcome("Dry-run policy blocked a mutation.", stop=True)
            if read_only:
                return Outcome("This task allows reads only.", stop=True)
            if verify is None:
                return Outcome(
                    "A mutation requires a planned, independent readback.", stop=True
                )
            approved = self.approve(op)
            if on_decision is not None:
                on_decision(approved)
            if not approved:
                return Outcome(
                    "User declined the change. No mutation was submitted.",
                    stop=True,
                    decision="rejected",
                )
        try:
            async with asyncio.timeout(self.timeout):
                result = await provider.execute_tool(name, submitted)
            env_read = name in {
                "mcp_list_environments",
                "mcp_list_project_environments",
            }
            cli_path = arguments.get("path") if name == "cli_execute" else None
            if env_read or cli_path in (
                ["environment", "list"],
                ["environment", "get"],
                ["config"],
            ):
                result = environments.observe(result, cli_config=cli_path == ["config"])
                for key in environments.by_key:
                    if key not in self.redactor.values:
                        self.redactor.values.append(key)
            if name.startswith("mcp_") and not op.write:
                self.scope.observe(name, arguments, result)
            cleaned = self.redactor.data(result)
            safe = json.dumps(cleaned, ensure_ascii=False, allow_nan=False)
            if len(safe) > 32000:
                safe = safe[:32000] + " … [truncated; request a narrower result]"
            outcome = Outcome(safe, success=True, data=cleaned if read_only else None)
        except Exception as exc:
            detail = (
                "Timed out."
                if isinstance(exc, TimeoutError)
                else "Provider execution failed."
            )
            if op.write:
                outcome = Outcome(
                    f"{detail} Write outcome is uncertain. Verify current state before retrying.",
                    stop=True,
                    decision="uncertain",
                )
            else:
                return Outcome(f"{detail} Check permissions and scope.")
        if op.write:
            try:
                verified = await verify()
            except Exception:
                return Outcome(
                    "Write submitted. Independent readback unavailable.",
                    stop=True,
                    decision="uncertain",
                )
            if outcome.decision == "uncertain":
                return outcome
            if verified is not True:
                return Outcome(
                    "Verification mismatch. Compare Expected and Observed.",
                    stop=True,
                    decision="mismatch",
                )
        return outcome
