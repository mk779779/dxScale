"""Trusted, digest-pinned immutable agent registry."""

import re
from uuid import uuid4

from sqlalchemy import select

from dxscale.contracts.capabilities import validate_capabilities
from dxscale.db.models import Agent, AgentVersion, Session, Tenant
from dxscale.db.session import get_session_factory
from dxscale.services.errors import ServiceError
from dxscale.settings import get_settings


async def create_agent(tenant_id: str, name: str) -> dict:
    async with get_session_factory()() as db, db.begin():
        agent = Agent(id=str(uuid4()), tenant_id=tenant_id, name=name)
        db.add(agent)
        return {"id": agent.id, "agent_id": agent.id, "name": name}


async def publish_version(
    tenant_id: str,
    agent_id: str,
    image: str,
    entrypoint: list[str],
    allowed_tools: list[str],
    manifest: dict | None = None,
) -> dict:
    if manifest is not None and not isinstance(manifest, dict):
        raise ServiceError(422, "invalid_manifest", "Manifest must be an object")
    try:
        validate_capabilities((manifest or {}).get("capabilities", []))
    except ValueError:
        raise ServiceError(
            422, "invalid_capabilities", "Unsupported or malformed capability list"
        ) from None
    if (
        not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", image)
        or image not in get_settings().approved_agent_images
    ):
        raise ServiceError(
            422, "unapproved_image", "Image must be an operator-approved sha256 digest"
        )
    if not entrypoint or any(not x or "\x00" in x for x in entrypoint):
        raise ServiceError(422, "invalid_entrypoint", "Entrypoint must contain nonempty arguments")
    async with get_session_factory()() as db, db.begin():
        agent = await db.scalar(
            select(Agent).where(Agent.id == agent_id, Agent.tenant_id == tenant_id)
        )
        if agent is None:
            raise ServiceError(404, "not_found", "Agent not found")
        tenant = await db.get(Tenant, tenant_id)
        if not set(allowed_tools).issubset(tenant.allowed_tools):
            raise ServiceError(403, "tool_policy", "Requested tools exceed tenant policy")
        version = AgentVersion(
            id=str(uuid4()),
            tenant_id=tenant_id,
            agent_id=agent_id,
            image=image,
            entrypoint=entrypoint,
            allowed_tools=allowed_tools,
            manifest=manifest or {},
        )
        db.add(version)
        return {
            "id": version.id,
            "agent_version_id": version.id,
            "agent_id": agent_id,
            "image": image,
            "entrypoint": entrypoint,
            "allowed_tools": allowed_tools,
        }


async def create_session(tenant_id: str) -> dict:
    session_id = str(uuid4())
    async with get_session_factory()() as db, db.begin():
        session = Session(
            id=session_id, tenant_id=tenant_id, workspace_key=f"{tenant_id}/{session_id}"
        )
        db.add(session)
        return {"id": session_id, "session_id": session_id, "workspace_key": session.workspace_key}
