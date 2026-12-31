"""Console read routes reuse the public API's identity and role dependency."""

import re
import unicodedata
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, Query
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute

from dxscale.api.schemas import (
    AgentView,
    ConsoleOverview,
    ConsoleRunView,
    Page,
    RunState,
    RunSummary,
    SampleCatalog,
    SampleDeploy,
    SampleDeployment,
    SessionView,
    VersionView,
    bearer_errors,
)
from dxscale.services import auth, console, registry
from dxscale.services.errors import ServiceError

Limit = Annotated[int, Query(ge=1, le=100)]
Cursor = Annotated[str | None, Query(
    min_length=1, max_length=36,
    description="Pass next_cursor from the previous page in the same filtered collection.",
)]
ResourceID = Annotated[str | None, Query(min_length=1, max_length=36)]
workspace_header = Header(
    alias="X-DxScale-Expected-Workspace", min_length=1, max_length=36,
    description="Workspace ID from the console overview. Authentication establishes the actual scope.",
)
ExpectedWorkspace = Annotated[str, workspace_header]
OptionalExpectedWorkspace = Annotated[str | None, workspace_header]


def require_workspace(principal: auth.Principal, expected: str | None) -> None:
    if expected is not None and expected != principal.tenant_id:
        raise ServiceError(409, "workspace_mismatch", "The active workspace has changed")


def _attachment(filename):
    filename = filename.replace("\\", "/").rsplit("/", 1)[-1]
    filename = "".join(c for c in filename if not unicodedata.category(c).startswith("C"))
    filename = filename.strip(" .")[:180] or "artifact.bin"
    fallback = re.sub(r"[^A-Za-z0-9._ -]", "_", filename).strip(" .") or "artifact.bin"
    return f'attachment; filename="{fallback}"; filename*=UTF-8\'\'{quote(filename, safe="")}'


class PrivateRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def private(request):
            try:
                response = await handler(request)
            except ServiceError as exc:
                headers = {"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else {}
                response = JSONResponse(
                    {"error": {"code": exc.code, "message": exc.message}},
                    status_code=exc.status_code, headers=headers,
                )
            except RequestValidationError as exc:
                response = JSONResponse(
                    {"detail": jsonable_encoder(exc.errors())}, status_code=422
                )
            response.headers["Cache-Control"] = "no-store"
            return response

        return private


def create_router(read_dependency, deploy_dependency):
    router = APIRouter(route_class=PrivateRoute, tags=["Console"])
    principal_dependency = Depends(read_dependency)
    deployment_dependency = Depends(deploy_dependency)

    @router.get("/v1/console/samples", responses={
        200: {"model": SampleCatalog}, **bearer_errors(409, 422),
    })
    async def samples(
        expected_workspace: ExpectedWorkspace,
        principal: auth.Principal = principal_dependency,
    ):
        """List configured approved samples in the active workspace."""
        require_workspace(principal, expected_workspace)
        return await registry.list_samples(principal.tenant_id)

    @router.post("/v1/console/samples/{sample_id}/deploy", responses={
        200: {"model": SampleDeployment}, **bearer_errors(404, 409, 422),
    })
    async def deploy_sample(
        sample_id: str,
        _body: SampleDeploy,
        expected_workspace: ExpectedWorkspace,
        principal: auth.Principal = deployment_dependency,
    ):
        """Deploy or reuse the current approved sample version. Requires deployer or admin."""
        require_workspace(principal, expected_workspace)
        return await registry.deploy_sample(principal.tenant_id, sample_id)

    @router.get("/v1/console/overview", responses={
        200: {"model": ConsoleOverview}, **bearer_errors(),
    })
    async def overview(principal: auth.Principal = principal_dependency):
        return await console.overview(principal)

    @router.get("/v1/console/runs/{run_id}", responses={
        200: {"model": ConsoleRunView}, **bearer_errors(404),
    })
    async def run(run_id: str, principal: auth.Principal = principal_dependency):
        return await console.get_run(principal.tenant_id, run_id)

    @router.get(
        "/v1/console/runs/{run_id}/artifacts/{artifact_id}/download",
        response_class=Response,
        responses={
            200: {
                "description": "Same-origin artifact attachment",
                "content": {"application/octet-stream": {
                    "schema": {"type": "string", "format": "binary"},
                }},
                "headers": {"Content-Disposition": {"schema": {"type": "string"}}},
            },
            **bearer_errors(404, 413, 502, 504),
        },
    )
    async def download(
        run_id: str, artifact_id: str, principal: auth.Principal = principal_dependency,
    ):
        data, filename = await console.download_artifact(principal.tenant_id, run_id, artifact_id)
        return Response(data, media_type="application/octet-stream", headers={
            "Content-Disposition": _attachment(filename), "X-Content-Type-Options": "nosniff",
        })

    @router.get("/v1/agents", responses={200: {"model": Page[AgentView]}, **bearer_errors(422)})
    async def agents(
        principal: auth.Principal = principal_dependency, limit: Limit = 25,
        after: Cursor = None, q: Annotated[str | None, Query(max_length=255)] = None,
    ):
        return await console.list_agents(principal.tenant_id, limit=limit, after=after, q=q)

    @router.get("/v1/agents/{agent_id}", responses={
        200: {"model": AgentView}, **bearer_errors(404),
    })
    async def agent(agent_id: str, principal: auth.Principal = principal_dependency):
        return await console.get_agent(principal.tenant_id, agent_id)

    @router.get("/v1/agents/{agent_id}/versions", responses={
        200: {"model": Page[VersionView]}, **bearer_errors(404, 422),
    })
    async def versions(
        agent_id: str, principal: auth.Principal = principal_dependency,
        limit: Limit = 25, after: Cursor = None,
    ):
        return await console.list_versions(principal.tenant_id, agent_id, limit=limit, after=after)

    @router.get("/v1/sessions", responses={
        200: {"model": Page[SessionView]}, **bearer_errors(422),
    })
    async def sessions(
        principal: auth.Principal = principal_dependency, limit: Limit = 25, after: Cursor = None,
    ):
        return await console.list_sessions(principal.tenant_id, limit=limit, after=after)

    @router.get("/v1/sessions/{session_id}", responses={
        200: {"model": SessionView}, **bearer_errors(404),
    })
    async def session(session_id: str, principal: auth.Principal = principal_dependency):
        return await console.get_session(principal.tenant_id, session_id)

    @router.get("/v1/runs", responses={
        200: {"model": Page[RunSummary]}, **bearer_errors(422),
    })
    async def runs(
        principal: auth.Principal = principal_dependency, limit: Limit = 25,
        after: Cursor = None, status: RunState | None = None,
        agent_id: ResourceID = None, session_id: ResourceID = None,
    ):
        return await console.list_runs(
            principal.tenant_id, limit=limit, after=after, status=status,
            agent_id=agent_id, session_id=session_id,
        )

    return router
