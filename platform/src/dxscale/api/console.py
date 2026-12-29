"""Console read routes reuse the public API's identity and role dependency."""

import re
import unicodedata
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute

from dxscale.services import auth, console
from dxscale.services.errors import ServiceError

Limit = Annotated[int, Query(ge=1, le=100)]
Cursor = Annotated[str | None, Query(min_length=1, max_length=36)]
ResourceID = Annotated[str | None, Query(min_length=1, max_length=36)]
State = Literal["queued", "running", "completed", "failed", "cancelled"]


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


def create_router(read_dependency):
    router = APIRouter(route_class=PrivateRoute, tags=["Console"])
    principal_dependency = Depends(read_dependency)

    @router.get("/v1/console/overview")
    async def overview(principal: auth.Principal = principal_dependency):
        return await console.overview(principal)

    @router.get("/v1/console/runs/{run_id}")
    async def run(run_id: str, principal: auth.Principal = principal_dependency):
        return await console.get_run(principal.tenant_id, run_id)

    @router.get("/v1/console/runs/{run_id}/artifacts/{artifact_id}/download")
    async def download(
        run_id: str, artifact_id: str, principal: auth.Principal = principal_dependency,
    ):
        data, filename = await console.download_artifact(principal.tenant_id, run_id, artifact_id)
        return Response(data, media_type="application/octet-stream", headers={
            "Content-Disposition": _attachment(filename), "X-Content-Type-Options": "nosniff",
        })

    @router.get("/v1/agents")
    async def agents(
        principal: auth.Principal = principal_dependency, limit: Limit = 25,
        after: Cursor = None, q: Annotated[str | None, Query(max_length=255)] = None,
    ):
        return await console.list_agents(principal.tenant_id, limit=limit, after=after, q=q)

    @router.get("/v1/agents/{agent_id}")
    async def agent(agent_id: str, principal: auth.Principal = principal_dependency):
        return await console.get_agent(principal.tenant_id, agent_id)

    @router.get("/v1/agents/{agent_id}/versions")
    async def versions(
        agent_id: str, principal: auth.Principal = principal_dependency,
        limit: Limit = 25, after: Cursor = None,
    ):
        return await console.list_versions(principal.tenant_id, agent_id, limit=limit, after=after)

    @router.get("/v1/sessions")
    async def sessions(
        principal: auth.Principal = principal_dependency, limit: Limit = 25, after: Cursor = None,
    ):
        return await console.list_sessions(principal.tenant_id, limit=limit, after=after)

    @router.get("/v1/sessions/{session_id}")
    async def session(session_id: str, principal: auth.Principal = principal_dependency):
        return await console.get_session(principal.tenant_id, session_id)

    @router.get("/v1/runs")
    async def runs(
        principal: auth.Principal = principal_dependency, limit: Limit = 25,
        after: Cursor = None, status: State | None = None,
        agent_id: ResourceID = None, session_id: ResourceID = None,
    ):
        return await console.list_runs(
            principal.tenant_id, limit=limit, after=after, status=status,
            agent_id=agent_id, session_id=session_id,
        )

    return router
