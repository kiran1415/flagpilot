import getpass
import json
import os
import re
import sys
from urllib.parse import urlsplit

from flagpilot.config import NATIVE, Config


def model_account(config: Config):
    return f"llm/{config.provider}/{config.api_base or 'default'}"


def model_env(config: Config):
    return ("FLAGPILOT_LLM_API_KEY", NATIVE.get(config.provider, "CUSTOM_API_KEY"))


def organisation_account(config):
    if config.flagsmith_mcp_url == "https://mcp.flagsmith.com/mcp":
        return "flagsmith/cloud"
    return "flagsmith/mcp/" + config.flagsmith_mcp_url


def organisation_env(config=None):
    names = ["FLAGPILOT_ORG_API_KEY"]
    # The generic CLI key belongs to the SaaS host. Never forward self-host credentials.
    if urlsplit(
        (config.flagsmith_api_url if config else None)
        or os.getenv("FLAGSMITH_API_URL")
        or "https://api.flagsmith.com"
    ).hostname == "api.flagsmith.com" and (
        config is None or organisation_account(config) == "flagsmith/cloud"
    ):
        names.append("FLAGSMITH_API_KEY")
    return names


def resolve_key(account, names, label, *, prompt=True):
    for name in names:
        if value := os.environ.get(name):
            return value
    import keyring
    from keyring.errors import KeyringError

    try:
        value = keyring.get_password("flagpilot", account)
    except (KeyringError, RuntimeError):
        value = None
    if not value and prompt and sys.stdin.isatty() and sys.stderr.isatty():
        value = getpass.getpass(f"{label} (hidden, Enter to skip): ").strip()
    return value or None


MASK = "[REDACTED]"
SECRET_FIELD = re.compile(
    r"(?:api.?key|token|password|secret|authorization|credential|server.?key|sdk.?key)",
    re.IGNORECASE,
)
TOKEN = re.compile(r"(?:\bser\.|\bsk-|\bgsk_|\bAIza|\bsk_ant_)[\w.\-]{5,}")
ASSIGNMENT = re.compile(
    r"""(?ix)(\b(?:[\w-]*(?:api[_-]?key|password|secret|token)|authorization)\b["']?\s*[:=]\s*["']?)(?:(?:api-key|bearer|basic|token)\s+)?[^\s,"'\]}]+"""
)
AUTH_SCHEME = re.compile(r"(?i)\b(Bearer|Basic|Api-Key)\s+[\w./+=-]+")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


class Redactor:
    def __init__(self, *secrets):
        values = [v for k, v in os.environ.items() if SECRET_FIELD.search(k)]
        self.values = sorted(
            {s for s in (*values, *secrets) if s}, key=len, reverse=True
        )

    def text(self, value):
        for secret in self.values:
            value = value.replace(secret, MASK)
        value = ASSIGNMENT.sub(lambda m: m[1] + MASK, value)
        value = AUTH_SCHEME.sub(lambda m: m[1] + " " + MASK, value)
        return CONTROL.sub("", TOKEN.sub(MASK, value))

    def data(self, value, *, schema=False):
        if isinstance(value, dict):
            safe = {}
            for k, v in value.items():
                reference = (
                    k in {"api_key", "environment_api_key"}
                    and isinstance(v, str)
                    and re.fullmatch(r"fp-env-(?:cli|mcp)-[1-9]\d*", v)
                )
                safe[self.text(k)] = (
                    MASK
                    if not schema and SECRET_FIELD.search(k) and not reference
                    else self.data(v, schema=schema)
                )
            return safe
        if isinstance(value, list):
            return [self.data(v, schema=schema) for v in value]
        if isinstance(value, str):
            if value.lstrip().startswith(("{", "[")):
                try:
                    decoded = json.loads(value)
                    cleaned = self.data(decoded, schema=schema)
                    if cleaned != decoded:
                        return json.dumps(cleaned, ensure_ascii=False)
                except (ValueError, RecursionError):
                    pass
            return self.text(value)
        return value
