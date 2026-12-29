"""Operator-only organization/key provisioning; intentionally absent from HTTP APIs."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import secrets
from decimal import Decimal

from dxscale.db.models import APIKey, Tenant
from dxscale.db.session import get_session_factory

ROLES = {"admin", "deployer", "runner", "viewer"}


async def bootstrap(
    name: str,
    *,
    concurrency_limit: int = 4,
    budget_usd: Decimal = Decimal(100),
    roles: list[str] | None = None,
    allowed_tools: list[str] | None = None,
    session_factory=None,
) -> dict[str, str]:
    """Create a tenant and hashed key atomically, returning the secret exactly once."""
    roles = roles if roles is not None else ["admin", "deployer", "runner", "viewer"]
    if not name.strip() or len(name) > 255:
        raise ValueError("organization name must contain 1–255 characters")
    if concurrency_limit < 1 or not budget_usd.is_finite() or budget_usd < 0:
        raise ValueError("invalid concurrency or budget")
    if not roles or not set(roles) <= ROLES:
        raise ValueError("invalid API key roles")
    plaintext = "dxs_" + secrets.token_urlsafe(32)
    factory = session_factory or get_session_factory()
    async with factory() as db, db.begin():
        tenant = Tenant(
            name=name.strip(),
            concurrency_limit=concurrency_limit,
            budget_usd=budget_usd,
            allowed_tools=allowed_tools or [],
        )
        db.add(tenant)
        await db.flush()
        key = APIKey(
            tenant_id=tenant.id,
            key_hash=hashlib.sha256(plaintext.encode("utf-8")).hexdigest(),
            roles=sorted(set(roles)),
        )
        db.add(key)
        await db.flush()
        result = {"tenant_id": tenant.id, "key_id": key.id, "api_key": plaintext}
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True)
    parser.add_argument("--concurrency-limit", type=int, default=4)
    parser.add_argument("--budget-usd", type=Decimal, default=Decimal(100))
    parser.add_argument("--role", action="append", choices=sorted(ROLES), dest="roles")
    parser.add_argument("--allowed-tool", action="append", default=[], dest="allowed_tools")
    args = parser.parse_args()
    result = asyncio.run(bootstrap(**vars(args)))
    # This is the explicit operator credential handoff, never a service log.
    print(json.dumps(result))


if __name__ == "__main__":
    main()
