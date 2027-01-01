"""Tenant-scoped run admission and worker state projections.

Lock order is tenant, session, run. All capacity and budget changes share the
same transaction as the run transition. No network calls occur in these transactions.
"""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import select

from dxscale.contracts.capabilities import COMPLETED_TURN_HISTORY, validate_capabilities
from dxscale.contracts.execution import (
    PLATFORM_EVENT_KEY_PREFIX,
    CompletedRunAuthority,
    ExecutionEvent,
    ExecutionLimits,
    ExecutionRequest,
    ExecutionResult,
)
from dxscale.db.models import Agent, AgentVersion, Artifact, Event, Outbox, Run, Session, Tenant
from dxscale.db.session import get_session_factory
from dxscale.services.errors import ServiceError

TERMINAL = {"completed", "failed", "cancelled"}


def _unknown_cost(document: dict) -> bool:
    # These top-level fields are server-owned projections, not agent result
    # fields. ExecutionResult forbids them on the wire. Free-form result.usage
    # must never influence accounting.
    return document.get("error_code") == "sdk_cost_unknown" or (
        document.get("cost_status") == "unknown"
        and document.get("cost_usd") is None
        and document.get("budget_reservation") == "held"
    )


def _public_result(document: dict | None, *, cost_known: bool = True) -> dict | None:
    if document is not None and (not cost_known or _unknown_cost(document)):
        return {
            **document,
            "cost_usd": None,
            "cost_status": "unknown",
            "budget_reservation": "held",
        }
    return document


def _missing():
    return ServiceError(404, "not_found", "Resource not found")


def _view(run: Run) -> dict:
    return {
        "id": run.id,
        "run_id": run.id,
        "session_id": run.session_id,
        "agent_version_id": run.agent_version_id,
        "status": run.status,
        "cancel_requested": run.cancel_requested,
        "result": _public_result(run.result),
        "created_at": run.created_at.isoformat() if run.created_at else None,
        "events_url": f"/v1/runs/{run.id}/events",
    }


async def _get(db, tenant_id, run_id, lock=False):
    stmt = select(Run).where(Run.tenant_id == tenant_id, Run.id == run_id)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    run = await db.scalar(stmt)
    if run is None:
        raise _missing()
    return run


async def _event(db, run, key, type_, payload, schema_version=1):
    old = await db.scalar(select(Event).where(Event.run_id == run.id, Event.event_key == key))
    if old:
        if old.type != type_ or old.payload != payload or old.schema_version != schema_version:
            raise ServiceError(409, "event_conflict", "Event key reused with different content")
        return
    run.event_sequence += 1
    db.add(
        Event(
            tenant_id=run.tenant_id,
            run_id=run.id,
            sequence=run.event_sequence,
            event_key=key,
            type=type_,
            payload=payload,
            schema_version=schema_version,
        )
    )


async def create_run(
    tenant_id: str,
    session_id: str,
    agent_version_id: str,
    task: str,
    limits: ExecutionLimits | dict,
    idempotency_key: str,
) -> dict:
    limits = ExecutionLimits.model_validate(limits)
    if not idempotency_key or len(idempotency_key) > 200:
        raise ServiceError(
            422, "invalid_idempotency_key", "Idempotency-Key must contain 1–200 characters"
        )
    body = {
        "session_id": session_id,
        "agent_version_id": agent_version_id,
        "task": task,
        "limits": limits.model_dump(mode="json"),
    }
    fingerprint = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    async with get_session_factory()() as db, db.begin():
        tenant = await db.scalar(select(Tenant).where(Tenant.id == tenant_id).with_for_update())
        if tenant is None:
            raise _missing()
        previous = await db.scalar(
            select(Run).where(Run.tenant_id == tenant_id, Run.idempotency_key == idempotency_key)
        )
        if previous:
            if previous.fingerprint != fingerprint:
                raise ServiceError(
                    409,
                    "idempotency_conflict",
                    "Idempotency-Key already used for a different request",
                )
            return _view(previous)
        session = await db.scalar(
            select(Session)
            .where(Session.id == session_id, Session.tenant_id == tenant_id)
            .with_for_update()
        )
        version = await db.scalar(
            select(AgentVersion).join(Agent).where(
                AgentVersion.id == agent_version_id, AgentVersion.tenant_id == tenant_id,
                Agent.archived.is_(False),
            )
        )
        if session is None or version is None:
            raise _missing()
        if session.agent_version_id and session.agent_version_id != agent_version_id:
            raise ServiceError(
                409, "session_version_conflict", "Session is pinned to a different agent version"
            )
        session.agent_version_id = agent_version_id
        if not set(version.allowed_tools).issubset(tenant.allowed_tools):
            raise ServiceError(
                403, "tool_policy", "Agent tools no longer permitted by tenant policy"
            )
        ceiling = ExecutionLimits.model_validate(version.manifest.get("limits", {}))
        for field in ("timeout_seconds", "memory_mb", "cpus", "max_cost_usd", "pids_limit"):
            if getattr(limits, field) > getattr(ceiling, field):
                raise ServiceError(422, "version_limit", "Run limits exceed published agent limits")
        active = await db.scalar(
            select(Run.id).where(
                Run.session_id == session_id,
                Run.tenant_id == tenant_id,
                Run.status.in_(["queued", "running"]),
            )
        )
        if active:
            raise ServiceError(409, "session_busy", "Session already has an active run")
        reservation = Decimal(str(limits.max_cost_usd))
        if tenant.active_runs >= tenant.concurrency_limit:
            raise ServiceError(429, "concurrency_limit", "Tenant concurrent run limit reached")
        if tenant.spent_usd + tenant.reserved_usd + reservation > tenant.budget_usd:
            raise ServiceError(429, "budget_limit", "Tenant budget cannot cover reservation")
        run = Run(
            id=str(uuid4()),
            tenant_id=tenant_id,
            session_id=session_id,
            agent_version_id=agent_version_id,
            status="queued",
            task=task,
            limits=limits.model_dump(mode="json"),
            idempotency_key=idempotency_key,
            fingerprint=fingerprint,
            reserved_usd=reservation,
            event_sequence=0,
            cancel_requested=False,
        )
        tenant.active_runs += 1
        tenant.reserved_usd += reservation
        db.add(run)
        await db.flush()
        await _event(db, run, "platform:queued", "run.queued", {})
        db.add(Outbox(id=str(uuid4()), tenant_id=tenant_id, run_id=run.id, kind="start"))
        return _view(run)


async def get_run(tenant_id: str, run_id: str) -> dict:
    async with get_session_factory()() as db:
        return _view(await _get(db, tenant_id, run_id))


async def load_execution_request(tenant_id: str, run_id: str) -> ExecutionRequest:
    async with get_session_factory()() as db:
        run = await _get(db, tenant_id, run_id)
        version = await db.scalar(
            select(AgentVersion).where(
                AgentVersion.id == run.agent_version_id, AgentVersion.tenant_id == tenant_id
            )
        )
        session = await db.scalar(
            select(Session).where(Session.id == run.session_id, Session.tenant_id == tenant_id)
        )
        tenant = await db.get(Tenant, tenant_id)
        if not set(version.allowed_tools).issubset(tenant.allowed_tools):
            raise ServiceError(403, "tool_policy", "Agent tools exceed current tenant policy")
        authority = None
        try:
            if not isinstance(version.manifest, dict):
                raise TypeError("Invalid stored manifest")
            capabilities = validate_capabilities(version.manifest.get("capabilities", []))
        except (ValueError, TypeError):
            raise ServiceError(
                409, "invalid_agent_capabilities", "Stored agent capabilities are invalid"
            ) from None
        if COMPLETED_TURN_HISTORY in capabilities:
            completed_ids = list(
                (
                    await db.scalars(
                        select(Run.id)
                        .where(
                            Run.tenant_id == tenant_id,
                            Run.session_id == run.session_id,
                            Run.status == "completed",
                            Run.id != run_id,
                            Run.agent_version_id == run.agent_version_id,
                        )
                        .order_by(Run.created_at, Run.id)
                        .limit(25)
                    )
                ).all()
            )
            overflowed = len(completed_ids) > 24
            authority = CompletedRunAuthority(
                tenant_id=tenant_id,
                session_id=run.session_id,
                agent_version_id=run.agent_version_id,
                completed_run_ids=[] if overflowed else completed_ids,
                overflowed=overflowed,
            )
        deadline = run.created_at.replace(tzinfo=UTC) + timedelta(
            seconds=run.limits["timeout_seconds"]
        )
        return ExecutionRequest(
            tenant_id=tenant_id,
            run_id=run_id,
            session_id=session.id,
            agent_version_id=version.id,
            image=version.image,
            entrypoint=version.entrypoint,
            task=run.task,
            limits=run.limits,
            deadline_at=deadline,
            workspace_key=session.workspace_key,
            sdk_session_id=session.sdk_session_id,
            allowed_tools=version.allowed_tools,
            completed_run_authority=authority,
        )


async def mark_running(
    tenant_id: str, run_id: str, execution_id: str, attempt_token: str | None = None
) -> bool:
    async with get_session_factory()() as db, db.begin():
        run = await _get(db, tenant_id, run_id, True)
        if run.status in TERMINAL:
            return False
        if run.execution_id and run.execution_id != execution_id:
            raise ServiceError(409, "execution_conflict", "Run is owned by another execution")
        if run.execution_attempt_token and not attempt_token:
            raise ServiceError(
                409, "stale_execution", "A fenced execution requires an attempt token"
            )
        run.execution_id = execution_id
        run.execution_attempt_token = attempt_token
        if run.cancel_requested:
            return False
        run.status = "running"
        await _event(db, run, "platform:running", "run.running", {})
        return True


def _fence(run: Run, attempt_token: str | None):
    if run.execution_attempt_token != attempt_token:
        raise ServiceError(409, "stale_execution", "Execution attempt no longer owns this run")


async def append_execution_event(
    tenant_id: str, run_id: str, event: ExecutionEvent, *, attempt_token: str | None = None
):
    if event.event_key.startswith(PLATFORM_EVENT_KEY_PREFIX):
        raise ServiceError(422, "reserved_event_key", "Reserved platform event key")
    async with get_session_factory()() as db, db.begin():
        run = await _get(db, tenant_id, run_id, True)
        _fence(run, attempt_token)
        if run.status in TERMINAL:
            # Exact producer retries are harmless; new writes after terminal fail closed.
            old = await db.scalar(
                select(Event).where(Event.run_id == run.id, Event.event_key == event.event_key)
            )
            if (
                old
                and old.type == event.type
                and old.payload == event.payload
                and old.schema_version == event.schema_version
            ):
                return
            raise ServiceError(409, "terminal_run", "Run already finished")
        await _event(db, run, event.event_key, event.type, event.payload, event.schema_version)


async def finish_run(
    tenant_id: str,
    run_id: str,
    result: ExecutionResult,
    *,
    attempt_token: str | None = None,
    cost_known: bool = True,
):
    """Commit a terminal result; trusted workers may report unavailable metering.

    cost_known is an internal accounting assertion, never an execution-protocol
    field. False preserves the caller's terminal reason and holds its reservation
    pending separately reviewed reconciliation, without inventing actual spend.
    """
    if type(cost_known) is not bool:
        raise ValueError("cost_known must be a boolean")
    result = ExecutionResult.model_validate(result)
    async with get_session_factory()() as db, db.begin():
        tenant = await db.scalar(select(Tenant).where(Tenant.id == tenant_id).with_for_update())
        # Same lock order as admission; read ID without acquiring a run lock first.
        existing = await _get(db, tenant_id, run_id)
        session = await db.scalar(
            select(Session)
            .where(Session.id == existing.session_id, Session.tenant_id == tenant_id)
            .with_for_update()
        )
        run = await _get(db, tenant_id, run_id, True)
        _fence(run, attempt_token)
        if result.error_code == "admission_deadline_exceeded":
            deadline = run.created_at.replace(tzinfo=UTC) + timedelta(
                seconds=run.limits["timeout_seconds"]
            )
            if (
                run.status != "queued"
                or run.execution_attempt_token
                or datetime.now(UTC) < deadline
            ):
                raise ServiceError(
                    409, "expiry_race", "Run is no longer eligible for admission expiry"
                )
        document = _public_result(result.model_dump(mode="json"), cost_known=cost_known)
        unknown_cost = _unknown_cost(document)
        if unknown_cost and result.status == "completed":
            raise ServiceError(422, "unknown_cost", "Unknown usage cannot complete successfully")
        if run.status in TERMINAL:
            if run.result != document:
                raise ServiceError(409, "terminal_run", "Terminal result is immutable")
            return
        await _event(
            db,
            run,
            "platform:terminal",
            f"run.{result.status}",
            {
                "error_code": result.error_code,
                "cost_usd": None if unknown_cost else result.cost_usd,
                **(
                    {"cost_status": "unknown", "budget_reservation": "held"} if unknown_cost else {}
                ),
            },
        )
        run.status = result.status
        run.result = document
        run.finished_at = datetime.now(UTC)
        tenant.active_runs -= 1
        # An unknown bill is neither free nor a guessed charge. Keep the full
        # reservation after terminalization; admission continues counting it.
        # v1 has no reconciliation API: release only after a separately reviewed
        # accounting reconciliation, never by repeating this terminal commit.
        if not unknown_cost:
            tenant.reserved_usd -= run.reserved_usd
            tenant.spent_usd += Decimal(str(result.cost_usd))
        # An unmetered attempt is not an accepted continuation. Preserve the last
        # session pointer; this does not undo writes to the SDK's own transcript.
        if result.sdk_session_id and not unknown_cost:
            session.sdk_session_id = result.sdk_session_id


async def is_cancel_requested(tenant_id: str, run_id: str) -> bool:
    async with get_session_factory()() as db:
        return (await _get(db, tenant_id, run_id)).cancel_requested


async def cancel_run(tenant_id: str, run_id: str) -> dict:
    async with get_session_factory()() as db, db.begin():
        run = await _get(db, tenant_id, run_id, True)
        if run.status not in TERMINAL and not run.cancel_requested:
            run.cancel_requested = True
            await _event(db, run, "platform:cancel_requested", "run.cancel_requested", {})
            db.add(Outbox(id=str(uuid4()), tenant_id=tenant_id, run_id=run_id, kind="cancel"))
        return _view(run)


async def list_events(tenant_id: str, run_id: str, after: int = 0, limit: int = 500) -> list[dict]:
    async with get_session_factory()() as db:
        await _get(db, tenant_id, run_id)
        events = (
            await db.scalars(
                select(Event)
                .where(Event.tenant_id == tenant_id, Event.run_id == run_id, Event.sequence > after)
                .order_by(Event.sequence)
                .limit(min(limit, 1000))
            )
        ).all()
        return [
            {
                "sequence": e.sequence,
                "event_key": e.event_key,
                "type": e.type,
                "payload": e.payload,
                "schema_version": e.schema_version,
                "created_at": (
                    e.created_at.replace(tzinfo=e.created_at.tzinfo or UTC).isoformat()
                    if e.created_at else None
                ),
            }
            for e in events
        ]


async def list_artifacts(tenant_id: str, run_id: str) -> list[dict]:
    async with get_session_factory()() as db:
        await _get(db, tenant_id, run_id)
        rows = (
            await db.scalars(
                select(Artifact).where(Artifact.tenant_id == tenant_id, Artifact.run_id == run_id)
            )
        ).all()
        return [
            {
                "id": a.id,
                "filename": a.filename,
                "media_type": a.media_type,
                "size_bytes": a.size_bytes,
                "download_url": f"/v1/runs/{run_id}/artifacts/{a.id}",
            }
            for a in rows
        ]


async def get_artifact(tenant_id: str, run_id: str, artifact_id: str) -> str:
    import asyncio

    import boto3

    from dxscale.settings import get_settings

    async with get_session_factory()() as db:
        artifact = await db.scalar(
            select(Artifact).where(
                Artifact.id == artifact_id,
                Artifact.tenant_id == tenant_id,
                Artifact.run_id == run_id,
            )
        )
        if artifact is None:
            raise _missing()
        if not artifact.object_key.startswith(
            f"{tenant_id}/{run_id}/"
        ) or ".." in artifact.object_key.split("/"):
            raise ServiceError(403, "artifact_scope", "Artifact object is outside run scope")
        settings = get_settings()
        client = boto3.client(
            "s3",
            endpoint_url=settings.s3_public_endpoint_url or settings.s3_endpoint_url,
            aws_access_key_id=settings.s3_access_key_id,
            aws_secret_access_key=settings.s3_secret_access_key,
            region_name=settings.s3_region,
        )
        return await asyncio.to_thread(
            client.generate_presigned_url,
            "get_object",
            Params={"Bucket": settings.s3_bucket, "Key": artifact.object_key},
            ExpiresIn=settings.artifact_url_expiry_seconds,
        )


async def register_artifact(
    tenant_id: str,
    run_id: str,
    *,
    object_key: str,
    filename: str,
    media_type: str,
    size_bytes: int,
    attempt_token: str | None = None,
) -> dict:
    """Register a worker-uploaded S3 object only while its fenced run is active."""
    if not object_key.startswith(f"{tenant_id}/{run_id}/") or ".." in object_key.split("/"):
        raise ServiceError(403, "artifact_scope", "Artifact object is outside run scope")
    if size_bytes < 0 or not filename or len(filename) > 255:
        raise ServiceError(422, "artifact_metadata", "Invalid artifact metadata")
    async with get_session_factory()() as db, db.begin():
        run = await _get(db, tenant_id, run_id, True)
        _fence(run, attempt_token)
        previous = await db.scalar(
            select(Artifact).where(Artifact.run_id == run_id, Artifact.object_key == object_key)
        )
        if previous:
            if (previous.filename, previous.media_type, previous.size_bytes) != (
                filename,
                media_type,
                size_bytes,
            ):
                raise ServiceError(
                    409, "artifact_conflict", "Artifact key reused with different metadata"
                )
            return {"id": previous.id}
        if run.status in TERMINAL:
            raise ServiceError(409, "terminal_run", "Run already finished")
        artifact = Artifact(
            id=str(uuid4()),
            tenant_id=tenant_id,
            run_id=run_id,
            object_key=object_key,
            filename=filename,
            media_type=media_type,
            size_bytes=size_bytes,
        )
        db.add(artifact)
        return {"id": artifact.id}
