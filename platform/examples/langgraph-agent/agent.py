"""One local LangGraph tool running under the generic dxScale execution contract."""

import hashlib
import json
import os
import re
from pathlib import Path

import httpx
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


def check_openrouter(key: str, model: str) -> dict:
    if not key or not re.fullmatch(r"[a-z0-9_-]+/[a-zA-Z0-9_.-]+:free", model):
        raise ValueError("OpenRouter smoke test requires an explicit free model")
    with httpx.stream(
        "POST", "https://openrouter.ai/api/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": model, "max_tokens": 256, "usage": {"include": True},
            "reasoning": {"enabled": False},
            "provider": {"allow_fallbacks": False},
            "messages": [{"role": "user", "content": "Reply with the word OK."}],
        },
        timeout=20, follow_redirects=False, trust_env=False,
    ) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_bytes(chunk_size=4096):
            body.extend(chunk)
            if len(body) > 16384:
                raise ValueError("OpenRouter response exceeds smoke test limit")
    data = json.loads(body)
    cost = data["usage"]["cost"]
    reply = data["choices"][0]["message"]["content"]
    if type(cost) not in {int, float} or cost != 0 or not isinstance(reply, str) or not reply.strip():
        raise ValueError("OpenRouter did not return a reply with verified zero cost")
    return {"model": model, "reply": reply.replace(key, "[REDACTED]")[:512]}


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
    result = {"value": value, "tool": add_numbers.name}
    provider_key = os.environ.get("OPENROUTER_API_KEY")
    if provider_key or os.environ.get("OPENROUTER_MODEL"):
        try:
            result["openrouter"] = check_openrouter(provider_key or "", os.environ.get("OPENROUTER_MODEL", ""))
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
            finish(directory, {"status": "failed", "error_code": "openrouter_smoke_failed"})
            return 1
    finish(
        directory,
        {
            "status": "completed",
            "cost_usd": 0,
            "result": result,
        },
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(run(REQUEST, WORKSPACE))
