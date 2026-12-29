"""Tenant-admin key lifecycle over existing rows; plaintext is never persisted."""

from __future__ import annotations

import secrets
from uuid import uuid4

from sqlalchemy import select

from dxscale.db.models import APIKey, Tenant
from dxscale.db.session import get_session_factory
from dxscale.services.auth import Principal, hash_key
from dxscale.services.errors import ServiceError

ALLOWED_ROLES = frozenset({"admin", "deployer", "runner", "viewer"})
MAX_ACTIVE_KEYS = 20
PAGE_SIZE = 100


def _metadata(key: APIKey) -> dict:
    # Explicit allowlist: never serialize the ORM object or its hash.
    return {"key_id": key.id, "roles": sorted(key.roles), "revoked": key.revoked}


async def _authorize(db, principal: Principal, *, lock: bool):
    if "admin" not in principal.roles:
        raise ServiceError(403, "forbidden", "Tenant admin role required")
    if not principal.key_id:
        raise ServiceError(401, "invalid_credentials", "Authenticated key identity required")
    tenant_query = select(Tenant.id).where(Tenant.id == principal.tenant_id)
    if lock:
        # All lifecycle mutations lock this same row first, before reading keys.
        # PostgreSQL thereby serializes cap checks and last-admin revocations.
        tenant_query = tenant_query.with_for_update()
    if await db.scalar(tenant_query) is None:
        raise ServiceError(401, "invalid_credentials", "Invalid API credentials")
    actor = await db.scalar(
        select(APIKey)
        .where(
            APIKey.id == principal.key_id,
            APIKey.tenant_id == principal.tenant_id,
            APIKey.revoked.is_(False),
        )
        .execution_options(populate_existing=True)
    )
    if actor is None:
        raise ServiceError(401, "invalid_credentials", "Invalid API credentials")
    if "admin" not in actor.roles:
        raise ServiceError(403, "forbidden", "Tenant admin role required")


async def list_keys(principal: Principal, *, after: str | None = None) -> dict:
    async with get_session_factory()() as db, db.begin():
        await _authorize(db, principal, lock=False)
        query = select(APIKey).where(APIKey.tenant_id == principal.tenant_id)
        if after is not None:
            query = query.where(APIKey.id > after)
        rows = (await db.scalars(query.order_by(APIKey.id).limit(PAGE_SIZE + 1))).all()
        return {
            "keys": [_metadata(row) for row in rows[:PAGE_SIZE]],
            "next_cursor": rows[PAGE_SIZE - 1].id if len(rows) > PAGE_SIZE else None,
        }


async def issue_key(principal: Principal, roles: list[str]) -> dict:
    if (
        not isinstance(roles, list)
        or not roles
        or any(not isinstance(role, str) or role not in ALLOWED_ROLES for role in roles)
    ):
        raise ServiceError(422, "invalid_roles", "Explicit supported roles required")
    async with get_session_factory()() as db, db.begin():
        await _authorize(db, principal, lock=True)
        active = (
            await db.scalars(
                select(APIKey.id).where(
                    APIKey.tenant_id == principal.tenant_id,
                    APIKey.revoked.is_(False),
                )
            )
        ).all()
        if len(active) >= MAX_ACTIVE_KEYS:
            raise ServiceError(409, "active_key_limit", "Tenant active key limit reached")
        plaintext = "dxs_" + secrets.token_urlsafe(32)
        key = APIKey(
            id=str(uuid4()),
            tenant_id=principal.tenant_id,
            key_hash=hash_key(plaintext),
            roles=sorted(set(roles)),
            revoked=False,
        )
        db.add(key)
        await db.flush()
        response = {**_metadata(key), "api_key": plaintext}
    # Return only after commit: a failed transaction must not issue a usable key.
    return response


async def revoke_key(principal: Principal, key_id: str) -> dict:
    async with get_session_factory()() as db, db.begin():
        await _authorize(db, principal, lock=True)
        target = await db.scalar(
            select(APIKey).where(
                APIKey.tenant_id == principal.tenant_id,
                APIKey.id == key_id,
            )
        )
        if target is None:
            raise ServiceError(404, "not_found", "API key not found")
        if not target.revoked and "admin" in target.roles:
            active = (
                await db.scalars(
                    select(APIKey).where(
                        APIKey.tenant_id == principal.tenant_id,
                        APIKey.revoked.is_(False),
                    )
                )
            ).all()
            if sum("admin" in key.roles for key in active) <= 1:
                raise ServiceError(409, "last_admin_key", "Cannot revoke the last active admin key")
        target.revoked = True
        return _metadata(target)
