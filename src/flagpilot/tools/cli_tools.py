import asyncio
import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from flagpilot.auth import SECRET_FIELD
from flagpilot.safety.validation import CLI_READ, CLI_WRITE, validate
from flagpilot.tools.base import Blocked, Operation, Tool, ToolFailure

ALLOWED = CLI_READ | CLI_WRITE
# Review flag semantics separately from the command. Inherited URL, file, query,
# authentication and confirmation flags are never accepted from model input.
READ_OPTIONS = {
    "organisation",
    "project",
    "environment",
    "segment",
    "identifier",
    "include-archived",
    "include-feature-specific",
}
WRITE_OPTIONS = READ_OPTIONS | {
    "description",
    "value",
    "type",
    "weight",
    "variants",
    "enabled",
    "enable",
    "disable",
    "archived",
    "name",
}


def allowed_options(path):
    return WRITE_OPTIONS if " ".join(path) in CLI_WRITE else READ_OPTIONS


PATH = {
    "type": "array",
    "maxItems": 4,
    "items": {"type": "string", "pattern": "^[a-z][a-z-]*$"},
}
ARGS = {"type": "array", "maxItems": 40, "items": {"type": "string", "maxLength": 2000}}


def schema(props, required):
    return {
        "type": "object",
        "properties": props,
        "required": required,
        "additionalProperties": False,
    }


TOOLS = [
    Tool(
        "cli_discover_commands",
        "List available reviewed commands or groups under path (empty for root).",
        schema({"path": PATH}, []),
    ),
    Tool(
        "cli_get_help",
        "Inspect the installed CLI usage and enabled long options for a command.",
        schema({"path": PATH}, ["path"]),
    ),
    Tool(
        "cli_execute",
        "Run an exact discovered command path with separate positional and option tokens. "
        "Writes require explicit --organisation and --project, plus --environment for flag state changes.",
        schema({"path": PATH, "args": ARGS}, ["path", "args"]),
    ),
]
BY_NAME = {t.name: t for t in TOOLS}


@dataclass
class Help:
    usage: str
    children: dict
    group: bool
    options: dict  # name -> (requires a value, help line)


def parse_help(output, path):
    section = ""
    children, options = {}, {}
    usage = ""
    group = False
    for line in output.splitlines():
        if line and not line[0].isspace():
            section = line.rstrip(":").lower()
            continue
        if section == "usage" and line.strip().startswith("flagsmith "):
            parts = line.split()
            if parts[1 : 1 + len(path)] == list(path) and not usage:
                usage = line.strip()
        elif section.endswith("commands"):
            if match := re.fullmatch(r"\s+([a-z][a-z0-9-]*)\s+(.+)", line):
                group = True
                name, description = match.groups()
                prefix = " ".join((*path, name))
                if any(p == prefix or p.startswith(prefix + " ") for p in ALLOWED):
                    children[name] = description.strip()
        elif section.endswith(("flags", "options")):
            if match := re.fullmatch(
                r"\s*(?:-\w,\s*)?--([\w-]+)(?: ([\w\[\]-]+))?\s{2,}(.+)", line
            ):
                name, kind, description = match.groups()
                options[name] = (bool(kind), line.strip())
    if not usage:
        raise ToolFailure(
            "Unsupported Flagsmith help format. Install the official v2 CLI."
        )
    return Help(usage, children, group, options)


async def bounded_read(stream):
    chunks = bytearray()
    while chunk := await stream.read(65536):
        chunks.extend(chunk)
        if len(chunks) > 2_000_000:
            raise ToolFailure("CLI output exceeded the size limit.")
    return bytes(chunks)


class CLIProvider:
    def __init__(self, timeout, *, api_url=None, benchmark_key=None):
        binary = shutil.which("flagsmith")
        if not binary:
            raise ToolFailure("Flagsmith executable missing from PATH.")
        self.binary = str(Path(binary).resolve())
        self.timeout = timeout
        self._benchmark_key = benchmark_key
        self.api_url = api_url
        self.cache = {}

    async def _run(self, argv):
        env = {
            k: v
            for k, v in os.environ.items()
            if k.startswith("FLAGSMITH_") or not SECRET_FIELD.search(k)
        }
        env.update(NO_COLOR="1", FLAGSMITH_NO_INPUT="1")
        if self.api_url:
            env["FLAGSMITH_API_URL"] = self.api_url
        if self._benchmark_key:
            # Compare uses one SaaS key for both arms, even in a self-hosted workspace.
            env = {k: v for k, v in env.items() if not k.startswith("FLAGSMITH_")}
            env.update(FLAGSMITH_NO_INPUT="1", FLAGSMITH_API_KEY=self._benchmark_key)
        proc = await asyncio.create_subprocess_exec(
            self.binary,
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            async with asyncio.timeout(self.timeout):
                async with asyncio.TaskGroup() as group:
                    stdout = group.create_task(bounded_read(proc.stdout))
                    group.create_task(bounded_read(proc.stderr))
                code = await proc.wait()
            if code:
                raise ToolFailure(
                    f"Flagsmith CLI exited with status {code}. Check CLI auth, context and arguments."
                )
            return stdout.result().decode(errors="replace")
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                # Drain paused pipes as well as waiting for the killed child.
                await proc.communicate()

    async def _help(self, path):
        if path not in self.cache:
            if path and path[-1] not in (await self._help(path[:-1])).children:
                raise Blocked("Command is unavailable or outside the allowlist.")
            self.cache[path] = parse_help(await self._run([*path, "--help"]), path)
        return self.cache[path]

    async def list_tools(self):
        if not (await self._help(())).children:
            raise ToolFailure("Installed CLI advertises no reviewed commands.")
        return TOOLS

    async def inspect(self, name, arguments):
        if name not in BY_NAME:
            raise Blocked("Unknown CLI tool.")
        validate(BY_NAME[name].schema, arguments)
        path = tuple(arguments.get("path", []))
        help_info = await self._help(path)
        label = " ".join(path)
        if name != "cli_execute":
            return Operation(name, False, arguments, {})
        if label not in ALLOWED or help_info.group or "[command]" in help_info.usage:
            raise Blocked("Only reviewed leaf commands may execute.")
        supplied = iter(arguments["args"])
        positionals, options = [], {}
        for item in supplied:
            if item.startswith("--"):
                option = item[2:]
                if (
                    option not in allowed_options(path)
                    or option not in help_info.options
                ):
                    raise Blocked("Option is unavailable or outside the allowlist.")
                if option in options and option != "weight":
                    raise Blocked("Duplicate option.")
                value = next(supplied, None) if help_info.options[option][0] else True
                if value is not True and not safe_value(value):
                    raise Blocked("Invalid or missing option value.")
                if option == "variants":
                    if (
                        label != "feature create"
                        or not isinstance(value, str)
                        or not value.startswith("[")
                    ):
                        raise Blocked("Variants must be an inline JSON array.")
                    try:
                        variants = json.loads(value)
                        if (
                            not isinstance(variants, list)
                            or not all(
                                isinstance(v, dict)
                                and set(v) == {"value", "weight"}
                                and isinstance(v["value"], str)
                                and type(v["weight"]) in (float, int)
                                and 0 <= v["weight"] <= 100
                                for v in variants
                            )
                            or sum(v["weight"] for v in variants) > 100
                        ):
                            raise ValueError
                    except ValueError:
                        raise Blocked("Invalid inline variant allocation.") from None
                options[option] = value
            elif safe_value(item):
                positionals.append(item)
            else:
                raise Blocked("Invalid positional argument.")
        suffix = help_info.usage.split()[1 + len(path) :]
        positional_spec = [s for s in suffix if s not in {"[flags]", "[options]"}]
        if any(not re.fullmatch(r"<[\w|-]+>|\[[\w|-]+\]", s) for s in positional_spec):
            raise Blocked("Unrecognised CLI usage.")
        if (
            not sum(s.startswith("<") for s in positional_spec)
            <= len(positionals)
            <= len(positional_spec)
        ):
            raise Blocked("Wrong positional argument count. Consult cli_get_help.")
        write = label in CLI_WRITE
        scope = {
            k: options[k]
            for k in ("organisation", "project", "environment")
            if k in options
        }
        if write:
            required = {"organisation", "project"}
            if path[0] == "flag":
                required.add("environment")
            if required - scope.keys():
                raise Blocked(
                    "Supply explicit write scope flags: " + ", ".join(sorted(required))
                )
        if write and path[0] == "feature":
            scope["environment"] = "Project-wide"
        return Operation("flagsmith " + label, write, arguments, scope)

    async def execute_tool(self, name, arguments):
        op = await self.inspect(name, arguments)
        path = tuple(arguments.get("path", []))
        info = self.cache[path]
        if name == "cli_discover_commands":
            return info.children
        if name == "cli_get_help":
            return {
                "usage": info.usage,
                "commands": info.children,
                "options": [
                    desc
                    for k, (_, desc) in info.options.items()
                    if k in allowed_options(path)
                ],
            }
        argv = [*path, *arguments["args"]]
        if self._benchmark_key:
            if op.write or " ".join(path) not in {
                "organisation list",
                "organization list",
                "project list",
                "environment list",
                "feature list",
            }:
                raise Blocked(
                    "Only reviewed resource listings are available for benchmarking."
                )
            if not {"api-url", "json"}.issubset(info.options):
                raise Blocked("Benchmark needs explicit SaaS host and JSON options.")
            argv.extend(["--api-url", "https://api.flagsmith.com"])
        if "json" in info.options:
            argv.append("--json")
        if op.write and "yes" in info.options:
            argv.append("--yes")
        result = await self._run(argv)
        try:
            return json.loads(result)
        except ValueError:
            return result


def safe_value(value):
    return (
        isinstance(value, str)
        and bool(value)
        and not value.startswith(("-", "@"))
        and value.isprintable()
    )
