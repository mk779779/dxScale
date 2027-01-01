"""Trusted, digest-pinned immutable agent registry."""

import json
import re
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from dxscale.contracts.capabilities import validate_capabilities
from dxscale.contracts.execution import ExecutionLimits, PublishedImage
from dxscale.contracts.source_provenance import SourceBuildIdentity
from dxscale.db.models import Agent, AgentVersion, Session, Tenant
from dxscale.db.session import get_session_factory
from dxscale.services.errors import ServiceError
from dxscale.settings import get_settings

_SAMPLE_ID = "langgraph"
_SAMPLE_AGENT_NAME = "langgraph-sample"
SOURCE_BUILD_MANIFEST_KEY = "dxscale:source-build"
_PUBLISHED_IMAGE = TypeAdapter(PublishedImage)
_SAMPLE_LIMITS = ExecutionLimits(
    timeout_seconds=120, memory_mb=512, cpus=1, max_cost_usd=0.01, pids_limit=128
)


def _approved_image(image: str) -> bool:
    return (
        re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", image) is not None
        and image in get_settings().approved_agent_images
    )


def _require_approved_image(image: str) -> None:
    if not _approved_image(image):
        raise ServiceError(
            422, "unapproved_image", "Image must be an operator-approved sha256 digest"
        )


def _approved_sample_image(image: str) -> bool:
    try:
        _PUBLISHED_IMAGE.validate_python(image)
    except ValidationError:
        return False
    return _approved_image(image)


def _sample_agent_id(tenant_id: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"urn:dxscale:console-sample:{tenant_id}:{_SAMPLE_ID}")


def _source_version_id(tenant_id: str, agent_id: str, build_id: str) -> str:
    scope = json.dumps([tenant_id, agent_id, build_id], separators=(",", ":"))
    return str(uuid5(NAMESPACE_URL, f"urn:dxscale:source-build-version:{scope}"))


def version_source_build(version: AgentVersion) -> SourceBuildIdentity | None:
    if not isinstance(version.manifest, dict):
        return None
    record = version.manifest.get(SOURCE_BUILD_MANIFEST_KEY)
    if record is None:
        return None
    try:
        source_build = SourceBuildIdentity.model_validate(record)
    except ValidationError:
        return None
    # Older image versions could store this key as ordinary manifest metadata.
    if (
        version.id == _source_version_id(version.tenant_id, version.agent_id, source_build.build_id)
        and source_build.matches_image(version.image)
    ):
        return source_build
    return None


async def _lock_tenant(db: AsyncSession, tenant_id: str) -> None:
    tenant = await db.scalar(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update())
    if tenant is None:
        raise ServiceError(404, "not_found", "Resource not found")


async def _agent_id_by_name(db: AsyncSession, tenant_id: str, name: str) -> str | None:
    return await db.scalar(select(Agent.id).where(Agent.tenant_id == tenant_id, Agent.name == name))


def _sample_name_conflict() -> ServiceError:
    return ServiceError(409, "sample_name_conflict", "An agent already uses the sample name")


async def create_agent(tenant_id: str, name: str) -> dict:
    async with get_session_factory()() as db, db.begin():
        await _lock_tenant(db, tenant_id)
        existing = await _agent_id_by_name(db, tenant_id, name)
        if existing is not None:
            if name == _SAMPLE_AGENT_NAME and existing == str(_sample_agent_id(tenant_id)):
                raise _sample_name_conflict()
            raise ServiceError(409, "agent_name_conflict", "An agent already uses this name")
        agent = Agent(id=str(uuid4()), tenant_id=tenant_id, name=name)
        db.add(agent)
        return {"id": agent.id, "agent_id": agent.id, "name": name}


async def _owned_agent(db: AsyncSession, tenant_id: str, agent_id: str) -> Agent:
    agent = await db.scalar(select(Agent).where(Agent.tenant_id == tenant_id, Agent.id == agent_id))
    if agent is None:
        raise ServiceError(404, "not_found", "Agent not found")
    return agent


def _require_active_agent(agent: Agent) -> None:
    if agent.archived:
        raise ServiceError(404, "not_found", "Agent not found")


async def rename_agent(tenant_id: str, agent_id: str, name: str) -> dict:
    async with get_session_factory()() as db, db.begin():
        await _lock_tenant(db, tenant_id)
        agent = await _owned_agent(db, tenant_id, agent_id)
        _require_active_agent(agent)
        existing = await _agent_id_by_name(db, tenant_id, name)
        if existing is not None and existing != agent.id:
            raise ServiceError(409, "agent_name_conflict", "An agent already uses this name")
        agent.name = name
        return {"id": agent.id, "agent_id": agent.id, "name": agent.name}


async def archive_agent(tenant_id: str, agent_id: str) -> None:
    async with get_session_factory()() as db, db.begin():
        # Run admission takes the same lock so it cannot race a deletion.
        await _lock_tenant(db, tenant_id)
        agent = await _owned_agent(db, tenant_id, agent_id)
        agent.archived = True


async def publish_version(
    tenant_id: str,
    agent_id: str,
    image: str,
    entrypoint: list[str],
    allowed_tools: list[str],
    manifest: dict | None = None,
    *,
    source_build: SourceBuildIdentity | None = None,
) -> dict:
    if manifest is not None and not isinstance(manifest, dict):
        raise ServiceError(422, "invalid_manifest", "Manifest must be an object")
    try:
        validate_capabilities((manifest or {}).get("capabilities", []))
    except ValueError:
        raise ServiceError(
            422, "invalid_capabilities", "Unsupported or malformed capability list"
        ) from None
    _require_approved_image(image)
    if not entrypoint or any(not x or "\x00" in x for x in entrypoint):
        raise ServiceError(422, "invalid_entrypoint", "Entrypoint must contain nonempty arguments")
    async with get_session_factory()() as db, db.begin():
        await _lock_tenant(db, tenant_id)
        _require_active_agent(await _owned_agent(db, tenant_id, agent_id))
        tenant = await db.get(Tenant, tenant_id)
        if not set(allowed_tools).issubset(tenant.allowed_tools):
            raise ServiceError(403, "tool_policy", "Requested tools exceed tenant policy")
        version = AgentVersion(
            tenant_id=tenant_id,
            agent_id=agent_id,
            image=image,
            entrypoint=entrypoint,
            allowed_tools=allowed_tools,
            manifest=manifest or {},
        )
        if source_build is None:
            version.id = str(uuid4())
            db.add(version)
        else:
            await _publish_source_version(db, version, source_build)
        response = {
            "id": version.id,
            "agent_version_id": version.id,
            "agent_id": agent_id,
            "image": image,
            "entrypoint": entrypoint,
            "allowed_tools": allowed_tools,
        }
        if source_build is not None:
            response["source_build"] = source_build.model_dump()
        return response


async def _publish_source_version(
    db: AsyncSession, version: AgentVersion, source_build: SourceBuildIdentity,
) -> None:
    if SOURCE_BUILD_MANIFEST_KEY in version.manifest:
        raise ServiceError(422, "invalid_manifest", "The source build manifest key is reserved")
    if not source_build.matches_image(version.image):
        raise ServiceError(422, "source_digest_mismatch", "The source build and image digests differ")

    version.id = _source_version_id(version.tenant_id, version.agent_id, source_build.build_id)
    version.manifest = {**version.manifest, SOURCE_BUILD_MANIFEST_KEY: source_build.model_dump()}
    approved = any(
        binding.workspace_id == version.tenant_id
        and binding.image == version.image
        and binding.source_build == source_build
        for binding in get_settings().approved_source_builds
    )
    if approved:
        insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else postgres_insert
        # The version primary key arbitrates concurrent publications across API processes.
        await db.execute(insert(AgentVersion).values(
            id=version.id,
            tenant_id=version.tenant_id,
            agent_id=version.agent_id,
            image=version.image,
            entrypoint=version.entrypoint,
            allowed_tools=version.allowed_tools,
            manifest=version.manifest,
        ).on_conflict_do_nothing(index_elements=[AgentVersion.id]))

    previous = await db.scalar(select(AgentVersion).where(
        AgentVersion.id == version.id,
        AgentVersion.tenant_id == version.tenant_id,
        AgentVersion.agent_id == version.agent_id,
    ))
    if previous is not None and (
        previous.image != version.image
        or previous.entrypoint != version.entrypoint
        or previous.allowed_tools != version.allowed_tools
        or json.dumps(previous.manifest, sort_keys=True)
        != json.dumps(version.manifest, sort_keys=True)
    ):
        raise ServiceError(409, "source_build_conflict", "Build ID used for a different publication")
    if not approved:
        raise ServiceError(422, "unapproved_source_build", "Source build lacks an operator binding")
    if previous is None:
        raise ServiceError(409, "source_build_conflict", "Build ID used for a different publication")


async def _sample_is_deployed(
    db: AsyncSession, tenant_id: str, agent_id: str, version_id: str,
) -> bool:
    version = await db.scalar(select(AgentVersion.id).where(
        AgentVersion.tenant_id == tenant_id,
        AgentVersion.agent_id == agent_id,
        AgentVersion.id == version_id,
    ))
    return version is not None


async def list_samples(tenant_id: str) -> dict:
    image = get_settings().console_sample_image
    if not image or not _approved_sample_image(image):
        return {"items": []}

    sample_agent = _sample_agent_id(tenant_id)
    agent_id = str(sample_agent)
    version_id = str(uuid5(sample_agent, image))
    async with get_session_factory()() as db:
        agent = await db.get(Agent, agent_id)
        if agent is not None and agent.tenant_id == tenant_id and agent.archived:
            return {"items": []}
        deployed = await _sample_is_deployed(db, tenant_id, agent_id, version_id)

    return {"items": [{
        "id": _SAMPLE_ID,
        "name": "LangGraph sample",
        "description": "Add two numbers locally with a LangGraph tool.",
        "example_task": '{"a":2,"b":40}',
        "limits": _SAMPLE_LIMITS.model_dump(mode="json"),
        "agent_id": agent_id if deployed else None,
        "agent_version_id": version_id if deployed else None,
    }]}


async def deploy_sample(tenant_id: str, sample_id: str) -> dict:
    image = get_settings().console_sample_image
    if sample_id != _SAMPLE_ID or not image:
        raise ServiceError(404, "not_found", "Sample not found")
    if not _approved_sample_image(image):
        raise ServiceError(422, "unapproved_image", "Sample image must be an operator-approved sha256 digest")

    sample_agent = _sample_agent_id(tenant_id)
    agent_id = str(sample_agent)
    version_id = str(uuid5(sample_agent, image))
    deployment = {"agent_id": agent_id, "agent_version_id": version_id}
    async with get_session_factory()() as db, db.begin():
        await _lock_tenant(db, tenant_id)
        agent = await db.get(Agent, agent_id)
        if agent is not None:
            if agent.tenant_id != tenant_id:
                raise _sample_name_conflict()
            _require_active_agent(agent)
        if await _sample_is_deployed(db, tenant_id, agent_id, version_id):
            return deployment

        if agent is None:
            if await _agent_id_by_name(db, tenant_id, _SAMPLE_AGENT_NAME) is not None:
                raise _sample_name_conflict()
            db.add(Agent(id=agent_id, tenant_id=tenant_id, name=_SAMPLE_AGENT_NAME))
            await db.flush()

        db.add(AgentVersion(
            id=version_id,
            tenant_id=tenant_id,
            agent_id=agent_id,
            image=image,
            entrypoint=["python", "/opt/agent/agent.py"],
            allowed_tools=[],
            manifest={"limits": _SAMPLE_LIMITS.model_dump(mode="json")},
        ))
    return deployment


async def create_session(tenant_id: str) -> dict:
    session_id = str(uuid4())
    async with get_session_factory()() as db, db.begin():
        session = Session(
            id=session_id, tenant_id=tenant_id, workspace_key=f"{tenant_id}/{session_id}"
        )
        db.add(session)
        return {"id": session_id, "session_id": session_id, "workspace_key": session.workspace_key}
