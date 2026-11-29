from dataclasses import dataclass
from typing import Any, Protocol


class Blocked(ValueError):
    """Rejected before execution."""


class Unavailable(Blocked):
    """The selected provider lacks a capability or cannot perform a required read."""


class ToolFailure(RuntimeError):
    """A provider could not confirm successful execution."""


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    schema: dict

    def definition(self):
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.schema,
            },
        }


@dataclass(frozen=True)
class Operation:
    label: str
    write: bool
    arguments: dict
    scope: dict


class Provider(Protocol):
    async def list_tools(self) -> list[Tool]: ...
    async def inspect(self, name: str, arguments: dict) -> Operation: ...
    async def execute_tool(self, name: str, arguments: dict) -> Any: ...
