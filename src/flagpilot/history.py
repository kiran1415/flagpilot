"""SQLite workflow checkpoints. Persist typed summaries, never provider transcripts."""

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from flagpilot.auth import MASK, Redactor
from flagpilot.tools.base import Blocked
from flagpilot.workflows.models import Plan


def objective_summary(request):
    if request.action == "audit":
        return f"Audit {request.project} over {request.days} days."
    if request.action == "batch":
        return " | ".join(objective_summary(task.change) for task in request.tasks)
    parts = [request.action.title(), request.feature]
    for field in ("organisation", "project", "environment", "segment"):
        if value := getattr(request, field):
            parts.append(f"{field} {value}")
    parts.extend(f"{arm.name} {arm.percentage}%" for arm in request.variants)
    return " · ".join(parts)


class History:
    def __init__(self, path=None, redactor=None):
        root = Path(os.getenv("XDG_STATE_HOME", Path.home() / ".local/state"))
        self.path = Path(path) if path else root / "flagpilot/history.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        self.redactor = redactor or Redactor()
        with self.connection() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS workflows (
                id TEXT PRIMARY KEY, revision INTEGER NOT NULL, updated TEXT NOT NULL, plan TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS workflow_events (
                workflow_id TEXT, revision INTEGER, timestamp TEXT, status TEXT, steps TEXT,
                PRIMARY KEY(workflow_id,revision))""")
            db.execute("""CREATE TABLE IF NOT EXISTS benchmarks (
                deployment TEXT, provider TEXT, operation TEXT, scope TEXT, wins INTEGER, trials INTEGER,
                seconds REAL, tokens REAL, cost REAL,
                PRIMARY KEY(deployment,provider,operation,scope))""")

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            yield db

    def save(self, plan):
        data = self.redactor.data(plan.model_dump(mode="json"))
        # Reconstruct the objective from typed intent. Free-form prompts may contain an
        # unlabeled credential that no pattern or list of configured keys can recognize.
        data["objective"] = self.redactor.text(objective_summary(plan.request))
        # Preserve the comparison, without storing arbitrary existing flag values or response fields.
        arms = {
            v.name
            for step in plan.steps
            for v in getattr(step.subject or plan.request, "variants", [])
        }
        for step in data["steps"]:
            for key in ("original", "actual", "expected", "predicted_before"):
                view = step[key] or {}
                if "value" in view and (
                    not isinstance(view["value"], str) or view["value"] not in arms
                ):
                    view["value"] = MASK
        data["revision"] += 1
        encoded = json.dumps(data, allow_nan=False)
        with self.connection() as db:
            if plan.revision == 0:
                db.execute(
                    "INSERT INTO workflows VALUES(?,?,?,?)",
                    (plan.id, 1, plan.updated, encoded),
                )
            else:
                updated = db.execute(
                    "UPDATE workflows SET revision=?, updated=?, plan=? WHERE id=? AND revision=?",
                    (data["revision"], plan.updated, encoded, plan.id, plan.revision),
                )
                if updated.rowcount != 1:
                    raise Blocked(
                        "Workflow changed in another session. Reload history before continuing."
                    )
            decisions = {
                s.id: {"status": s.status, "approved": s.approved} for s in plan.steps
            }
            db.execute(
                "INSERT INTO workflow_events VALUES(?,?,?,?,?)",
                (
                    plan.id,
                    data["revision"],
                    plan.updated,
                    plan.status,
                    json.dumps(decisions),
                ),
            )
        plan.revision += 1

    def events(self, ident):
        with self.connection() as db:
            rows = db.execute(
                "SELECT timestamp,status,steps FROM workflow_events WHERE workflow_id=? ORDER BY revision",
                (ident,),
            ).fetchall()
        return [(stamp, status, json.loads(steps)) for stamp, status, steps in rows]

    def get(self, ident):
        with self.connection() as db:
            row = db.execute(
                "SELECT plan FROM workflows WHERE id=?", (ident,)
            ).fetchone()
        if row is None:
            raise Blocked("Unknown workflow ID.")
        return Plan.model_validate_json(row[0])

    def summaries(self):
        with self.connection() as db:
            rows = db.execute(
                "SELECT plan FROM workflows ORDER BY updated DESC"
            ).fetchall()
        return [
            (p["id"], p["status"], p["updated"], p["objective"])
            for (raw,) in rows
            for p in [json.loads(raw)]
        ]

    def benchmark(
        self,
        deployment,
        provider,
        operation,
        scope,
        wins,
        trials,
        seconds,
        tokens,
        cost,
    ):
        with self.connection() as db:
            db.execute(
                "INSERT OR REPLACE INTO benchmarks VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    deployment,
                    provider,
                    operation,
                    scope,
                    wins,
                    trials,
                    seconds,
                    tokens,
                    cost,
                ),
            )

    def ranking(self, deployment, operation, scope):
        with self.connection() as db:
            rows = db.execute(
                """SELECT provider FROM benchmarks
                WHERE deployment=? AND operation=? AND scope=?
                ORDER BY (1.0*wins/trials) DESC, seconds, cost IS NULL, cost, tokens IS NULL, tokens""",
                (deployment, operation, scope),
            ).fetchall()
        return [p for (p,) in rows]

    def workflow_ranking(self, request, deployments):
        # Compare only this operation in the same requested scope on the configured deployment.
        from datetime import datetime

        scores = {}
        with self.connection() as db:
            for (raw,) in db.execute(
                "SELECT plan FROM workflows ORDER BY updated DESC LIMIT 500"
            ):
                row = json.loads(raw)
                provider = row["provider"]
                if (
                    row["deployment"] != deployments.get(provider)
                    or row["status"]
                    not in {"completed", "failed", "partial", "uncertain"}
                    or row["request"] != request.model_dump(mode="json")
                ):
                    continue
                wins, trials, seconds = scores.get(provider, (0, 0, 0))
                elapsed = datetime.fromisoformat(
                    row["updated"]
                ) - datetime.fromisoformat(row["created"])
                scores[provider] = (
                    wins + (row["status"] == "completed"),
                    trials + 1,
                    seconds + elapsed.total_seconds(),
                )
        return sorted(
            scores,
            key=lambda p: (-scores[p][0] / scores[p][1], scores[p][2] / scores[p][1]),
        )
