"""Keep environment lookup keys out of model messages while preserving targeting."""

import json

from flagpilot.tools.base import Blocked


class Environments:
    def __init__(self, provider):
        self.provider = provider
        self.by_ref = {}
        self.by_key = {}
        self.labels = {}

    def observe(self, value, *, cli_config=False):
        if isinstance(value, list):
            return [self.observe(v) for v in value]
        if isinstance(value, str):
            try:
                decoded = json.loads(value)
            except ValueError:
                return value
            if isinstance(decoded, (list, dict)):
                return self.observe(decoded)
        if not isinstance(value, dict):
            return value
        row = dict(value)
        # Called exclusively for reviewed environment list/config reads. Only the
        # public client-side environment identifier may become a usable reference.
        if cli_config and isinstance(row.get("environment"), dict):
            env = dict(row["environment"])
            if isinstance(env.get("value"), str):
                env["value"] = self._ref(
                    env["value"], env.get("name"), row.get("project")
                )
            row["environment"] = env
        if isinstance(row.get("api_key"), str) and "name" in row and "id" in row:
            row["api_key"] = self._ref(row["api_key"], row["name"], row.get("project"))
        return {
            k: self.observe(v) if isinstance(v, (dict, list)) else v
            for k, v in row.items()
        }

    def _ref(self, key, name, project):
        if key not in self.by_key:
            ref = f"fp-env-{self.provider}-{len(self.by_key) + 1}"
            self.by_key[key] = ref
            self.by_ref[ref] = key
        ref = self.by_key[key]
        self.labels[ref] = {
            "environment": f"{name} ({ref})" if name else ref,
            "project": project,
        }
        return ref

    def resolve(self, name, args):
        def key(value):
            if isinstance(value, str) and value.startswith("fp-env-"):
                if value not in self.by_ref:
                    raise Blocked(
                        "Unknown environment reference. List environments first."
                    )
                return self.by_ref[value]
            return value

        if name == "cli_execute":
            argv = args.get("args")
            if isinstance(argv, list):
                return {
                    **args,
                    "args": [
                        key(v) if i and argv[i - 1] == "--environment" else v
                        for i, v in enumerate(argv)
                    ],
                }
        if name.startswith("mcp_"):
            result = dict(args)
            if "environment_api_key" in result:
                result["environment_api_key"] = key(result["environment_api_key"])
            for wrapper in ("path", "path_params"):
                section = result.get(wrapper)
                if isinstance(section, dict) and "environment_api_key" in section:
                    result[wrapper] = {
                        **section,
                        "environment_api_key": key(section["environment_api_key"]),
                    }
            return result
        return args


def resource_rows(value):
    """Unwrap paginated API data and MCP text content without guessing at nested resources."""
    if isinstance(value, str):
        try:
            yield from resource_rows(json.loads(value))
        except ValueError:
            pass
    elif isinstance(value, list):
        for item in value:
            yield from resource_rows(item)
    elif isinstance(value, dict):
        if "id" in value:
            yield value
        else:
            for key in ("results", "data", "result", "items"):
                if key in value:
                    yield from resource_rows(value[key])
                    break


class Scope:
    def __init__(self):
        self.organisations = {}
        self.parents = {}
        self.env_projects = {}

    def observe(self, name, args, result):
        for row in resource_rows(result):
            ident = str(row["id"])
            if name == "mcp_list_organizations":
                self.organisations[ident] = row.get("name", ident)
            elif name in {"mcp_get_project", "mcp_list_projects_in_organization"}:
                owner = row.get("organisation", row.get("organization"))
                if isinstance(owner, dict):
                    owner = owner.get("id")
                if owner is None and name == "mcp_list_projects_in_organization":
                    owner = args.get("id")
                if owner is None:
                    owner = next(
                        (
                            v
                            for k, v in args.items()
                            if k.startswith(("organisation", "organization"))
                        ),
                        None,
                    )
                if isinstance(owner, (int, str)):
                    self.parents[ident] = str(owner)
            elif name in {"mcp_list_environments", "mcp_list_project_environments"}:
                project = row.get("project")
                if isinstance(project, dict):
                    project = project.get("id")
                if project is None and name == "mcp_list_project_environments":
                    project = args.get("id")
                if project is None:
                    project = next(
                        (v for k, v in args.items() if k.startswith("project")), None
                    )
                if isinstance(project, (int, str)):
                    self.env_projects[ident] = project
                    if isinstance(row.get("api_key"), str):
                        self.env_projects[row["api_key"]] = project

    def for_write(self, operation, environments):
        scope = dict(operation.scope)
        env = scope.get("environment")
        project = scope.get("project") or self.env_projects.get(str(env))
        known_project = self.env_projects.get(str(env))
        if known_project is not None and str(known_project) != str(project):
            raise Blocked("Environment belongs to a different project.")
        if scope.get("organisation") and self.parents.get(
            str(project), str(scope["organisation"])
        ) != str(scope["organisation"]):
            raise Blocked("Project belongs to a different organisation.")
        org = scope.get("organisation") or self.parents.get(str(project))
        if env is not None and known_project is None:
            raise Blocked("Discover the target environment before a write.")
        if (
            not project
            or not org
            or str(org) not in self.organisations
            or self.parents.get(str(project)) != str(org)
        ):
            raise Blocked(
                "Resolve the write scope first. Read the organisation, its projects and project environments, "
                "then use a tool addressing that project or environment."
            )
        scope.update(
            project=project,
            organisation=f"{self.organisations.get(str(org), 'ID')} ({org})",
        )
        if env is not None:
            label = environments.labels.get(str(env), {}).get("environment")
            scope["environment"] = label or env
        elif operation.label in {
            "mcp_create_feature",
            "mcp_update_feature",
            "mcp_delete_feature",
            "mcp_create_project_segment",
            "mcp_update_project_segment",
            "mcp_create_feature_multivariate_option",
            "mcp_update_feature_multivariate_option",
            "mcp_delete_feature_multivariate_option",
        }:
            scope["environment"] = "Project-wide"
        else:
            raise Blocked("Choose a write tool with an explicit environment target.")
        return scope
