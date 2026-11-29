import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

from test_workflows import CONFIG, session

from flagpilot.agent.graph import Agent
from flagpilot.agent.model import ModelReply
from flagpilot.workflows.audit import evaluation_summary, recommendation


def test_missing_evaluation_data_never_proves_inactivity():
    disabled = {"Staging": {"enabled": False, "evaluations": None, "lifecycle": None}}
    assert "Insufficient" in recommendation(disabled, 30)
    assert evaluation_summary([], 30) is None
    today = datetime.now(timezone.utc).date()
    days = [
        {"day": (today - timedelta(days=k)).isoformat(), "count": 0} for k in range(30)
    ]
    disabled["Staging"]["evaluations"] = evaluation_summary(days[:-1], 30)
    assert "Insufficient" in recommendation(disabled, 30)
    disabled["Staging"]["evaluations"] = evaluation_summary(days, 30)
    assert "Cleanup candidate" in recommendation(disabled, 30)
    days[0]["count"] = 1
    disabled["Development"] = {
        "enabled": True,
        "evaluations": evaluation_summary(days, 30),
    }
    assert "Retain" in recommendation(disabled, 30)


def test_audit_chat_entrypoint_is_read_only():
    async def run():
        dep, registry, _ = await session()
        dep.feature = {
            "id": 9,
            "name": "old_checkout",
            "project": 2,
            "lifecycle_stage": "stale",
        }
        dep.state = {"id": 7, "environment": 3, "enabled": False}
        reply = ModelReply(
            "",
            [
                {
                    "id": "audit",
                    "function": {
                        "name": "audit_stale_flags",
                        "arguments": json.dumps({"project": "Store"}),
                    },
                }
            ],
        )
        agent = Agent(Mock(complete=AsyncMock(return_value=reply)), registry, CONFIG)
        report = await agent.ask(
            "Audit the Store project and identify potentially stale feature flags."
        )
        assert all(
            text in report
            for text in [
                "Staging",
                "disabled",
                "stale",
                "Cleanup candidate",
                "coverage unavailable",
            ]
        )
        assert not dep.submissions
        registry.approve.assert_not_called()

    asyncio.run(run())
