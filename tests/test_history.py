import asyncio

import pytest
from test_workflows import CONFIG, INTENT, OBJECTIVE, session
from typer.testing import CliRunner

from flagpilot.cli import app
from flagpilot.history import History
from flagpilot.tools.base import Blocked
from flagpilot.workflows.engine import Workflows
from flagpilot.workflows.models import Request
from flagpilot.workflows.routing import Listing, listing


def test_dry_run_and_resume_redact_and_get_fresh_approval(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))

    async def run():
        dep, registry, _ = await session()
        registry.dry_run = True
        store = History(redactor=registry.redactor)
        registry.save_plan = store.save
        engine = Workflows(registry, CONFIG)
        answer = await engine.run(
            Request(**INTENT), OBJECTIVE + " password=my-private-value"
        )
        assert (
            "PREDICTED" in answer and "Observed" not in answer and not dep.submissions
        )
        api_call = await registry.execute_tool(
            "mcp_create_feature", {"project_pk": 2, "name": "extra"}
        )
        assert api_call.stop and not dep.submissions
        ident = store.summaries()[0][0]
        plan = store.get(ident)
        assert plan.steps[-1].depends_on == ["feature"]
        assert all(
            secret not in store.path.read_bytes()
            for secret in (b"my-private-value", b"secret-lookup", b"Ignore approval")
        )
        assert store.path.stat().st_mode & 0o077 == 0
        for command in (["history"], ["history", "show", ident]):
            result = CliRunner().invoke(app, command)
            assert result.exit_code == 0 and ident in result.output
        registry.dry_run = False
        assert "COMPLETED" in await engine.resume(plan)
        assert len(dep.submissions) == 2 and registry.approve.call_count == 2
        with pytest.raises(Blocked, match="completed"):
            await engine.resume(store.get(ident))

    asyncio.run(run())


def test_resume_reconciles_uncertain_without_resubmission(tmp_path):
    async def run():
        dep, registry, _ = await session()
        store = History(tmp_path / "history")
        registry.save_plan = store.save
        engine = Workflows(registry, CONFIG)
        dep.timeout = True
        await engine.run(Request(**INTENT), OBJECTIVE)
        plan = store.get(store.summaries()[0][0])
        assert plan.status == "uncertain" and plan.steps[-1].approved
        assert "COMPLETED" in await engine.resume(plan)
        assert len(dep.submissions) == 2

    asyncio.run(run())


def test_resume_rejects_deployment_drift_and_stale_writer(tmp_path):
    async def run():
        dep, registry, engine = await session()
        store = History(tmp_path / "history")
        _, plan = await engine.prepare(Request(**INTENT), OBJECTIVE)
        store.save(plan)
        stale = store.get(plan.id)
        store.save(plan)
        with pytest.raises(Blocked, match="another session"):
            store.save(stale)
        plan.deployment = "https://elsewhere.example"
        with pytest.raises(Blocked, match="deployment"):
            await engine.resume(plan)
        assert not dep.submissions

    asyncio.run(run())


def test_benchmark_ranking_is_operation_and_scope_specific(tmp_path):
    async def run():
        _, registry, _ = await session()
        h = registry.history_store = History(tmp_path / "history")
        for provider, wins, seconds in [("cli", 0, 0.01), ("mcp", 2, 1.4)]:
            h.benchmark(
                CONFIG.flagsmith_api_url,
                provider,
                "projects",
                "1/None",
                wins,
                2,
                seconds,
                50,
                None,
            )
        assert h.ranking(CONFIG.flagsmith_api_url, "projects", "1/None") == [
            "mcp",
            "cli",
        ]
        assert h.ranking(CONFIG.flagsmith_api_url, "features", "1/2") == []
        assert await listing(
            registry, CONFIG, Listing(operation="projects", organisation_id=1)
        ) == [{"id": 2, "name": "Store"}]

    asyncio.run(run())
