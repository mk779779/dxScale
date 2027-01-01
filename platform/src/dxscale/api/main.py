"""Versioned public API. Authentication is mandatory for every resource route."""
import asyncio
import json
from typing import Annotated

from fastapi import Depends, FastAPI, Header, Request, Security
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from dxscale.api.browser_session import LocalAdminSession
from dxscale.api.browser_session import router as browser_session_router
from dxscale.api.console import OptionalExpectedWorkspace, require_workspace
from dxscale.api.console import create_router as create_console_router
from dxscale.api.console_static import install_console
from dxscale.api.keys import router as keys_router
from dxscale.api.operations import router as operations_router
from dxscale.api.schemas import (
    AgentCreate,
    AgentCreated,
    ArtifactView,
    RunCreate,
    RunView,
    SessionCreate,
    SessionCreated,
    VersionCreate,
    VersionCreated,
    bearer_errors,
)
from dxscale.services import auth, registry, runs, sessions
from dxscale.services.errors import ServiceError

app = FastAPI(
    title="dxScale",
    version="0.1.0",
    description="Engine API v1. A bearer API key supplies the workspace and roles.",
)
app.add_middleware(LocalAdminSession)
bearer = HTTPBearer(auto_error=False)
TERMINAL = frozenset({"completed", "failed", "cancelled"})


@app.exception_handler(ServiceError)
async def service_error(_request: Request, exc: ServiceError):
    headers = {"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else None
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message}}, headers=headers,
    )


async def identity(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer)],
):
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise ServiceError(401, "unauthorized", "Bearer API key required")
    return await auth.authenticate(credentials.credentials)


def permitted(*roles: str):
    async def check(principal: Annotated[auth.Principal, Depends(identity)]):
        if "admin" not in principal.roles and not set(roles).intersection(principal.roles):
            raise ServiceError(403, "forbidden", "API key lacks the required role")
        return principal
    return check


read = permitted("viewer", "runner", "deployer")
execute = permitted("runner")
deploy = permitted("deployer")


@app.get("/livez", include_in_schema=False)
@app.get("/healthz", include_in_schema=False)
async def health():
    return {"status": "ok"}


@app.post("/v1/agents", status_code=201, responses={
    201: {"model": AgentCreated},
    **bearer_errors(409, 422),
})
async def create_agent(body: AgentCreate, principal: Annotated[auth.Principal, Depends(deploy)]):
    """Register an agent. Requires deployer or admin."""
    return await registry.create_agent(principal.tenant_id, body.name)


@app.patch("/v1/agents/{agent_id}", responses={
    200: {"model": AgentCreated}, **bearer_errors(404, 409, 422),
})
async def rename_agent(
    agent_id: str, body: AgentCreate, principal: Annotated[auth.Principal, Depends(deploy)],
    expected_workspace: OptionalExpectedWorkspace = None,
):
    """Rename an agent in the caller's workspace."""
    require_workspace(principal, expected_workspace)
    return await registry.rename_agent(principal.tenant_id, agent_id, body.name)


@app.delete("/v1/agents/{agent_id}", status_code=204, response_class=Response, responses={
    **bearer_errors(404, 409),
})
async def archive_agent(
    agent_id: str, principal: Annotated[auth.Principal, Depends(deploy)],
    expected_workspace: OptionalExpectedWorkspace = None,
):
    """Archive an agent and keep its published versions and execution history."""
    require_workspace(principal, expected_workspace)
    await registry.archive_agent(principal.tenant_id, agent_id)
    return Response(status_code=204)


@app.post("/v1/agents/{agent_id}/versions", status_code=201, responses={
    201: {"model": VersionCreated},
    **bearer_errors(404, 409, 422),
})
async def publish_version(agent_id: str, body: VersionCreate, principal: Annotated[auth.Principal, Depends(deploy)]):
    """Publish an immutable operator-approved image version. Requires deployer or admin."""
    payload = body.model_dump(exclude={"limits", "source_build"})
    payload["manifest"] = {**payload["manifest"], "limits": body.limits.model_dump()}
    if body.source_build is not None:
        payload["source_build"] = body.source_build
    return await registry.publish_version(principal.tenant_id, agent_id, **payload)


@app.post("/v1/sessions", status_code=201, responses={
    201: {"model": SessionCreated},
    **bearer_errors(409, 422),
})
async def create_session(
    body: SessionCreate,
    principal: Annotated[auth.Principal, Depends(execute)],
    expected_workspace: OptionalExpectedWorkspace = None,
):
    """Create an unpinned session. Requires runner or admin."""
    require_workspace(principal, expected_workspace)
    return await sessions.create_session(principal.tenant_id)


@app.post("/v1/sessions/{session_id}/runs", status_code=202, responses={
    202: {"model": RunView, "description": "Run admitted or replayed in its current state"},
    **bearer_errors(404, 409, 422, 429),
})
async def create_run(
    session_id: str, body: RunCreate,
    idempotency_key: Annotated[str, Header(
        min_length=1, max_length=200,
        description="Reuse this workspace-scoped key for retries of the same request.",
    )],
    principal: Annotated[auth.Principal, Depends(execute)],
    expected_workspace: OptionalExpectedWorkspace = None,
):
    """Submit a run or retry admission. Requires runner or admin."""
    require_workspace(principal, expected_workspace)
    if not idempotency_key.strip():
        raise ServiceError(422, "invalid_idempotency_key", "Idempotency-Key must not be blank")
    result = await runs.create_run(
        principal.tenant_id, session_id, body.agent_version_id, body.task,
        body.limits, idempotency_key,
    )
    return result


@app.get("/v1/runs/{run_id}", responses={200: {"model": RunView}, **bearer_errors(404)})
async def get_run(run_id: str, principal: Annotated[auth.Principal, Depends(read)]):
    return await runs.get_run(principal.tenant_id, run_id)


@app.post("/v1/runs/{run_id}/cancel", status_code=202, responses={
    202: {"model": RunView, "description": "Current run state after requesting cancellation"},
    **bearer_errors(404),
})
async def cancel_run(run_id: str, principal: Annotated[auth.Principal, Depends(execute)]):
    """Request cooperative cancellation. Requires runner or admin."""
    return await runs.cancel_run(principal.tenant_id, run_id)


@app.get("/v1/runs/{run_id}/artifacts", responses={
    200: {"model": list[ArtifactView]},
    **bearer_errors(404),
})
async def list_artifacts(run_id: str, principal: Annotated[auth.Principal, Depends(read)]):
    return await runs.list_artifacts(principal.tenant_id, run_id)


@app.get(
    "/v1/runs/{run_id}/artifacts/{artifact_id}",
    status_code=307,
    response_class=RedirectResponse,
    responses={
        307: {
            "description": "Redirect to a short-lived artifact URL",
            "headers": {
                "Location": {"schema": {"type": "string", "format": "uri"}},
                "Cache-Control": {"schema": {"type": "string", "const": "no-store"}},
            },
        },
        **bearer_errors(404),
    },
)
async def get_artifact(run_id: str, artifact_id: str, principal: Annotated[auth.Principal, Depends(read)]):
    artifact = await runs.get_artifact(principal.tenant_id, run_id, artifact_id)
    return RedirectResponse(artifact, status_code=307,
                            headers={"Cache-Control": "no-store"})


@app.get(
    "/v1/runs/{run_id}/events",
    response_class=StreamingResponse,
    responses={
        200: {
            "description": "Server-sent execution events in increasing sequence order",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        },
        **bearer_errors(404, 422),
    },
)
async def event_stream(
    request: Request, run_id: str,
    principal: Annotated[auth.Principal, Depends(read)],
    last_event_id: Annotated[str | None, Header(
        description="Resume strictly after this nonnegative sequence number.",
    )] = None,
):
    try:
        cursor = int(last_event_id) if last_event_id is not None else 0
        if cursor < 0 or cursor > 9223372036854775807:
            raise ValueError
    except ValueError:
        raise ServiceError(422, "invalid_event_cursor", "Last-Event-ID must be a nonnegative integer")
    # Resolve authorization before sending HTTP headers, including on an empty stream.
    await runs.get_run(principal.tenant_id, run_id)

    async def stream():
        nonlocal cursor
        idle_polls = 0
        while not await request.is_disconnected():
            events = await runs.list_events(principal.tenant_id, run_id, cursor, 200)
            for event in events:
                cursor = event["sequence"]
                data = json.dumps(jsonable_encoder(event), separators=(",", ":"))
                # Event type is kept in JSON; the SSE event name stays stable and injection-safe.
                yield f"id: {cursor}\nevent: execution\ndata: {data}\n\n"
            if len(events) == 200:
                continue
            state = await runs.get_run(principal.tenant_id, run_id)
            if state["status"] in TERMINAL:
                # A terminal result may have committed after list_events; drain it before closing.
                remaining = await runs.list_events(principal.tenant_id, run_id, cursor, 1)
                if not remaining:
                    return
                continue
            idle_polls = 0 if events else idle_polls + 1
            if idle_polls >= 30:
                yield ": keepalive\n\n"
                idle_polls = 0
            await asyncio.sleep(0.5)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no",
    })


app.include_router(operations_router)

app.include_router(keys_router)
app.include_router(browser_session_router)

app.include_router(create_console_router(read, deploy))


# Mount after all API routes; an unbuilt console does not block API startup.
install_console(app)
