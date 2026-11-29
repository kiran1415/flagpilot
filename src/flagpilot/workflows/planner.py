"""Compile user intent into scoped, verifiable operations. Provider data never defines steps."""

import json
from dataclasses import dataclass, field

from flagpilot.auth import MASK
from flagpilot.tools.base import Blocked, Unavailable
from flagpilot.workflows.models import Plan, Step
from flagpilot.workflows.resources import Call, Resources


@dataclass
class Snapshot:
    view: dict
    feature_id: int | None = None
    state_id: int | None = None
    options: dict[str, int] = field(default_factory=dict)
    version_fields: dict = field(default_factory=dict)
    weight_ids: dict[int, int] = field(default_factory=dict)


def allocation(request):
    arms = {v.name: float(v.percentage) for v in request.variants}
    default = next(
        (name for name in arms if name.lower() == "control"), next(iter(arms), None)
    )
    return default, {k: v for k, v in arms.items() if k != default}


def variants(row):
    entries = row.get("variants", row.get("multivariate_options", []))
    options, weights = {}, {}
    for option in entries:
        label = option.get("value", option.get("string_value"))
        if (
            not isinstance(label, str)
            or label in options
            or type(option.get("id")) is not int
        ):
            raise Blocked("Existing variants are incompatible or ambiguous.")
        options[label] = option["id"]
        weight = option.get("weight", option.get("default_percentage_allocation"))
        if type(weight) not in (float, int) or not 0 <= weight <= 100:
            raise Blocked("A variant weight could not be verified.")
        weights[label] = weight
    if len(set(options.values())) != len(options):
        raise Blocked("Duplicate option IDs in readback.")
    return options, weights


async def observe(api, target, request, operation):
    feature = await api.feature(target, request.feature)
    if feature is None:
        return Snapshot({"exists": False})
    fid = feature["id"]
    experiment = request.action == "experiment"
    options, weights = variants(feature) if experiment else ({}, {})
    if operation in {"create", "delete", "inspect", "add_variant"}:
        view = {"exists": True, "name": feature["name"]}
        if operation in {"create", "inspect", "add_variant"}:
            view["enabled"] = feature.get("enabled", feature.get("default_enabled"))
            if experiment:
                view.update(
                    value=feature.get("default_value", feature.get("initial_value")),
                    weights=weights,
                )
        return Snapshot(view, fid, options=options)
    preserve = api.provider == "mcp" and api.versioned and not experiment
    row = await api.state(
        target,
        feature,
        weights=experiment or bool(preserve and feature.get("multivariate_options")),
    )
    if row is None:
        return Snapshot({"exists": False}, fid, options=options)
    if type(row.get("enabled")) is not bool:
        raise Blocked("Environment readback omitted the enabled state.")
    view = {"exists": True, "enabled": row["enabled"]}
    if experiment:
        value = row.get("value", row.get("feature_state_value"))
        if isinstance(value, dict):
            value = value.get("string_value")
        if api.provider == "cli":
            state_options, weights = variants(row)
            if options != state_options:
                raise Blocked("Environment and project option identities disagree.")
        else:
            entries = row.get("multivariate_feature_state_values")
            if not isinstance(entries, list):
                raise Blocked("The environment read cannot verify variant weights.")
            names = {i: n for n, i in options.items()}
            weights = {}
            for item in entries:
                ident = item.get("multivariate_feature_option")
                if ident not in names or names[ident] in weights:
                    raise Blocked("Unexpected option identity in environment weights.")
                weights[names[ident]] = item["percentage_allocation"]
            if weights.keys() != options.keys():
                raise Blocked("Environment readback omitted option weights.")
        view.update(value=value, weights=weights)
    entries = row.get("multivariate_feature_state_values", [])
    weight_ids = {
        e["multivariate_feature_option"]: e["id"]
        for e in entries
        if type(e.get("id")) is int
    }
    fields = {}
    if preserve:
        value = row["feature_state_value"]
        if isinstance(value, dict):
            kind = value.get("type")
            key = {
                "unicode": "string_value",
                "int": "integer_value",
                "bool": "boolean_value",
            }.get(kind)
            if key is None or key not in value:
                raise Blocked("Cannot preserve an unrecognised versioned flag value.")
            value = value[key]
        if (
            type(value) not in (str, int, bool, type(None))
            or isinstance(value, str)
            and MASK in value
        ):
            raise Blocked("Cannot preserve the current value for this versioned flag.")
        kind, key = {
            str: ("unicode", "string_value"),
            int: ("int", "integer_value"),
            bool: ("bool", "boolean_value"),
            type(None): ("unicode", "string_value"),
        }[type(value)]
        fields["feature_state_value"] = {"type": kind, key: value}
        fields["multivariate_feature_state_values"] = [
            {k: e[k] for k in ("multivariate_feature_option", "percentage_allocation")}
            for e in entries
        ]
    return Snapshot(view, fid, row.get("id"), options, fields, weight_ids)


def mutation(api, plan, step, snap):
    target, req = step.target or plan.target, step.subject or plan.request
    scope = api.selectors(target)
    project = {"project_pk": target.project}
    default, weights = allocation(req)
    if step.operation == "create":
        args = [req.feature, *scope]
        params = {**project, "name": req.feature, "default_enabled": False}
        if weights:
            args += [
                "--value",
                default,
                "--variants",
                json.dumps([{"value": n, "weight": 0} for n in weights]),
            ]
            params.update(
                initial_value=default,
                multivariate_options=[
                    {
                        "type": "unicode",
                        "string_value": n,
                        "default_percentage_allocation": 0,
                    }
                    for n in weights
                ],
            )
        return api.call("feature create", args, "create_feature", params)
    if step.operation == "add_variant":
        return api.call(
            "feature variant add",
            [
                str(snap.feature_id),
                *scope,
                "--value",
                step.variant,
                "--type",
                "string",
                "--weight",
                "0",
            ],
            "create_feature_multivariate_option",
            {
                **project,
                "feature_pk": snap.feature_id,
                "feature": snap.feature_id,
                "type": "unicode",
                "string_value": step.variant,
                "default_percentage_allocation": 0,
            },
        )
    if step.operation == "delete":
        return api.call(
            "feature delete",
            [str(snap.feature_id), *scope],
            "delete_feature",
            {**project, "id": snap.feature_id},
        )
    enabled = step.expected["enabled"]
    args = [str(snap.feature_id), *api.selectors(target, environment=True)]
    if api.provider == "cli":
        if step.operation != "configure":
            return api.call("flag " + step.operation, args, "", {})
        args += ["--enable", "--type", "string", "--value", default]
        for name, percentage in weights.items():
            args += ["--weight", f"{snap.options[name]}={percentage}"]
        return Call("cli_execute", {"path": ["flag", "update"], "args": args})
    params = {"feature": snap.feature_id, "enabled": enabled}
    if weights:
        params.update(
            feature_state_value=default,
            multivariate_feature_state_values=[
                {
                    "multivariate_feature_option": snap.options[n],
                    "percentage_allocation": w,
                }
                for n, w in weights.items()
            ],
        )
    if api.versioned:
        if weights:
            params["feature_state_value"] = {"type": "unicode", "string_value": default}
        else:
            params.update(snap.version_fields)
        # The version API identifies the copied override by segment, including on updates.
        if target.segment is not None:
            params["feature_segment"] = {"segment": target.segment}
        if snap.state_id is not None:
            params["id"] = snap.state_id
            changes = {"feature_states_to_update": [params]}
        elif target.segment is not None:
            changes = {"feature_states_to_create": [params]}
        else:
            raise Blocked("No identified environment state to update.")
        return Call(
            "mcp_create_environment_feature_version",
            {
                "environment_pk": target.environment,
                "feature_pk": snap.feature_id,
                "publish_immediately": True,
                **changes,
            },
        )
    for entry in params.get("multivariate_feature_state_values", []):
        if ident := snap.weight_ids.get(entry["multivariate_feature_option"]):
            entry["id"] = ident
    if snap.state_id is None and target.segment and weights:
        return Call(
            "mcp_create_segment_override",
            {
                **params,
                "feature_pk": snap.feature_id,
                "environment_api_key": api.env_ref,
                "feature_segment": {"segment": target.segment},
                "feature_state_value": {"type": "unicode", "string_value": default},
            },
        )
    if snap.state_id is None:
        raise Blocked("No identified environment state to update.")
    return Call(
        "mcp_update_environment_feature_state",
        {"environment_api_key": api.env_ref, "id__path": snap.state_id, **params},
    )


async def build(api: Resources, request, objective, deployment, *, after_create=False):
    target = await api.resolve(request)
    if api.change_request_required and request.action != "inspect":
        raise Blocked(
            "This environment requires a Flagsmith change request before publication."
        )
    default, weights = allocation(request)
    experiment = request.action == "experiment"
    initial = await observe(api, target, request, "create")
    exists = initial.feature_id is not None
    steps = []
    if request.action == "create" and exists:
        raise Blocked("A feature already uses this name.")
    if (
        request.action in {"enable", "disable", "delete"}
        and not exists
        and not after_create
    ):
        raise Blocked("The requested feature does not exist.")
    if request.action == "create" or (experiment and not exists):
        expected = {"exists": True, "name": request.feature, "enabled": False}
        if experiment:
            expected.update(value=default, weights=dict.fromkeys(weights, 0))
        steps.append(
            Step(
                id="feature",
                operation="create",
                kind="write",
                original=initial.view,
                expected=expected,
            )
        )
    if experiment and exists:
        if (
            initial.options.keys() - weights.keys()
            or initial.view["name"] != request.feature
        ):
            raise Blocked(
                "Naming conflict. Existing feature has incompatible variants or casing."
            )
        missing = weights.keys() - initial.options.keys()
        if missing and not request.reuse_existing:
            raise Blocked(
                "Naming conflict. Explicitly request reuse of the existing flag to add zero-weight variants."
            )
        previous = initial.view
        for name in sorted(missing):
            expected = {**previous, "weights": {**previous["weights"], name: 0}}
            steps.append(
                Step(
                    id=f"variant-{len(steps) + 1}",
                    operation="add_variant",
                    kind="write",
                    variant=name,
                    depends_on=[steps[-1].id] if steps else [],
                    original=previous,
                    expected=expected,
                )
            )
            previous = expected
    if request.action == "inspect":
        steps.append(
            Step(
                id="inspect",
                operation="inspect",
                kind="read-only",
                original=initial.view,
                expected=initial.view,
            )
        )
    if request.action == "delete":
        steps.append(
            Step(
                id="delete",
                operation="delete",
                kind="destructive",
                original={"exists": True, "name": initial.view["name"]},
                expected={"exists": False},
            )
        )
    if experiment or request.action in {"enable", "disable"}:
        operation = "configure" if experiment else request.action
        expected = {"exists": True, "enabled": request.action != "disable"}
        if experiment:
            expected.update(value=default, weights=weights)
        state = await observe(api, target, request, operation) if exists else None
        predicted = None
        if steps or after_create:
            if state:
                predicted = dict(state.view)
                if predicted.get("exists") and experiment:
                    predicted["weights"] = {
                        **dict.fromkeys(weights, 0),
                        **state.view["weights"],
                    }
            elif target.segment:
                predicted = {"exists": False}
            else:
                predicted = {"exists": True, "enabled": False}
                if experiment:
                    predicted.update(value=default, weights=dict.fromkeys(weights, 0))
        steps.append(
            Step(
                id="environment",
                operation=operation,
                kind="write",
                predicted_before=predicted,
                depends_on=[s.id for s in steps],
                original=state.view if state and not steps else None,
                expected=expected,
            )
        )
    plan = Plan(
        objective=objective,
        request=request,
        provider=api.provider,
        target=target,
        deployment=deployment,
        steps=steps,
        status="validating",
    )
    for step in plan.steps:
        # Validate even late-bound calls against installed help/catalog before the first write.
        if step.kind == "read-only":
            continue
        state_id = (
            None
            if target.segment and (not exists or (state and state.state_id is None))
            else 1
        )
        template = Snapshot(
            {},
            initial.feature_id or 1,
            state_id,
            {name: initial.options.get(name, i) for i, name in enumerate(weights, 1)},
        )
        if api.versioned and step.operation in {"enable", "disable"}:
            template.version_fields = {
                "feature_state_value": {"type": "unicode", "string_value": None}
            }
        call = mutation(api, plan, step, template)
        if call.name not in api.registry.tools:
            raise Unavailable(f"{call.name} is unavailable.")
        try:
            op, _ = await api.registry.inspect(call.name, call.args)
        except Blocked as exc:
            if str(exc) in {
                "Command is unavailable or outside the allowlist.",
                "Option is unavailable or outside the allowlist.",
                "Arguments do not match the discovered tool schema.",
            }:
                raise Unavailable(str(exc)) from exc
            raise
        step.tool = op.label
        if step.operation in {"create", "delete", "add_variant"}:
            step.readback = (
                "flagsmith feature list"
                if api.provider == "cli"
                else "mcp_list_project_features"
            )
        elif api.provider == "cli":
            step.readback = "flagsmith flag get"
        elif experiment:
            step.readback = (
                "mcp_list_project_features and paired Core or live-version state read"
                if "mcp_core_list_feature_states" in api.registry.tools
                else "mcp_list_project_features and live environment weights"
            )
        else:
            step.readback = "mcp_list_project_features scoped to environment"
        if not op.write:
            raise Blocked("The proposed change did not resolve to a reviewed write.")
        if (
            step.operation in {"configure", "enable", "disable"}
            and api.provider == "cli"
        ):
            read = api.call(
                "flag get", ["1", *api.selectors(target, environment=True)], "", {}
            )
            await api.registry.inspect(read.name, read.args)
            if target.segment:
                listed = api.call(
                    "flag list", api.selectors(target, environment=True), "", {}
                )
                await api.registry.inspect(listed.name, listed.args)
        if (
            experiment
            and not exists
            and api.provider == "mcp"
            and not api.versioned
            and "mcp_core_list_feature_states" not in api.registry.tools
        ):
            raise Unavailable(
                "This MCP deployment cannot establish environment weight readback before creation. Use the CLI."
            )
    if (
        experiment
        and not exists
        and "mcp_core_list_feature_states" in api.registry.tools
        and api.provider == "mcp"
    ):
        await api.read(
            Call("mcp_core_list_feature_states", {"environment": target.environment})
        )
    elif experiment and not exists and api.provider == "mcp" and api.versioned:
        for name in (
            "get_environment_feature_versions",
            "get_environment_feature_version_states",
        ):
            if "mcp_" + name not in api.registry.tools:
                raise Unavailable("Missing live version readback capability.")
    plan.feature_id = initial.feature_id
    return plan


async def build_batch(api, batch, objective, deployment):
    terminal, steps, identities = {}, [], {}
    created = {}
    first_target = None
    for task in batch.ordered():
        req = task.change
        key = (req.organisation, req.project, req.feature)
        after_create = created.get(key) in task.depends_on and req.action in {
            "enable",
            "disable",
        }
        part = await build(api, req, objective, deployment, after_create=after_create)
        if first_target and (first_target.organisation, first_target.project) != (
            part.target.organisation,
            part.target.project,
        ):
            raise Blocked("Use one project per workflow.")
        first_target = first_target or part.target
        if req.action == "create":
            created[key] = task.id
        if part.feature_id is not None:
            identities[req.feature] = part.feature_id
        for step in part.ordered():
            parents = [task.id + "." + dep for dep in step.depends_on]
            step.depends_on = parents or [terminal[dep] for dep in task.depends_on]
            step.id = task.id + "." + step.id
            step.subject, step.target = req, part.target
            steps.append(step)
        terminal[task.id] = steps[-1].id
    return Plan(
        objective=objective,
        request=batch,
        provider=api.provider,
        deployment=deployment,
        target=first_target,
        steps=steps,
        identities=identities,
        status="validating",
    )
