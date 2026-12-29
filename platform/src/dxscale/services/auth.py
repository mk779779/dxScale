"""Opaque API keys: only SHA-256 digests are persisted."""

import hashlib
from dataclasses import dataclass

from sqlalchemy import select

from dxscale.db.models import APIKey
from dxscale.db.session import get_session_factory
from dxscale.services.errors import ServiceError


def hash_key(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass(frozen=True)
class Principal:
    tenant_id: str
    roles: frozenset[str]
    key_id: str | None = None


async def authenticate(token: str) -> Principal:
    async with get_session_factory()() as db:
        key = await db.scalar(
            select(APIKey).where(APIKey.key_hash == hash_key(token), APIKey.revoked.is_(False))
        )
        if key is None:
            raise ServiceError(401, "invalid_credentials", "Invalid API credentials")
        return Principal(key.tenant_id, frozenset(key.roles), key_id=key.id)
