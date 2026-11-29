import getpass
import sys

import keyring
from keyring.errors import KeyringError
from rich.prompt import Confirm, Prompt

from flagpilot.auth import model_account, organisation_account
from flagpilot.config import NATIVE, PROVIDERS, Config, config_path, save_config


def setup(console):
    console.print("Choose a LiteLLM provider and a model with tool-calling support.")
    console.print(", ".join(PROVIDERS))
    provider = Prompt.ask("Provider", console=console).strip().lower()
    model = Prompt.ask("Model ID (as listed by your provider)", console=console)
    base = (
        Prompt.ask("OpenAI-compatible base URL", console=console)
        if provider not in NATIVE
        else None
    )
    flagsmith_api_url = Prompt.ask(
        "Flagsmith API URL", default="https://api.flagsmith.com", console=console
    )
    flagsmith_mcp_url = Prompt.ask(
        "Flagsmith MCP URL", default="https://mcp.flagsmith.com/mcp", console=console
    )
    config = Config(
        provider=provider,
        model=model,
        api_base=base,
        flagsmith_api_url=flagsmith_api_url,
        flagsmith_mcp_url=flagsmith_mcp_url,
    )
    save_config(config)
    console.print(f"Saved settings to {config_path()}", markup=False)
    if sys.stdin.isatty() and sys.stderr.isatty():
        for account, label in [
            (model_account(config), "LLM"),
            (organisation_account(config), "Flagsmith Organisation"),
        ]:
            if Confirm.ask(
                f"Store a {label} API key in the OS keyring?",
                console=console,
                default=False,
            ):
                value = getpass.getpass(f"{label} API key: ").strip()
                if value:
                    try:
                        keyring.set_password("flagpilot", account, value)
                    except (KeyringError, RuntimeError):
                        console.print(
                            "OS keyring unavailable. Use an environment variable or the session prompt."
                        )
