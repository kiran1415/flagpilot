import json
import os
import re
import tempfile
import tomllib
from importlib.resources import files
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Native API-key drivers plus the configurable OpenAI-compatible adapter.
NATIVE = tomllib.loads(files("flagpilot").joinpath("providers.toml").read_text())[
    "native"
]
PROVIDERS = (*NATIVE, "custom")


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    provider: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    model: str = Field(min_length=1, max_length=200, pattern=r"^[\w.:/@+-]+$")
    api_base: str | None = None
    flagsmith_api_url: str = "https://api.flagsmith.com"
    flagsmith_mcp_url: str = "https://mcp.flagsmith.com/mcp"
    timeout: int = Field(default=40, ge=1, le=300)
    max_iterations: int = Field(default=12, ge=1, le=50)

    @field_validator("api_base")
    @classmethod
    def trusted_base(cls, value):
        if value is None:
            return None
        parsed = urlsplit(value)
        local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or re.search(r"[\s\\]", value)
            or not (parsed.scheme == "https" or (local and parsed.scheme == "http"))
        ):
            raise ValueError(
                "Use an HTTPS endpoint or loopback HTTP without credentials or query"
            )
        return value.rstrip("/")

    @field_validator("flagsmith_api_url", "flagsmith_mcp_url")
    @classmethod
    def flagsmith_url(cls, value):
        parsed = urlsplit(value)
        local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or re.search(r"[\s\\]", value)
            or not (parsed.scheme == "https" or (local and parsed.scheme == "http"))
        ):
            raise ValueError("Use an HTTPS Flagsmith URL or loopback HTTP URL")
        return value.rstrip("/")

    @model_validator(mode="after")
    def custom_endpoint(self):
        if (self.provider not in NATIVE) != bool(self.api_base):
            raise ValueError("Specify api_base for a custom OpenAI-compatible provider")
        return self

    @property
    def model_id(self):
        prefix = "openai" if self.api_base else self.provider
        return f"{prefix}/{self.model}"


def config_path():
    return (
        Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
        / "flagpilot/config.json"
    )


def load_config():
    path = config_path()
    data = json.loads(path.read_text()) if path.exists() else {}
    if not isinstance(data, dict):
        raise ValueError("Expected a configuration object")
    for field in Config.model_fields:
        if value := os.environ.get(f"FLAGPILOT_{field.upper()}"):
            data[field] = value
    return Config.model_validate(data)


def save_config(settings):
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(settings.model_dump_json(indent=2) + "\n")
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)
