"""Route equivalent read operations only within an explicit scope."""

from typing import Literal

from pydantic import Field, model_validator

from flagpilot.tools.base import Blocked
from flagpilot.workflows.models import Record
from flagpilot.workflows.resources import Resources, owner


class Listing(Record):
    operation: Literal["organisations", "projects", "environments", "features"]
    organisation_id: int | None = Field(default=None, gt=0)
    project_id: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def scope(self):
        if (self.operation != "organisations") != (self.organisation_id is not None):
            raise ValueError("Organisation scope does not match the requested listing.")
        if (self.operation in {"environments", "features"}) != (
            self.project_id is not None
        ):
            raise ValueError("Project scope does not match the requested listing.")
        return self


def paired(config):
    return (
        config.flagsmith_api_url == "https://api.flagsmith.com"
        and config.flagsmith_mcp_url == "https://mcp.flagsmith.com/mcp"
    )


async def listing(registry, config, request):
    available = [
        p for p in ("cli", "mcp") if any(t.startswith(p + "_") for t in registry.tools)
    ]
    org, project = request.organisation_id, request.project_id
    ranked = []
    if paired(config) and hasattr(registry, "history_store"):
        ranked = registry.history_store.ranking(
            config.flagsmith_api_url, request.operation, f"{org}/{project}"
        )
    for provider in dict.fromkeys([*ranked, *available]):
        if provider not in available:
            continue
        api = Resources(registry, provider)
        call = api.list_call(request.operation, org, project)
        if call.name not in registry.tools:
            continue
        try:
            await registry.inspect(call.name, call.args)
        except Blocked:
            continue
        if org and org not in {
            r["id"] for r in await api.rows(api.list_call("organisations"))
        }:
            raise Blocked("Organisation unavailable to the selected credential.")
        if project and project not in {
            r["id"] for r in await api.rows(api.list_call("projects", org))
        }:
            raise Blocked("Project unavailable in the requested organisation.")
        rows = await api.rows(call)
        for row in rows:
            if project:
                owner(row, "project", project)
            elif org:
                owner(row, "organisation", org)
        return [{"id": r["id"], "name": r.get("name")} for r in rows]
    raise Blocked("No compatible listing tool in the selected provider mode.")
