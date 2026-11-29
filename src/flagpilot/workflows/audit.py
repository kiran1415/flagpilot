"""Evidence-based cleanup review. All provider calls use read-only registry policy."""

from datetime import date, datetime, timedelta, timezone

from flagpilot.tools.base import Blocked
from flagpilot.workflows.models import Plan, Step
from flagpilot.workflows.resources import Call, Resources, owner, single


def evaluation_summary(rows, days):
    # Missing days are unknown. Zero is evidence only for a fully observed interval.
    today = datetime.now(timezone.utc).date()
    observed = {}
    for row in rows:
        try:
            day = date.fromisoformat(row["day"][:10])
            count = row["count"]
        except (ValueError, KeyError, TypeError):
            return None
        if type(count) is not int or count < 0:
            return None
        if today - timedelta(days=days) < day <= today:
            observed[day] = observed.get(day, 0) + count
    if not observed:
        return None
    return {"days_observed": len(observed), "evaluations": sum(observed.values())}


def recommendation(evidence, days):
    states = list(evidence.values())
    if any((s.get("evaluations") or {}).get("evaluations", 0) > 0 for s in states):
        return "Retain and review rollout. Evaluations were observed."
    if any(
        s.get("lifecycle") in {"stale", "potentially_stale", "archived", "obsolete"}
        for s in states
    ):
        return "Cleanup candidate. Confirm lifecycle status with the feature owner and inspect code references before archiving."
    if states and all(
        s.get("enabled") is False
        and s.get("evaluations") == {"days_observed": days, "evaluations": 0}
        for s in states
    ):
        return "Cleanup candidate. Disabled in every inspected environment with complete zero-evaluation coverage. Request owner review."
    return "Insufficient evidence for cleanup. Review rollout intent and evaluation coverage with the owner."


async def audit(workflows, request, objective, *, saved=None):
    reg = workflows.registry
    provider = (
        saved.provider
        if saved
        else next(
            (
                p
                for p in ("mcp", "cli")
                if ("mcp_list_project_features" if p == "mcp" else "cli_execute")
                in reg.tools
            ),
            None,
        )
    )
    if provider is None:
        raise Blocked("No feature listing tool available for audit.")
    api = Resources(reg, provider)
    target, _ = single(await api.targets(request), "project")
    if saved and saved.target != target:
        raise Blocked("Audit project scope changed.")
    envs = await api.rows(
        api.list_call("environments", target.organisation, target.project)
    )
    features = await api.rows(
        api.list_call("features", target.organisation, target.project)
    )
    steps = []
    for feature in features:
        owner(feature, "project", target.project)
        steps.append(
            Step(
                id=str(feature["id"]),
                operation="inspect",
                kind="read-only",
                expected={"feature": feature["name"], "days": request.days},
            )
        )
    plan = saved or Plan(
        request=request,
        objective=objective,
        target=target,
        provider=provider,
        deployment=workflows.deployment(provider),
        steps=steps,
    )
    plan.steps = steps
    workflows.checkpoint(plan, "executing")
    evidence = {step.id: {} for step in steps}
    for env in envs:
        owner(env, "project", target.project)
        env_target = target.model_copy(
            update={"environment": env["id"], "environment_name": env["name"]}
        )
        api.env_ref = env.get("api_key")
        if provider == "mcp":
            call = Call(
                "mcp_list_project_features",
                {"project_pk": target.project, "environment": env["id"]},
            )
        else:
            call = Call(
                "cli_execute",
                {
                    "path": ["flag", "list"],
                    "args": api.selectors(env_target, environment=True),
                },
            )
        try:
            rows = await api.rows(call)
        except Blocked:
            rows = []
        for feature in features:
            info = {"enabled": None, "lifecycle": None, "evaluations": None}
            rows_for_feature = [
                r
                for r in rows
                if (
                    r.get("id") == feature["id"]
                    if provider == "mcp"
                    else r.get("feature") == feature["name"]
                )
            ]
            if len(rows_for_feature) == 1:
                row = rows_for_feature[0]
                owner(row, "project", target.project)
                state = (
                    (row.get("environment_feature_state") or {})
                    if provider == "mcp"
                    else row
                )
                owner(state, "environment", env["id"])
                info["enabled"] = (
                    state.get("enabled") if type(state.get("enabled")) is bool else None
                )
                info["lifecycle"] = row.get("lifecycle_stage") or feature.get(
                    "lifecycle_stage"
                )
            if provider == "mcp" and "mcp_get_feature_evaluation_data" in reg.tools:
                try:
                    values = await api.rows(
                        Call(
                            "mcp_get_feature_evaluation_data",
                            {
                                "project_pk": target.project,
                                "id": feature["id"],
                                "environment_id": env["id"],
                                "period": request.days,
                            },
                        )
                    )
                    info["evaluations"] = evaluation_summary(values, request.days)
                except Blocked:
                    pass
            label = f"{env['name']} ({env['id']})"
            evidence[str(feature["id"])][label] = info
    for step in steps:
        step.actual = {
            "environments": evidence[step.id],
            "cleanup_plan": recommendation(evidence[step.id], request.days),
        }
        step.status = "completed"
    workflows.checkpoint(plan, "completed")
    return audit_report(plan)


def audit_report(plan):
    lines = [
        f"Audit {plan.id} · {plan.status.upper()} · {plan.target.display()}",
        f"Evaluation window {plan.request.days} days · {plan.provider.upper()}",
    ]
    for step in plan.steps:
        lines.append(step.expected["feature"])
        if not step.actual:
            lines.append("  Pending inspection")
            continue
        for env, values in step.actual["environments"].items():
            counts = values["evaluations"]
            usage = (
                f"{counts['evaluations']} evaluations over {counts['days_observed']} observed days"
                if counts
                else "evaluation coverage unavailable"
            )
            enabled = {True: "enabled", False: "disabled", None: "state unavailable"}[
                values["enabled"]
            ]
            lines.append(
                f"  {env} · {enabled} · lifecycle {values['lifecycle'] or 'unknown'} · {usage}"
            )
        lines.append("  " + step.actual["cleanup_plan"])
    if not plan.steps:
        lines.append("No project features found.")
    return "\n".join(lines)
