import asyncio
import logging
from typing import Annotated

import typer
from pydantic import ValidationError
from rich.console import Console

from flagpilot.config import config_path, load_config
from flagpilot.tools.base import Blocked, ToolFailure
from flagpilot.ui.chat import Mode
from flagpilot.ui.chat import chat as run_chat
from flagpilot.ui.setup import setup

app = typer.Typer(
    no_args_is_help=True,
    pretty_exceptions_enable=False,
    help="Manage Flagsmith with natural language.",
)
console = Console()


def settings():
    try:
        return load_config()
    except (ValueError, OSError):
        console.print(
            "Missing or invalid configuration. Run flagpilot init or check FLAGPILOT settings."
        )
        raise typer.Exit(2) from None


@app.command()
def init():
    """Choose a model and configure secure credentials."""
    try:
        setup(console)
    except (ValidationError, OSError):
        console.print(
            "Could not save settings. Check provider, model ID, base URL and config directory."
        )
        raise typer.Exit(2) from None


@app.command()
def config():
    """Show effective non-secret settings."""
    console.print(str(config_path()), markup=False)
    console.print_json(settings().model_dump_json())


@app.command()
def chat(
    tools: Annotated[
        Mode, typer.Option("--tools", help="Tool providers to enable.")
    ] = Mode.all,
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview verified-scope plans and block all writes."
    ),
):
    """Start an interactive Flagsmith session."""
    # Raw debug records from SDKs can contain request bodies or headers.
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(run_chat(settings(), tools, console, dry_run=dry_run))
    except ToolFailure as exc:
        console.print(str(exc), markup=False)
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        console.print("Session interrupted. Verify any change that was in progress.")
        raise typer.Exit(130) from None
    except Exception:
        console.print(
            "Session ended after a connection or provider error. Verify any pending change."
        )
        raise typer.Exit(1) from None


history_app = typer.Typer(
    help="View saved workflow executions.", invoke_without_command=True
)
app.add_typer(history_app, name="history")


@history_app.callback()
def history(ctx: typer.Context):
    if ctx.invoked_subcommand is None:
        from flagpilot.history import History

        rows = History().summaries()
        for row in rows:
            console.print("  ".join(row), markup=False)
        if not rows:
            console.print("No saved workflows.")


@history_app.command("show")
def history_show(workflow_id: str):
    from flagpilot.history import History
    from flagpilot.workflows.engine import report

    try:
        store = History()
        plan = store.get(workflow_id)
        console.print(plan.objective, markup=False)
        console.print(report(plan), markup=False)
        decisions = {}
        for stamp, status, steps in store.events(plan.id):
            for key, info in steps.items():
                approved = info["approved"]
                if approved is not None and decisions.get(key) != approved:
                    console.print(
                        f"{stamp}  {key}  " + ("approved" if approved else "declined"),
                        markup=False,
                    )
                decisions[key] = approved
    except Blocked as exc:
        console.print(str(exc), markup=False)
        raise typer.Exit(1) from None


@app.command()
def resume(workflow_id: str):
    """Recheck the saved deployment and request fresh approval for pending steps."""
    from flagpilot.history import History

    logging.disable(logging.CRITICAL)
    try:
        plan = History().get(workflow_id)
        asyncio.run(run_chat(settings(), Mode(plan.provider), console, resume=plan.id))
    except (Blocked, ToolFailure) as exc:
        console.print(str(exc), markup=False)
        raise typer.Exit(1) from None


@app.command()
def compare(
    runs: int = typer.Option(1, min=1, max=20),
    operation: str = typer.Option("organisations"),
    organisation_id: int | None = typer.Option(None, min=1),
    project_id: int | None = typer.Option(None, min=1),
):
    """Benchmark equivalent read-only CLI and MCP resource listings."""
    from flagpilot.compare import compare as benchmark

    # Raw debug records from SDKs can contain request bodies or headers.
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(
            benchmark(settings(), console, runs, operation, organisation_id, project_id)
        )
    except ToolFailure as exc:
        console.print(str(exc), markup=False)
        raise typer.Exit(1) from None
    except Exception:
        console.print(
            "Comparison unavailable. Check provider connections and configuration."
        )
        raise typer.Exit(1) from None


if __name__ == "__main__":
    app()
