import asyncio
import json
import re

from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from flagpilot.agent.prompts import SYSTEM
from flagpilot.agent.state import State
from flagpilot.tools.base import Blocked, Tool
from flagpilot.workflows.audit import audit
from flagpilot.workflows.engine import Workflows
from flagpilot.workflows.models import AuditRequest, Batch, Request
from flagpilot.workflows.routing import Listing, listing

AUDIT_TOOL = Tool(
    "audit_stale_flags",
    "Audit a named project for potentially stale flags and produce a read-only cleanup plan.",
    AuditRequest.model_json_schema(),
)

LIST_TOOL = Tool(
    "list_scoped_resources",
    "Preferred equivalent read for organisations, projects, environments, or features. Supply discovered numeric parent IDs.",
    Listing.model_json_schema(),
)

BATCH_TOOL = Tool(
    "plan_workflow",
    "Plan multiple related feature tasks in one project. Declare dependencies by task ID. Include user-specified scope for each task.",
    Batch.model_json_schema(),
)

PLAN_TOOL = Tool(
    "plan_feature_change",
    "Plan and execute a requested experiment, enable, disable, create or delete. Use only names and "
    "traffic percentages from the current user message. The planner discovers identifiers and checks scope.",
    Request.model_json_schema(),
)


def ground_request(request, user):
    for name in [
        request.feature,
        request.environment,
        request.organisation,
        request.project,
        request.segment,
        *(v.name for v in request.variants),
    ]:
        if name and not re.search(
            r"(?<!\w)" + re.escape(name) + r"(?!\w)", user, re.IGNORECASE
        ):
            raise Blocked(
                "A requested resource or arm name is missing from the user objective."
            )
    if request.reuse_existing and not re.search(r"\b(existing|reuse)\b", user, re.IGNORECASE):
        raise Blocked("Explicit reuse of the existing feature is required.")
    for v in request.variants:
        # Check explicit numeric allocations against their named arms.
        percent = r"(-?\d+(?:\.\d+)?)\s*(?:%|percent\b)"
        arm = r"(?<!\w)" + re.escape(v.name) + r"(?!\w)"
        matches = re.findall(percent + r"\s*(?:to\s+)?" + arm, user, re.IGNORECASE)
        if not matches:
            matches = re.findall(arm + r"\s*(?:[:=]|at|to)?\s*" + percent, user, re.IGNORECASE)
        if matches and any(float(m) != float(v.percentage) for m in matches):
            raise Blocked("The planned allocation differs from the user objective.")


class Agent:
    def __init__(self, model, registry, config, *, workflows_enabled=True):
        self.workflows_enabled = workflows_enabled
        self.model = model
        self.registry = registry
        self.config = config
        self.history = []
        self.workflows = Workflows(registry, config)
        graph = StateGraph(State)
        graph.add_node("model", self._model)
        graph.add_node("tools", self._tools)
        graph.add_node("workflow", self._workflow)
        graph.add_edge("workflow", END)
        graph.add_edge(START, "model")
        graph.add_conditional_edges(
            "model",
            self._next_model,
            {"tools": "tools", "workflow": "workflow", "end": END},
        )
        graph.add_conditional_edges(
            "tools", self._next_tools, {"model": "model", "end": END}
        )
        self.graph = graph.compile()

    @staticmethod
    async def _next_model(state):
        if state["done"]:
            return "end"
        if any(
            c["function"]["name"] in {PLAN_TOOL.name, BATCH_TOOL.name, AUDIT_TOOL.name}
            for c in state["messages"][-1]["tool_calls"]
        ):
            return "workflow"
        return "tools"

    @staticmethod
    async def _next_tools(state):
        return "end" if state["done"] else "model"

    async def _model(self, state):
        messages = state["messages"]
        if state["iterations"] >= self.config.max_iterations:
            return {
                "done": True,
                "answer": "Iteration limit reached. Review the tool results before continuing.",
            }
        try:
            definitions = self.registry.definitions()
            if self.workflows_enabled:
                definitions.extend(
                    t.definition()
                    for t in (PLAN_TOOL, BATCH_TOOL, LIST_TOOL, AUDIT_TOOL)
                )
            async with asyncio.timeout(self.config.timeout):
                reply = await self.model.complete(
                    [{"role": "system", "content": SYSTEM}, *messages],
                    definitions,
                )
        except TimeoutError:
            return {"done": True, "answer": "The model request timed out."}
        except Exception as exc:
            detail = self.registry.redactor.text(str(exc)).replace("\n", " ")[:240]
            error_type = type(exc).__name__
            return {
                "done": True,
                "answer": f"LLM request failed ({error_type}): {detail or 'no details returned'}",
            }
        try:
            text = self.registry.redactor.text(reply.content)
            if not text.strip() and not reply.calls:
                raise ValueError("Empty model response")
            message = {"role": "assistant", "content": text}
            if reply.calls:
                cleaned = []
                ids = set()
                for call in reply.calls:
                    fn = call["function"]
                    if (
                        not re.fullmatch(r"[\w.:/+=-]{1,16384}", call["id"])
                        or call["id"] in ids
                        or len(fn["arguments"]) > 32000
                        or not re.fullmatch(r"[\w-]{1,64}", fn["name"])
                        or self.registry.redactor.text(call["id"]) != call["id"]
                        or self.registry.redactor.text(fn["name"]) != fn["name"]
                    ):
                        raise ValueError("Malformed tool call")
                    ids.add(call["id"])
                    # Reject rather than execute arguments that change under redaction.
                    args = json.loads(fn["arguments"])
                    if (
                        not isinstance(args, dict)
                        or self.registry.redactor.data(args) != args
                    ):
                        raise ValueError("Sensitive or invalid tool arguments")
                    cleaned.append(
                        {
                            "id": call["id"],
                            "type": "function",
                            "function": {
                                "name": fn["name"],
                                "arguments": json.dumps(args),
                            },
                        }
                    )
                if len(cleaned) > 16:
                    raise ValueError("Tool batch too large")
                message["tool_calls"] = cleaned
            return {
                "messages": [*messages, message],
                "iterations": state["iterations"] + 1,
                "answer": text,
                "done": not reply.calls,
            }
        except Exception as exc:
            detail = self.registry.redactor.text(str(exc)).replace("\n", " ")[:160]
            return {
                "done": True,
                "answer": f"LLM returned an invalid tool call ({type(exc).__name__}): {detail or 'malformed response'}",
            }

    async def _workflow(self, state):
        messages = state["messages"].copy()
        calls = messages[-1]["tool_calls"]
        user = next(m["content"] for m in reversed(messages) if m["role"] == "user")
        try:
            if (
                not self.workflows_enabled
                or len(calls) != 1
                or state["iterations"] != 1
            ):
                raise Blocked(
                    "A change plan must originate directly from a new user request."
                )
            fn = calls[0]["function"]
            if fn["name"] == AUDIT_TOOL.name:
                request = AuditRequest.model_validate_json(fn["arguments"])
                answer = await audit(self.workflows, request, user)
            else:
                request = (
                    Batch if fn["name"] == BATCH_TOOL.name else Request
                ).model_validate_json(fn["arguments"])
                subjects = (
                    [t.change for t in request.tasks]
                    if isinstance(request, Batch)
                    else [request]
                )
                for subject in subjects:
                    ground_request(subject, user)
                answer = await self.workflows.run(request, user)
        except ValidationError as exc:
            answer = "Invalid plan. " + "; ".join(
                e["msg"] for e in exc.errors(include_input=False)
            )
        except Blocked as exc:
            answer = str(exc)
        except (KeyError, ValueError, TypeError, TimeoutError):
            answer = "Workflow stopped. Incomplete scope, unavailable capability or invalid provider data."
        answer = self.registry.redactor.text(answer)
        for call in calls:
            messages.append(
                {"role": "tool", "tool_call_id": call["id"], "content": answer}
            )
        return {"messages": messages, "answer": answer, "done": True}

    async def _tools(self, state):
        messages = state["messages"].copy()
        stopped = ""
        for call in messages[-1]["tool_calls"]:
            fn = call["function"]
            if stopped:
                result = "Skipped because this turn stopped."
            elif fn["name"] == LIST_TOOL.name and self.workflows_enabled:
                try:
                    rows = await listing(
                        self.registry,
                        self.config,
                        Listing.model_validate_json(fn["arguments"]),
                    )
                    result = json.dumps(self.registry.redactor.data(rows))
                except (Blocked, ValueError, KeyError):
                    result = "Scoped listing unavailable. Check the scope and selected provider."
            else:
                outcome = await self.registry.execute_tool(
                    fn["name"], json.loads(fn["arguments"]), read_only=True
                )
                result = outcome.content
                if outcome.stop:
                    stopped = result
            messages.append(
                {"role": "tool", "tool_call_id": call["id"], "content": result}
            )
        return {"messages": messages, "answer": stopped, "done": bool(stopped)}

    async def ask(self, request):
        messages = [
            *self.history,
            {"role": "user", "content": self.registry.redactor.text(request)},
        ]
        result = await self.graph.ainvoke(
            {"messages": messages, "iterations": 0, "done": False, "answer": ""},
            {"recursion_limit": self.config.max_iterations * 2 + 5},
        )
        self.history = result["messages"]
        if self.history[-1]["role"] != "assistant":
            self.history.append({"role": "assistant", "content": result["answer"]})
        return result["answer"]
