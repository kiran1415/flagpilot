import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from urllib.parse import urlsplit

import httpx
from jsonschema import Draft202012Validator
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client

from flagpilot.safety.validation import MCP_READ, MCP_WRITE, local_refs_only, validate
from flagpilot.tools.base import Blocked, Operation, Tool, ToolFailure

DEFAULT_ENDPOINT = "https://mcp.flagsmith.com/mcp"


CORE_STATES = Tool(
    "mcp_core_list_feature_states",
    "Read live environment feature states from the paired Flagsmith Core API.",
    {
        "type": "object",
        "additionalProperties": False,
        "required": ["environment"],
        "properties": {
            k: {"type": "integer", "minimum": 1}
            for k in ("environment", "feature", "page")
        },
    },
)


def state_endpoint(api_url, mcp_url):
    if not api_url:
        return None
    core, mcp = urlsplit(api_url), urlsplit(mcp_url)
    cloud = api_url == "https://api.flagsmith.com" and mcp_url == DEFAULT_ENDPOINT
    if not cloud and (core.scheme, core.netloc) != (mcp.scheme, mcp.netloc):
        return None
    base = api_url.rstrip("/")
    if not base.endswith("/api/v1"):
        base += "/api/v1"
    return base + "/features/featurestates/"


@asynccontextmanager
async def connect(key, timeout, endpoint=DEFAULT_ENDPOINT, *, api_url=None):
    # Keep enter/exit of both SDK contexts on the same task (AnyIO cancel scopes).
    async with httpx.AsyncClient(
        headers={"Authorization": f"Api-Key {key}"},
        follow_redirects=False,
        timeout=timeout,
    ) as http:
        async with streamable_http_client(endpoint, http_client=http) as (
            reader,
            writer,
            _,
        ):
            async with ClientSession(
                reader, writer, read_timeout_seconds=timedelta(seconds=timeout)
            ) as session:
                async with asyncio.timeout(timeout):
                    await session.initialize()
                yield MCPProvider(
                    session,
                    timeout,
                    http=http,
                    core_states=state_endpoint(api_url, endpoint),
                )


class MCPProvider:
    def __init__(self, session, timeout, *, http=None, core_states=None):
        self.http = http
        self.core_states = core_states
        self.session = session
        self.timeout = timeout
        self.catalog = {}

    async def list_tools(self):
        catalog = {}
        cursor = None
        seen = set()
        async with asyncio.timeout(self.timeout):
            while True:
                params = types.PaginatedRequestParams(cursor=cursor) if cursor else None
                page = await self.session.list_tools(params=params)
                for item in page.tools:
                    if item.name not in MCP_READ | MCP_WRITE:
                        continue
                    schema = dict(item.inputSchema)
                    if schema.get("type") != "object" or not local_refs_only(schema):
                        continue
                    Draft202012Validator.check_schema(schema)
                    name = "mcp_" + item.name
                    if name in catalog:
                        raise ToolFailure("Duplicate tool in MCP catalog.")
                    schema.setdefault("additionalProperties", False)
                    catalog[name] = Tool(name, item.description or item.name, schema)
                cursor = page.nextCursor
                if not cursor:
                    break
                if cursor in seen or len(seen) >= 100:
                    raise ToolFailure("Invalid MCP discovery pagination.")
                seen.add(cursor)
        if not catalog:
            raise ToolFailure("MCP advertised no reviewed tools.")
        if self.core_states and "mcp_update_environment_feature_state" in catalog:
            catalog[CORE_STATES.name] = CORE_STATES
        self.catalog = catalog
        return list(catalog.values())

    async def inspect(self, name, arguments):
        tool = self.catalog.get(name)
        if tool is None:
            raise Blocked("Unregistered MCP tool.")
        validate(tool.schema, arguments)
        # Scope comes from the actual transmitted parameters, including OpenAPI
        # path/query wrappers. Never take a model-written summary as authority.
        scope = {}
        for section in (
            arguments,
            arguments.get("path", {}),
            arguments.get("path_params", {}),
        ):
            if not isinstance(section, dict):
                continue
            for key, value in section.items():
                for role, aliases in {
                    "organisation": ("organisation", "organization"),
                    "project": ("project",),
                    "environment": ("environment",),
                }.items():
                    if key in {
                        a + suffix
                        for a in aliases
                        for suffix in ("", "_id", "_pk", "_api_key", "_key")
                    }:
                        if role in scope and scope[role] != value:
                            raise Blocked(
                                "Conflicting scope selectors in the operation."
                            )
                        scope[role] = value
        return Operation(name, name[4:] in MCP_WRITE, arguments, scope)

    async def execute_tool(self, name, arguments):
        await self.inspect(name, arguments)
        if name == CORE_STATES.name:
            # URL and credentials are fixed when opening the MCP session.
            # A capability probe needs one row. Feature reads paginate the matching states.
            response = await self.http.get(
                self.core_states,
                params={**arguments, "page_size": 25 if "feature" in arguments else 1},
            )
            response.raise_for_status()
            return response.json()
        async with asyncio.timeout(self.timeout):
            result = await self.session.call_tool(name[4:], arguments)
        if result.isError:
            raise ToolFailure(
                "Flagsmith MCP reported a tool error. Check permissions and arguments."
            )
        if result.structuredContent is not None:
            return result.structuredContent
        return [part.text for part in result.content if part.type == "text"]
