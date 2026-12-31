"""One local LangGraph tool running under the generic dxScale execution contract."""

import hashlib
import json
import os
from pathlib import Path

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from langsmith import tracing_context
from pydantic import BaseModel, ConfigDict, Field, ValidationError

REQUEST = Path("/run/dxscale/request.json")
WORKSPACE = Path("/workspace")
TOOL_CALL_ID = "add-1"


class Task(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    a: int = Field(ge=-1_000_000, le=1_000_000)
    b: int = Field(ge=-1_000_000, le=1_000_000)


@tool
def add_numbers(a: int, b: int) -> int:
    """Return the sum of two integers."""
    return a + b


class State(MessagesState):
    numbers: dict[str, int]


def plan(state: State):
    return {
        "messages": [
            AIMessage(
                content="",
                tool_calls=[
                    {"name": add_numbers.name, "args": state["numbers"], "id": TOOL_CALL_ID}
                ],
            )
        ]
    }


def build_graph():
    graph = StateGraph(State)
    graph.add_node("plan", plan)
    graph.add_node("tool", ToolNode([add_numbers], handle_tool_errors=False))
    graph.add_edge(START, "plan")
    graph.add_edge("plan", "tool")
    graph.add_edge("tool", END)
    return graph.compile()


def finish(directory: Path, result: dict):
    pending = directory / "result.tmp"
    with pending.open("x", encoding="utf-8") as stream:
        json.dump(result, stream)
        stream.flush()
        os.fsync(stream.fileno())
    pending.replace(directory / "result.json")
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def run(request_file: Path, workspace: Path) -> int:
    request = json.loads(request_file.read_bytes())
    run_id = request["run_id"]
    directory = workspace / ".dxscale" / "runs" / hashlib.sha256(run_id.encode()).hexdigest()
    # The generic connector creates this directory. A process replacement must
    # leave an already published result alone.
    if (directory / "result.json").exists():
        return 2

    try:
        with (directory / "langgraph.started").open("x", encoding="utf-8"):
            pass
    except FileExistsError:
        return 2

    try:
        task = Task.model_validate_json(request["task"])
    except ValidationError:
        finish(directory, {"status": "failed", "error_code": "invalid_task", "cost_usd": 0})
        return 1

    try:
        with tracing_context(enabled=False):
            state = build_graph().invoke({"numbers": task.model_dump(), "messages": []})
        message = state["messages"][-1]
        if not isinstance(message, ToolMessage) or message.tool_call_id != TOOL_CALL_ID:
            raise ValueError("Unexpected tool response")
        value = int(message.content)
    except Exception:  # noqa: BLE001 -- runner boundary keeps private exception details local
        finish(
            directory, {"status": "failed", "error_code": "tool_execution_failed", "cost_usd": 0}
        )
        return 1

    event = {
        "schema_version": 1,
        "event_key": f"langgraph:{TOOL_CALL_ID}",
        "type": "tool.completed",
        "payload": {"tool": add_numbers.name, "call_id": TOOL_CALL_ID},
    }
    with (directory / "events.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    finish(
        directory,
        {
            "status": "completed",
            "cost_usd": 0,
            "result": {"value": value, "tool": add_numbers.name},
        },
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(run(REQUEST, WORKSPACE))
