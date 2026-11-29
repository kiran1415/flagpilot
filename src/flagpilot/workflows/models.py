"""User intent, resource identities and the persisted execution contract."""

from datetime import datetime, timezone
from decimal import Decimal
from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

Name = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[\w][\w .-]*$")]
ProviderName = Literal["cli", "mcp"]
Status = Literal[
    "planning",
    "pending",
    "skipped",
    "validating",
    "approval",
    "executing",
    "verifying",
    "completed",
    "failed",
    "rejected",
    "partial",
    "uncertain",
    "predicted",
]


def now():
    return datetime.now(timezone.utc).isoformat()


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Variant(Record):
    name: Name
    percentage: Decimal = Field(ge=0, le=100, decimal_places=4)


class Request(Record):
    """Describe the requested Flagsmith change using the user's names."""

    action: Literal["experiment", "enable", "disable", "create", "delete", "inspect"]
    feature: Name
    organisation: Name | None = None
    project: Name | None = None
    environment: Name | None = None
    segment: Name | None = None
    reuse_existing: bool = False
    variants: list[Variant] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def check_request(self):
        if self.action in {"experiment", "enable", "disable"} and not self.environment:
            raise ValueError("Specify the environment for this change.")
        if self.action in {"create", "delete"} and (self.environment or self.segment):
            raise ValueError("Feature creation and deletion are project-wide.")
        if self.feature.isdecimal():
            raise ValueError("Supply a feature name instead of a numeric identifier.")
        if self.action == "experiment":
            names = [v.name.casefold() for v in self.variants]
            if len(set(names)) != len(names) or len(names) < 2:
                raise ValueError("Supply at least two distinct experiment arms.")
            if sum(v.percentage for v in self.variants) != 100:
                raise ValueError("Traffic allocation must total exactly 100%.")
        elif self.reuse_existing:
            raise ValueError("Explicit reuse applies only to an experiment.")
        elif self.variants:
            raise ValueError("Traffic allocation requires an experiment.")
        return self


class Task(Record):
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")
    depends_on: list[str] = Field(default_factory=list)
    change: Request


class Batch(Record):
    """A user's related objectives and their dependencies, before resource discovery."""

    action: Literal["batch"] = "batch"
    tasks: list[Task] = Field(min_length=1, max_length=16)

    def ordered(self):
        return dependency_order(self.tasks)

    @model_validator(mode="after")
    def validate_dependencies(self):
        self.ordered()
        return self


def dependency_order(steps):
    indexed = {s.id: s for s in steps}
    if len(indexed) != len(steps) or any(
        dep not in indexed for s in steps for dep in s.depends_on
    ):
        raise ValueError("Duplicate step or unknown dependency.")
    try:
        order = TopologicalSorter({s.id: s.depends_on for s in steps}).static_order()
        return [indexed[key] for key in order]
    except CycleError as exc:
        raise ValueError("Workflow dependencies contain a cycle.") from exc


class AuditRequest(Record):
    action: Literal["audit"] = "audit"
    project: Name
    organisation: Name | None = None
    environment: None = None
    days: int = Field(default=30, ge=1, le=365)


class Target(Record):
    organisation: int
    project: int
    environment: int | None = None
    segment: int | None = None
    organisation_name: str
    project_name: str
    environment_name: str | None = None

    def display(self):
        return " / ".join(
            f"{label} ({ident})"
            for label, ident in [
                (self.organisation_name, self.organisation),
                (self.project_name, self.project),
                (self.environment_name, self.environment),
            ]
            if ident is not None
        )


class Step(Record):
    id: str
    operation: Literal[
        "create", "delete", "configure", "enable", "disable", "inspect", "add_variant"
    ]
    kind: Literal["read-only", "write", "destructive"]
    depends_on: list[str] = Field(default_factory=list)
    subject: Request | None = None
    target: Target | None = None
    variant: str | None = None
    tool: str | None = None
    readback: str | None = None
    expected: dict
    predicted_before: dict | None = None
    original: dict | None = None
    actual: dict | None = None
    status: Status = "pending"
    approved: bool | None = None
    error: str | None = None
    updated: str = Field(default_factory=now)


class Plan(Record):
    id: str = Field(default_factory=lambda: uuid4().hex)
    objective: str
    request: Request | AuditRequest | Batch
    provider: ProviderName
    target: Target | None = None
    steps: list[Step]
    revision: int = 0
    deployment: str
    feature_id: int | None = None
    identities: dict[str, int] = Field(default_factory=dict)
    status: Status = "planning"
    created: str = Field(default_factory=now)
    updated: str = Field(default_factory=now)
    error: str | None = None

    def ordered(self):
        return dependency_order(self.steps)

    @model_validator(mode="after")
    def validate_dependencies(self):
        self.ordered()
        return self
