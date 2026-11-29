"""Scoped, structured reads through the existing provider registry."""

import json
from dataclasses import dataclass

from flagpilot.tools.base import Blocked, Unavailable
from flagpilot.workflows.models import Target


@dataclass(frozen=True)
class Call:
    name: str
    args: dict


def unwrap(data):
    # MCP text blocks and structured content use different envelopes.
    if isinstance(data, list) and len(data) == 1 and isinstance(data[0], str):
        data = json.loads(data[0])
    if (
        isinstance(data, list)
        and len(data) == 1
        and (
            isinstance(data[0], list)
            or isinstance(data[0], dict)
            and "results" in data[0]
        )
    ):
        data = data[0]
    while isinstance(data, dict) and "id" not in data and "results" not in data:
        key = next(
            (
                k
                for k in ("result", "data", "items")
                if k in data
                and isinstance(data[k], (list, dict))
                and "next" not in data
            ),
            None,
        )
        if key is None:
            break
        data = data[key]
    return data


def owner(row, field, expected):
    ident = row.get(field)
    if isinstance(ident, dict):
        ident = ident.get("id")
    if ident is not None and ident != expected:
        raise Blocked(f"The provider returned a resource outside the selected {field}.")


def matches(row, name):
    return (
        name is None
        or str(row.get("name", "")).casefold() == name.casefold()
        or str(row.get("id")) == name
    )


def single(rows, label):
    if len(rows) != 1:
        raise Blocked(
            f"Expected one matching {label}, found {len(rows)}. Supply a unique scope."
        )
    return rows[0]


LISTS = {
    "organisations": ("organisation list", "list_organizations"),
    "projects": ("project list", "list_projects_in_organization"),
    "environments": ("environment list", "list_project_environments"),
    "features": ("feature list", "list_project_features"),
    "segments": ("segment list", "list_project_segments"),
}


class Resources:
    def __init__(self, registry, provider):
        self.registry = registry
        self.provider = provider
        self.env_ref = None
        self.versioned = False
        self.change_request_required = False

    def call(self, path, args, mcp, params):
        if self.provider == "cli":
            return Call("cli_execute", {"path": path.split(), "args": args})
        return Call("mcp_" + mcp, params)

    async def read(self, call):
        result = await self.registry.execute_tool(call.name, call.args, read_only=True)
        if not result.success:
            raise Unavailable(result.content)
        try:
            return unwrap(result.data)
        except (ValueError, TypeError):
            raise Blocked("Incomplete or unrecognised JSON readback.") from None

    async def rows(self, call):
        args = dict(call.args)
        rows = []
        seen_ids = set()
        for page in range(1, 101):
            data = await self.read(Call(call.name, args))
            batch = data.get("results") if isinstance(data, dict) else data
            if not isinstance(batch, list) or not all(
                isinstance(r, dict) for r in batch
            ):
                raise Blocked("Expected a complete resource list.")
            for row in batch:
                if "id" in row:
                    if row["id"] in seen_ids:
                        raise Blocked("Duplicate resource IDs in listing.")
                    seen_ids.add(row["id"])
            rows.extend(batch)
            if not isinstance(data, dict) or not data.get("next"):
                if isinstance(data, dict) and data.get("count", len(rows)) != len(rows):
                    raise Blocked("Incomplete resource listing.")
                return rows
            schema = self.registry.tools[call.name].schema
            if "page" not in schema.get("properties", {}):
                break
            args["page"] = page + 1
        raise Blocked("The provider cannot read the complete resource list.")

    def list_call(self, kind, org=None, project=None, *, archived=False):
        path, name = LISTS[kind]
        args = []
        params = {}
        if org is not None:
            args += ["--organisation", str(org)]
        if project is not None:
            args += ["--project", str(project)]
        if kind == "projects":
            params = {"id": org}
        if kind == "environments":
            params = {"id": project}
        if kind in {"features", "segments"}:
            params = {"project_pk": project}
        if archived:
            args += ["--include-archived"]
            params["is_archived"] = True
        return self.call(path, args, name, params)

    async def targets(self, request, *, all_environments=False):
        found = []
        orgs = await self.rows(self.list_call("organisations"))
        for org in (r for r in orgs if matches(r, request.organisation)):
            projects = await self.rows(self.list_call("projects", org["id"]))
            for project in (r for r in projects if matches(r, request.project)):
                owner(project, "organisation", org["id"])
                target = Target(
                    organisation=org["id"],
                    organisation_name=org["name"],
                    project=project["id"],
                    project_name=project["name"],
                )
                if not request.environment and not all_environments:
                    found.append((target, {}))
                    continue
                environments = await self.rows(
                    self.list_call("environments", org["id"], project["id"])
                )
                for env in (r for r in environments if matches(r, request.environment)):
                    owner(env, "project", project["id"])
                    found.append(
                        (
                            target.model_copy(
                                update={
                                    "environment": env["id"],
                                    "environment_name": env["name"],
                                }
                            ),
                            env,
                        )
                    )
        return found

    async def resolve(self, request):
        target, env = single(await self.targets(request), "resource scope")
        self.env_ref = env.get("api_key")
        self.change_request_required = bool(env.get("minimum_change_request_approvals"))
        self.versioned = env.get("use_v2_feature_versioning") is True
        if request.segment or request.action == "experiment":
            segments = await self.rows(
                self.list_call("segments", target.organisation, target.project)
            )
            if request.segment:
                seg = single(
                    [r for r in segments if matches(r, request.segment)], "segment"
                )
                owner(seg, "project", target.project)
                target.segment = seg["id"]
        return target

    def selectors(self, target, *, environment=False):
        args = [
            "--organisation",
            str(target.organisation),
            "--project",
            str(target.project),
        ]
        if environment:
            if (
                not self.env_ref
                or self.env_ref not in self.registry.environments[self.provider].by_ref
            ):
                raise Blocked("A discovered environment reference is required.")
            args += ["--environment", self.env_ref]
            if target.segment is not None:
                args += ["--segment", str(target.segment)]
        return args

    async def feature(self, target, name):
        call = self.list_call("features", target.organisation, target.project)
        rows = [r for r in await self.rows(call) if matches(r, name)]
        if not rows:
            archived = await self.rows(
                self.list_call(
                    "features", target.organisation, target.project, archived=True
                )
            )
            if any(matches(r, name) for r in archived):
                raise Blocked("An archived feature already uses this name.")
            return None
        row = single(rows, "feature")
        owner(row, "project", target.project)
        if row.get("is_archived"):
            raise Blocked("The matching feature is archived.")
        return row

    async def state(self, target, feature, *, weights=False):
        if self.provider == "cli":
            args = self.selectors(target, environment=True)
            if target.segment:
                listed = await self.rows(self.call("flag list", args, "", {}))
                if not any(r.get("feature") == feature["name"] for r in listed):
                    return None
            row = await self.read(
                self.call("flag get", [str(feature["id"]), *args], "", {})
            )
            if not isinstance(row, dict) or row.get("feature") != feature["name"]:
                raise Blocked("Environment readback returned a different feature.")
            if target.segment and row.get("segment", {}).get("id") != target.segment:
                raise Blocked("The readback returned a different segment.")
            return row

        params = {
            "environment": target.environment,
            "project_pk": target.project,
            "search": feature["name"],
        }
        if target.segment:
            params["segment"] = target.segment
        rows = await self.rows(Call("mcp_list_project_features", params))
        row = single(
            [r for r in rows if r["id"] == feature["id"]], "environment feature"
        )
        field = (
            "segment_feature_state" if target.segment else "environment_feature_state"
        )
        if field not in row:
            raise Blocked(
                "The provider omitted the requested environment or segment state."
            )
        state = row[field]
        if state is None and target.segment:
            return None
        if (
            not isinstance(state, dict)
            or state.get("environment") != target.environment
        ):
            raise Blocked(
                "Environment state could not be bound to the requested environment."
            )
        if state.get("identity") is not None or (
            target.segment is None and state.get("feature_segment") is not None
        ):
            raise Blocked(
                "The returned state belongs to an override outside the requested target."
            )
        if (
            weights
            and "multivariate_feature_state_values" not in state
            and "mcp_core_list_feature_states" in self.registry.tools
        ):
            states = await self.rows(
                Call(
                    "mcp_core_list_feature_states",
                    {"environment": target.environment, "feature": feature["id"]},
                )
            )
            full = single(
                [s for s in states if s.get("id") == state["id"]], "live feature state"
            )
            owner(full, "environment", target.environment)
            owner(full, "feature", feature["id"])
            return full
        if weights and "multivariate_feature_state_values" not in state:
            args = {"environment_pk": target.environment, "feature_pk": feature["id"]}
            versions = await self.rows(
                Call("mcp_get_environment_feature_versions", args)
            )
            live = single(
                [v for v in versions if v.get("is_live") is True], "live version"
            )
            states = await self.rows(
                Call(
                    "mcp_get_environment_feature_version_states",
                    {**args, "environment_feature_version_pk": live["uuid"]},
                )
            )
            state = single(
                [s for s in states if s["id"] == state["id"]], "live feature state"
            )
            owner(state, "feature", feature["id"])
            owner(state, "environment", target.environment)
        return state
