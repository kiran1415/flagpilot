import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import keyring
import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from flagpilot.agent.model import Model
from flagpilot.auth import Redactor, model_account, organisation_env, resolve_key
from flagpilot.cli import app
from flagpilot.config import Config, config_path, load_config, save_config


@pytest.mark.parametrize(
    "provider", ["openai", "gemini", "anthropic", "openrouter", "groq", "custom"]
)
def test_provider_routing(monkeypatch, provider):
    config = Config(
        provider=provider,
        model="vendor/supplied-id" if provider == "openrouter" else "supplied-id",
        api_base="http://localhost:9000/v1" if provider == "custom" else None,
    )
    message = SimpleNamespace(
        content=None,
        tool_calls=[
            SimpleNamespace(
                id="c",
                function=SimpleNamespace(name="mcp_get_project", arguments='{"id":5}'),
            )
        ],
    )
    completion = AsyncMock(
        return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=message)],
            usage=SimpleNamespace(total_tokens=32),
        )
    )
    monkeypatch.setitem(
        sys.modules,
        "litellm",
        SimpleNamespace(acompletion=completion, completion_cost=lambda **kw: 0.01),
    )
    reply = asyncio.run(Model(config, "test-key").complete([], []))
    opts = completion.await_args.kwargs
    assert (
        opts["model"]
        == ("openai" if provider == "custom" else provider) + "/" + config.model
    )
    assert opts.get("api_base") == config.api_base and opts["api_key"] == "test-key"
    assert reply.calls[0]["function"]["name"] == "mcp_get_project"
    assert reply.tokens == 32 and reply.cost == 0.01


def test_settings_and_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    save_config(
        Config(provider="custom", model="local", api_base="http://127.0.0.1:9000/v1")
    )
    monkeypatch.setenv("FLAGPILOT_MODEL", "override")
    monkeypatch.setenv("FLAGPILOT_FLAGSMITH_API_URL", "http://localhost:8000/api/v1")
    monkeypatch.setenv("FLAGPILOT_FLAGSMITH_MCP_URL", "http://localhost:8002/mcp")
    assert load_config().model_id == "openai/override"
    assert load_config().flagsmith_api_url == "http://localhost:8000/api/v1"
    assert load_config().flagsmith_mcp_url == "http://localhost:8002/mcp"
    assert config_path().stat().st_mode & 0o077 == 0
    assert "customer-secret" not in config_path().read_text()
    with pytest.raises(ValidationError):
        Config(
            provider="custom",
            model="x",
            api_base="https://user:customer-secret@outside.org",
        )
    with pytest.raises(ValidationError):
        Config(provider="openai", model="x", flagsmith_api_url="http://example.org")
    assert model_account(load_config()).endswith("http://127.0.0.1:9000/v1")


def test_key_resolution(monkeypatch):
    monkeypatch.setattr(keyring, "get_password", lambda *args: "from-keyring")
    monkeypatch.setenv("TEST_FLAGPILOT_KEY", "from-env")
    assert resolve_key("x", ["TEST_FLAGPILOT_KEY"], "", prompt=False) == "from-env"
    monkeypatch.delenv("TEST_FLAGPILOT_KEY")
    assert resolve_key("x", ["TEST_FLAGPILOT_KEY"], "", prompt=False) == "from-keyring"
    monkeypatch.setenv("FLAGSMITH_API_URL", "https://self.example.com")
    assert "FLAGSMITH_API_KEY" not in organisation_env()


def test_credential_boundaries():
    r = Redactor("some-opaque-secret")
    payload = {
        "rows": [
            json.dumps({"api_key": "opaque", "description": "Bearer abc123"}),
            "Authorization: Api-Key ser.234567",
            "password=abc123",
            "some-opaque-secret",
        ]
    }
    output = str(r.data(payload))
    assert all(x not in output for x in ("opaque", "abc123", "234567"))
    schema = {"properties": {"environment_api_key": {"type": "string"}}}
    assert r.data(schema, schema=True) == schema


def test_typer_commands(monkeypatch, tmp_path):
    runner = CliRunner()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    result = runner.invoke(app, ["init"], input="gemini\nconfigured-model\n\n\n")
    assert result.exit_code == 0, result.output
    assert "configured-model" in runner.invoke(app, ["config"]).output
    monkeypatch.setenv("FLAGPILOT_LLM_API_KEY", "fake-credential")
    monkeypatch.setenv("PATH", str(tmp_path))
    result = runner.invoke(app, ["chat", "--tools", "cli"])
    assert result.exit_code == 1 and "missing from PATH" in result.output
    assert "fake-credential" not in result.output
    assert runner.invoke(app, ["chat", "--tools", "shell"]).exit_code == 2


def test_chat_session_commands(monkeypatch, tmp_path):
    import importlib

    ui = importlib.import_module("flagpilot.ui.chat")
    from flagpilot.tools.cli_tools import TOOLS

    class LocalCLI:
        def __init__(self, timeout, *, api_url):
            assert api_url == "https://api.flagsmith.com"

        async def list_tools(self):
            return TOOLS

    class ChatAgent:
        def __init__(self, model, registry, config):
            self.history = []

        async def ask(self, message):
            self.history.append(message)
            return f"Turn {len(self.history)}"

    monkeypatch.setattr("flagpilot.tools.cli_tools.CLIProvider", LocalCLI)
    monkeypatch.setitem(
        sys.modules, "flagpilot.agent.graph", SimpleNamespace(Agent=ChatAgent)
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("FLAGPILOT_PROVIDER", "openai")
    monkeypatch.setenv("FLAGPILOT_MODEL", "model-from-user")
    monkeypatch.setenv("FLAGPILOT_LLM_API_KEY", "testkey")
    result = CliRunner().invoke(
        app,
        ["chat", "--tools", ui.Mode.cli.value],
        input="/help\n/tools\none\ntwo\n/clear\nagain\n/exit\n",
    )
    assert result.exit_code == 0, result.output
    assert all(
        x in result.output
        for x in ("model-from-user", "cli_get_help", "Conversation cleared", "Turn 2")
    )
    assert result.output.count("Turn 1") == 2


def test_credentials_are_bound_to_key_based_drivers():
    with pytest.raises(ValidationError):
        Config(provider="flagsmith", model="bad-route")
    assert "ZXhhbXBsZQ==" not in Redactor().text("Authorization: Basic ZXhhbXBsZQ==")


def test_named_compatible_provider_has_isolated_credentials():
    from flagpilot.auth import model_env

    profile = Config(
        provider="inhouse", model="user-model", api_base="https://models.example/v1"
    )
    assert profile.model_id == "openai/user-model"
    assert model_env(profile) == ("FLAGPILOT_LLM_API_KEY", "CUSTOM_API_KEY")
