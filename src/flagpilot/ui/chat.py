from contextlib import AsyncExitStack
from enum import Enum

import httpx
from rich.prompt import Prompt
from rich.text import Text

from flagpilot.agent.model import Model
from flagpilot.auth import (
    Redactor,
    model_account,
    model_env,
    organisation_account,
    organisation_env,
    resolve_key,
)
from flagpilot.safety.approval import confirm
from flagpilot.tools.base import ToolFailure
from flagpilot.tools.registry import Registry


class Mode(str, Enum):
    all = "all"
    cli = "cli"
    mcp = "mcp"


async def chat(settings, mode, console, *, dry_run=False, resume=None):
    llm_key = (
        None
        if resume
        else resolve_key(model_account(settings), model_env(settings), "LLM API key")
    )
    if not llm_key and not resume:
        raise ToolFailure(
            "Missing LLM API key. Set "
            + model_env(settings)[0]
            + " or use the interactive prompt."
        )
    org_key = (
        resolve_key(
            organisation_account(settings),
            organisation_env(settings),
            "Flagsmith Organisation API key",
        )
        if mode != Mode.cli
        else None
    )
    redact = Redactor(llm_key, org_key)
    registry = Registry(
        lambda op: confirm(console, redact, op),
        lambda name: console.print(Text(redact.text(name), style="cyan")),
        redact,
        settings.timeout,
        dry_run=dry_run,
    )
    from flagpilot.history import History

    registry.history_store = History(redactor=redact)
    registry.save_plan = registry.history_store.save
    if dry_run:
        console.print("Dry run · discovery enabled, mutations blocked")
    console.print(Text("Model  " + redact.text(settings.model_id), style="bold"))
    async with AsyncExitStack() as stack:
        if mode != Mode.mcp:
            from flagpilot.tools.cli_tools import CLIProvider

            try:
                await registry.register(
                    "cli",
                    CLIProvider(settings.timeout, api_url=settings.flagsmith_api_url),
                )
                console.print("CLI ready · installed commands discovered")
            except ToolFailure as exc:
                console.print(Text(f"CLI unavailable · {exc}"))
            except Exception:
                console.print("CLI unavailable · could not read the installed CLI help")
        if mode != Mode.cli:
            if not org_key:
                console.print("MCP unavailable · Organisation API key missing")
            else:
                from flagpilot.tools.mcp_tools import connect

                try:
                    provider = await stack.enter_async_context(
                        connect(
                            org_key,
                            settings.timeout,
                            settings.flagsmith_mcp_url,
                            api_url=settings.flagsmith_api_url,
                        )
                    )
                    await registry.register("mcp", provider)
                    console.print("MCP connected · tool catalog loaded")
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code in {401, 403}:
                        console.print(
                            "MCP authentication failed · use an Organisation API key accepted by the configured MCP server"
                        )
                    elif exc.response.status_code == 404:
                        console.print(
                            f"MCP endpoint not found · {settings.flagsmith_mcp_url} is not a Flagsmith MCP endpoint"
                        )
                    else:
                        console.print(
                            f"MCP server returned HTTP {exc.response.status_code} · check its URL and configuration"
                        )
                except (httpx.ConnectError, httpx.TimeoutException):
                    console.print(
                        f"MCP server unreachable · check {settings.flagsmith_mcp_url} and that the MCP server is running"
                    )
                except Exception:
                    console.print(
                        "MCP handshake failed · check that the configured URL speaks Streamable HTTP MCP and accepts an Organisation API key"
                    )
        if not registry.tools:
            if mode == Mode.mcp and settings.flagsmith_api_url.startswith(
                ("http://localhost", "http://127.0.0.1")
            ):
                raise ToolFailure(
                    "No MCP tools available. A local Flagsmith API on port 8000 is not an MCP server. "
                    "Run `flagpilot chat --tools cli` to use its CLI, or start a Flagsmith MCP server and set FLAGPILOT_FLAGSMITH_MCP_URL to that server's URL."
                )
            raise ToolFailure("No tools available for the selected mode.")
        if resume:
            from flagpilot.workflows.engine import Workflows

            plan = registry.history_store.get(resume)
            console.print(Text(await Workflows(registry, settings).resume(plan)))
            return
        from flagpilot.agent.graph import Agent

        agent = Agent(Model(settings, llm_key), registry, settings)
        console.print("Enter a request or /help.")
        while True:
            # Rich's default string prompt interprets markup when printing, so all
            # messages originating outside the application are rendered as Text.
            try:
                message = Prompt.ask("You", console=console).strip()
            except EOFError:
                break
            if message == "/exit":
                break
            if message == "/clear":
                agent.history.clear()
                console.print("Conversation cleared.")
            elif message == "/tools":
                for tool in registry.tools.values():
                    console.print(Text(redact.text(f"{tool.name}  {tool.description}")))
            elif message == "/help":
                console.print(
                    "/tools  List available tools\n/clear  Clear conversation\n/exit   End session"
                )
            elif message.startswith("/"):
                console.print("Unknown command. Enter /help.")
            elif message:
                console.print(Text(await agent.ask(message)))
