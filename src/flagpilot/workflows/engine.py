"""One executor shared by chat and resume. Only the registry can submit changes."""

import json

from flagpilot.tools.base import Blocked, Unavailable
from flagpilot.workflows.models import Batch, Plan, Request, Step, now
from flagpilot.workflows.planner import build, build_batch, mutation, observe
from flagpilot.workflows.resources import Resources
from flagpilot.workflows.routing import paired


def report(plan: Plan) -> str:
    if plan.target is None:
        return f"Workflow {plan.id} · {plan.status.upper()} · {plan.provider.upper()}\n{plan.error or 'Resolving scope'}"
    if plan.request.action == "audit":
        from flagpilot.workflows.audit import audit_report

        return audit_report(plan)
    lines = [
        f"Workflow {plan.id} · {plan.status.upper()} · {plan.provider.upper()}",
        plan.target.display(),
        f"{plan.request.action.title()} {getattr(plan.request, 'feature', plan.target.project_name)}",
    ]
    if getattr(plan.request, "segment", None):
        lines.append(f"Segment {plan.request.segment} ({plan.target.segment})")
    for step in plan.ordered():
        parents = ", ".join(step.depends_on) or "none"
        target = step.target or plan.target
        scope = (
            "project-wide"
            if step.operation in {"create", "delete", "add_variant", "inspect"}
            else target.environment_name
        )
        subject = (step.subject.feature + " ") if step.subject else ""
        lines.append(
            f"{step.id} [{step.kind}, {step.status}] {step.operation} {subject}({scope}), depends on {parents}"
        )
        if step.tool:
            lines.append(f"  Submit {step.tool}, verify via {step.readback}")
        if step.kind == "destructive":
            lines.append("  Risk: deletion affects this feature across the project.")
        elif step.operation in {"create", "add_variant"}:
            lines.append(
                "  Project scope: the definition is visible in every project environment."
            )
        before = (
            json.dumps(step.original, sort_keys=True)
            if step.original is not None
            else "predicted after prerequisites "
            + json.dumps(step.predicted_before, sort_keys=True)
        )
        lines.append(
            f"  Before {before}\n  Expected {json.dumps(step.expected, sort_keys=True)}"
        )
        if step.actual is not None:
            lines.append(f"  Observed {json.dumps(step.actual, sort_keys=True)}")
        if step.approved is not None:
            lines.append("  Approval " + ("granted" if step.approved else "declined"))
        if step.error:
            lines.append("  " + step.error)
    if getattr(plan.request, "variants", None):
        lines.append(
            "Requested allocation: "
            + ", ".join(f"{v.name} {v.percentage}%" for v in plan.request.variants)
        )
    if plan.error:
        lines.append(plan.error)
    return "\n".join(lines)


class Workflows:
    def __init__(self, registry, config):
        self.registry = registry
        self.config = config
        self.save = getattr(registry, "save_plan", lambda plan: None)

    def deployment(self, provider):
        return (
            self.config.flagsmith_api_url
            if provider == "cli"
            else self.config.flagsmith_mcp_url
        )

    def checkpoint(self, plan, status, step=None):
        plan.status, plan.updated = status, now()
        if step is not None:
            step.status, step.updated = status, plan.updated
        self.save(plan)

    async def prepare(self, request, objective):
        errors = []
        for provider in self.providers(request):
            api = Resources(self.registry, provider)
            try:
                compile_plan = build_batch if isinstance(request, Batch) else build
                plan = await compile_plan(
                    api, request, objective, self.deployment(provider)
                )
            except Unavailable as exc:
                errors.append(f"{provider.upper()} · {exc}")
                continue
            except Blocked as exc:
                errors.append(f"{provider.upper()} · {exc}")
                # Never resolve ambiguous scope or conflicting state via another credential.
                break
            return api, plan
        raise Blocked("\n".join(errors) or "No compatible provider discovered.")

    def providers(self, request):
        available = [
            p
            for p in ("cli", "mcp")
            if any(n.startswith(p + "_") for n in self.registry.tools)
        ]
        if len(available) == 2 and not paired(self.config):
            raise Blocked(
                "Select --tools cli or --tools mcp to pin this workflow to one deployment."
            )
        store = getattr(self.registry, "history_store", None)
        if store and len(available) > 1:
            ranking = store.workflow_ranking(
                request, {p: self.deployment(p) for p in available}
            )
            return list(dict.fromkeys([*ranking, *available]))
        return available

    async def run(self, request: Request | Batch, objective: str) -> str:
        try:
            api, plan = await self.prepare(request, objective)
        except (Blocked, KeyError, TypeError, ValueError, TimeoutError) as exc:
            available = [
                p
                for p in ("cli", "mcp")
                if any(n.startswith(p + "_") for n in self.registry.tools)
            ]
            if not available:
                raise
            provider = available[0]
            message = (
                str(exc)
                if isinstance(exc, Blocked)
                else "Incomplete provider data during planning."
            )
            plan = Plan(
                request=request,
                objective=objective,
                provider=provider,
                steps=[],
                deployment=self.deployment(provider),
                error=self.registry.redactor.text(message),
            )
            self.checkpoint(plan, "failed")
            return report(plan)
        return await self.execute(api, plan)

    async def resume(self, plan: Plan) -> str:
        if plan.status == "completed":
            raise Blocked("This workflow already completed.")
        if plan.deployment != self.deployment(plan.provider):
            raise Blocked("The configured deployment differs from the saved workflow.")
        api = Resources(self.registry, plan.provider)
        if plan.target is None:
            compiler = build_batch if isinstance(plan.request, Batch) else build
            prepared = await compiler(
                api, plan.request, plan.objective, plan.deployment
            )
            prepared.id, prepared.created, prepared.revision = (
                plan.id,
                plan.created,
                plan.revision,
            )
            return await self.execute(api, prepared)
        if plan.request.action == "audit":
            from flagpilot.workflows.audit import audit

            return await audit(self, plan.request, plan.objective, saved=plan)
        for step in plan.ordered():
            req, target = step.subject or plan.request, step.target or plan.target
            if await api.resolve(req) != target:
                raise Blocked("Saved resource scope no longer matches discovery.")
            if step.status == "completed" or step.status in {
                "executing",
                "verifying",
                "uncertain",
            }:
                snap = await observe(api, target, req, step.operation)
                fid = (
                    plan.identities.get(req.feature)
                    if step.subject
                    else plan.feature_id
                )
                if (
                    fid is not None
                    and snap.feature_id != fid
                    and not (step.operation == "delete" and snap.feature_id is None)
                ):
                    raise Blocked("Saved feature identity no longer matches discovery.")
                if snap.view != step.expected:
                    raise Blocked(
                        "Saved or in-flight step differs from live state. Review before starting a new workflow."
                    )
                step.status, step.actual = "completed", snap.view
                if snap.feature_id is not None:
                    plan.identities[req.feature] = snap.feature_id
                if not step.subject:
                    plan.feature_id = snap.feature_id
            else:
                step.status, step.approved = "planning", None
            step.error = None
        return await self.execute(api, plan)

    async def execute(self, api: Resources, plan: Plan) -> str:
        self.checkpoint(plan, "validating")
        self.registry.announce(report(plan))
        if self.registry.dry_run:
            for step in plan.steps:
                step.status = "predicted"
            self.checkpoint(plan, "predicted")
            return report(plan)
        for step in plan.ordered():
            if step.status == "completed":
                continue
            try:
                stopped = await self.execute_step(api, plan, step)
                if stopped:
                    return stopped
            except (Blocked, ValueError, KeyError, TypeError, TimeoutError) as exc:
                step.error = (
                    self.registry.redactor.text(str(exc))
                    if isinstance(exc, Blocked)
                    else "Incomplete or invalid provider data."
                )
                return self.stop(plan, step, "failed")
        self.checkpoint(plan, "completed")
        return report(plan)

    async def execute_step(self, api: Resources, plan: Plan, step: Step) -> str | None:
        # Resource membership and identity must still match discovery.
        req, target = step.subject or plan.request, step.target or plan.target
        if await api.resolve(req) != target:
            raise Blocked("Resource scope changed since planning.")
        snap = await observe(api, target, req, step.operation)
        fid = plan.identities.get(req.feature) if step.subject else plan.feature_id
        if fid is not None and snap.feature_id != fid:
            raise Blocked("The feature identity changed since planning.")
        baseline = step.original if step.original is not None else step.predicted_before
        if baseline is not None and baseline != snap.view:
            raise Blocked(
                "Original state changed since planning. Generate a fresh plan."
            )
        step.original = snap.view
        if snap.view == step.expected:
            step.actual = snap.view
            step.status, step.updated = "completed", now()
            self.checkpoint(plan, "validating")
            return None
        if step.kind == "read-only":
            raise Blocked("Read-only observation changed since planning.")
        call = mutation(api, plan, step, snap)
        self.checkpoint(plan, "approval", step)

        def decision(approved):
            step.approved = approved
            self.checkpoint(plan, "executing" if approved else "rejected", step)

        async def verify():
            self.checkpoint(plan, "verifying", step)
            verified = await observe(api, target, req, step.operation)
            step.actual = verified.view
            if verified.view != step.expected or (
                snap.feature_id
                and step.operation != "delete"
                and verified.feature_id != snap.feature_id
            ):
                return False
            if verified.feature_id is not None:
                plan.identities[req.feature] = verified.feature_id
            if not step.subject:
                plan.feature_id = verified.feature_id
            return True

        result = await self.registry.execute_tool(
            call.name, call.args, on_decision=decision, verify=verify
        )
        if result.decision in {"rejected", "uncertain", "mismatch"}:
            step.error = result.content
            if result.decision == "mismatch":
                return self.stop(plan, step, "failed", changed=True)
            return self.stop(plan, step, result.decision)
        if not result.success:
            raise Blocked(result.content)
        step.status, step.updated = "completed", now()
        self.checkpoint(plan, "executing")
        return None

    def stop(self, plan, step, outcome, changed=False):
        for pending in plan.steps:
            if pending is not step and pending.status in {"planning", "pending"}:
                pending.status, pending.updated = "skipped", now()
        self.checkpoint(plan, outcome, step)
        if outcome != "uncertain" and (
            changed or any(s.approved and s.status == "completed" for s in plan.steps)
        ):
            self.checkpoint(plan, "partial")
        return report(plan)
