"""Bounded, tenant-scoped read projections for the developer console."""

import asyncio
from contextlib import suppress

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import func, select

from dxscale.db.models import Agent, AgentVersion, Artifact, Run, Session, Tenant
from dxscale.db.session import get_session_factory
from dxscale.execution.artifacts import S3ReportStore
from dxscale.services import registry
from dxscale.services.auth import Principal
from dxscale.services.errors import ServiceError
from dxscale.services.runs import _public_result, _view

STATES = ("queued", "running", "completed", "failed", "cancelled")
TASK_PREVIEW_LENGTH = 200
RECENT_RUN_LIMIT = 10
ARTIFACT_MAX_BYTES = 8 * 1024 * 1024
ARTIFACT_TIMEOUT_SECONDS = 30


async def _resource(db, model, tenant_id, resource_id):
    row = await db.scalar(select(model).where(model.tenant_id == tenant_id, model.id == resource_id))
    if row is None:
        raise ServiceError(404, "not_found", "Resource not found")
    return row


async def _page(db, query, model, tenant_id, limit, after, project):
    if after is not None:
        # A cursor is an existing resource in this tenant and the current filtered collection.
        cursor = await db.scalar(query.where(model.id == after).limit(1))
        if cursor is None:
            raise ServiceError(422, "invalid_cursor", "Cursor is not in this collection")
        query = query.where(model.id < after)
    rows = (await db.execute(query.order_by(model.id.desc()).limit(limit + 1))).all()
    return {
        "items": [project(row) for row in rows[:limit]],
        "next_cursor": rows[limit - 1][0].id if len(rows) > limit else None,
    }


def _agent_query(tenant_id):
    count = select(func.count()).where(
        AgentVersion.tenant_id == tenant_id, AgentVersion.agent_id == Agent.id
    ).correlate(Agent).scalar_subquery()
    return select(Agent, count).where(Agent.tenant_id == tenant_id, Agent.archived.is_(False))


def _agent(row):
    agent, count = row
    return {"id": agent.id, "name": agent.name, "version_count": count}


async def list_agents(tenant_id, *, limit=25, after=None, q=None):
    async with get_session_factory()() as db:
        query = _agent_query(tenant_id)
        if q:
            query = query.where(Agent.name.icontains(q, autoescape=True))
        return await _page(db, query, Agent, tenant_id, limit, after, _agent)


async def get_agent(tenant_id, agent_id):
    async with get_session_factory()() as db:
        row = (await db.execute(_agent_query(tenant_id).where(Agent.id == agent_id))).first()
        if row is None:
            raise ServiceError(404, "not_found", "Resource not found")
        return _agent(row)


def _version(row):
    version = row[0]
    result = {key: getattr(version, key) for key in (
        "id", "agent_id", "image", "entrypoint", "allowed_tools", "manifest"
    )}
    source_build = registry.version_source_build(version)
    if source_build is not None:
        result["source_build"] = source_build.model_dump()
        result["manifest"] = {
            key: value for key, value in version.manifest.items()
            if key != registry.SOURCE_BUILD_MANIFEST_KEY
        }
    return result


async def list_versions(tenant_id, agent_id, *, limit=25, after=None):
    async with get_session_factory()() as db:
        agent = await _resource(db, Agent, tenant_id, agent_id)
        if agent.archived:
            raise ServiceError(404, "not_found", "Resource not found")
        query = select(AgentVersion).where(
            AgentVersion.tenant_id == tenant_id, AgentVersion.agent_id == agent_id
        )
        return await _page(db, query, AgentVersion, tenant_id, limit, after, _version)


def _session_query(tenant_id):
    count = select(func.count()).where(
        Run.tenant_id == tenant_id, Run.session_id == Session.id
    ).correlate(Session).scalar_subquery()
    return select(Session, count).where(Session.tenant_id == tenant_id)


def _session(row):
    session, count = row
    return {"id": session.id, "agent_version_id": session.agent_version_id, "run_count": count}


async def list_sessions(tenant_id, *, limit=25, after=None):
    async with get_session_factory()() as db:
        return await _page(
            db, _session_query(tenant_id), Session, tenant_id, limit, after, _session
        )


async def get_session(tenant_id, session_id):
    async with get_session_factory()() as db:
        row = (await db.execute(_session_query(tenant_id).where(Session.id == session_id))).first()
        if row is None:
            raise ServiceError(404, "not_found", "Resource not found")
        return _session(row)


def _run_query(tenant_id):
    return select(Run, Agent.id, Agent.name).join(
        AgentVersion,
        (AgentVersion.id == Run.agent_version_id) & (AgentVersion.tenant_id == Run.tenant_id),
    ).join(
        Agent, (Agent.id == AgentVersion.agent_id) & (Agent.tenant_id == Run.tenant_id),
    ).where(Run.tenant_id == tenant_id)


def _run(row):
    run, agent_id, agent_name = row
    result = _public_result(run.result) or {}
    cost = result.get("cost_usd")
    return {
        "id": run.id, "agent_id": agent_id, "agent_name": agent_name,
        "agent_version_id": run.agent_version_id, "session_id": run.session_id,
        "status": run.status, "cancel_requested": run.cancel_requested,
        "created_at": run.created_at.isoformat() if run.created_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "task_preview": run.task[:TASK_PREVIEW_LENGTH],
        "cost_usd": cost,
        "cost_status": "unknown" if cost is None else "known",
    }


async def list_runs(tenant_id, *, limit=25, after=None, status=None, agent_id=None, session_id=None):
    async with get_session_factory()() as db:
        query = _run_query(tenant_id)
        if status is not None:
            query = query.where(Run.status == status)
        if agent_id is not None:
            query = query.where(Agent.id == agent_id)
        if session_id is not None:
            query = query.where(Run.session_id == session_id)
        return await _page(db, query, Run, tenant_id, limit, after, _run)


async def get_run(tenant_id, run_id):
    async with get_session_factory()() as db:
        row = (await db.execute(_run_query(tenant_id).where(Run.id == run_id))).first()
        if row is None:
            raise ServiceError(404, "not_found", "Resource not found")
        run, agent_id, agent_name = row
        return {
            **_view(run),
            "task": run.task,
            "limits": run.limits,
            "finished_at": run.finished_at.isoformat() if run.finished_at else None,
            "agent_id": agent_id,
            "agent_name": agent_name,
        }


def _artifact_bytes(object_key):
    # Run blocking SDK work off the event loop. The internal client has bounded
    # connect/read timeouts; this function owns cleanup even after request timeout.
    store = None
    body = None
    try:
        store = S3ReportStore.from_settings()
        result = store.client.get_object(Bucket=store.bucket, Key=object_key)
        body = result["Body"]
        if result.get("ContentLength", 0) > ARTIFACT_MAX_BYTES:
            raise ServiceError(413, "artifact_too_large", "Artifact exceeds download size limit")
        data = body.read(ARTIFACT_MAX_BYTES + 1)
        if len(data) > ARTIFACT_MAX_BYTES:
            raise ServiceError(413, "artifact_too_large", "Artifact exceeds download size limit")
        return data
    finally:
        if body is not None:
            with suppress(Exception):
                body.close()
        if store is not None:
            with suppress(Exception):
                store.client.close()


async def download_artifact(tenant_id, run_id, artifact_id):
    async with get_session_factory()() as db:
        artifact = await db.scalar(select(Artifact).where(
            Artifact.tenant_id == tenant_id, Artifact.run_id == run_id, Artifact.id == artifact_id,
        ))
        if artifact is None:
            raise ServiceError(404, "not_found", "Resource not found")
        if not artifact.object_key.startswith(f"{tenant_id}/{run_id}/") or (
            ".." in artifact.object_key.split("/")
        ):
            raise ServiceError(403, "artifact_scope", "Artifact object is outside run scope")
        if artifact.size_bytes > ARTIFACT_MAX_BYTES:
            raise ServiceError(413, "artifact_too_large", "Artifact exceeds download size limit")
        object_key, filename = artifact.object_key, artifact.filename
    try:
        data = await asyncio.wait_for(
            asyncio.to_thread(_artifact_bytes, object_key), timeout=ARTIFACT_TIMEOUT_SECONDS,
        )
    except ServiceError:
        raise
    except TimeoutError:
        raise ServiceError(504, "artifact_timeout", "Artifact download timed out") from None
    except (BotoCoreError, ClientError, OSError, ValueError, TypeError, KeyError):
        # Never expose SDK errors, endpoints, object keys or storage credentials.
        raise ServiceError(502, "artifact_unavailable", "Artifact download is unavailable") from None
    return data, filename


async def overview(principal: Principal):
    tenant_id = principal.tenant_id
    async with get_session_factory()() as db, db.begin():
        tenant = await db.get(Tenant, tenant_id)
        if tenant is None:
            raise ServiceError(401, "invalid_credentials", "Invalid API credentials")
        counts = {}
        for name, model in (("agents", Agent), ("versions", AgentVersion),
                            ("sessions", Session), ("runs", Run)):
            count = select(func.count()).select_from(model).where(model.tenant_id == tenant_id)
            if model is Agent:
                count = count.where(Agent.archived.is_(False))
            counts[name] = await db.scalar(count)
        states = dict((await db.execute(
            select(Run.status, func.count()).where(Run.tenant_id == tenant_id).group_by(Run.status)
        )).all())
        recent = (await db.execute(_run_query(tenant_id).order_by(
            Run.created_at.desc(), Run.id.desc()
        ).limit(RECENT_RUN_LIMIT))).all()
        return {
            "tenant": {
                "id": tenant.id, "name": tenant.name, "roles": sorted(principal.roles),
                "active_runs": tenant.active_runs, "concurrency_limit": tenant.concurrency_limit,
                "budget_usd": str(tenant.budget_usd), "reserved_usd": str(tenant.reserved_usd),
                "spent_usd": str(tenant.spent_usd), "allowed_tools": tenant.allowed_tools,
            },
            "counts": counts, "run_states": {state: states.get(state, 0) for state in STATES},
            "recent_runs": [_run(row) for row in recent],
        }
