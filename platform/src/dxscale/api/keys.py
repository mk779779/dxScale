"""Tenant-admin API-key lifecycle; no tenant creation or anonymous key issuance."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Security
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from dxscale.services import api_keys, auth
from dxscale.services.errors import ServiceError

router = APIRouter(prefix="/v1/api-keys", tags=["API keys"])
bearer = HTTPBearer(auto_error=False)


class IssueKey(BaseModel):
    model_config = ConfigDict(extra="forbid")
    roles: list[Literal["admin", "deployer", "runner", "viewer"]] = Field(
        min_length=1, max_length=4
    )


async def admin_identity(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer)],
) -> auth.Principal:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise ServiceError(401, "unauthorized", "Bearer API key required")
    principal = await auth.authenticate(credentials.credentials)
    if "admin" not in principal.roles:
        raise ServiceError(403, "forbidden", "Tenant admin role required")
    return principal


def private_response(payload: dict, *, status_code=200):
    return JSONResponse(
        payload,
        status_code=status_code,
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


@router.get("")
async def list_keys(
    principal: Annotated[auth.Principal, Depends(admin_identity)],
    after: Annotated[str | None, Query(min_length=1, max_length=36)] = None,
):
    return private_response(await api_keys.list_keys(principal, after=after))


@router.post("", status_code=201)
async def issue_key(body: IssueKey, principal: Annotated[auth.Principal, Depends(admin_identity)]):
    return private_response(await api_keys.issue_key(principal, body.roles), status_code=201)


@router.post("/{key_id}/revoke")
async def revoke_key(key_id: str, principal: Annotated[auth.Principal, Depends(admin_identity)]):
    return private_response(await api_keys.revoke_key(principal, key_id))
