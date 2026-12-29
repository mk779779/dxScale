"""Read-only, tenant-scoped operator readiness and aggregate metrics.

No exception text, connection configuration, resource identifiers or task data
are projected. Dependency probes never launch workflows or write objects.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Security
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import func, select

from dxscale.db.models import Outbox, Run, Tenant
from dxscale.db.session import get_session_factory
from dxscale.services import auth
from dxscale.services.errors import ServiceError
from dxscale.settings import get_settings

AUTH_TIMEOUT_SECONDS = 2.0
PROBE_TIMEOUT_SECONDS = 2.0
METRICS_TIMEOUT_SECONDS = 2.0
RUN_STATES = ("queued", "running", "completed", "failed", "cancelled")
router = APIRouter(tags=["operations"])
bearer = HTTPBearer(auto_error=False)


async def operator(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(bearer)],
) -> auth.Principal:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise ServiceError(401, "unauthorized", "Bearer API key required")
    try:
        async with asyncio.timeout(AUTH_TIMEOUT_SECONDS):
            principal = await auth.authenticate(credentials.credentials)
    except ServiceError as exc:
        if exc.status_code == 401:
            raise ServiceError(401, "invalid_credentials", "Invalid API credentials") from None
        raise ServiceError(503, "operations_unavailable", "Operations unavailable") from None
    except Exception:  # noqa: BLE001 -- never project dependency exception details
        raise ServiceError(503, "operations_unavailable", "Operations unavailable") from None
    if "admin" not in principal.roles:
        raise ServiceError(403, "forbidden", "Tenant admin role required")
    return principal


async def probe_database() -> bool:
    async with get_session_factory()() as db:
        # Checks the metadata schema as well as connectivity, without reading data.
        await db.execute(select(Tenant.id).limit(0))
    return True


async def probe_temporal() -> bool:
    from temporalio.api.workflowservice.v1 import DescribeNamespaceRequest
    from temporalio.client import Client

    settings = get_settings()
    timeout = timedelta(seconds=PROBE_TIMEOUT_SECONDS)
    client = await Client.connect(
        settings.temporal_address,
        namespace=settings.temporal_namespace,
        lazy=True,
        connect_timeout=timeout,
    )
    if not await client.service_client.check_health(timeout=timeout):
        return False
    await client.workflow_service.describe_namespace(
        DescribeNamespaceRequest(namespace=settings.temporal_namespace),
        timeout=timeout,
    )
    return True


def _s3_bucket_probe() -> bool:
    import boto3
    from botocore.config import Config

    settings = get_settings()
    # Use the internal endpoint: public signing endpoint may intentionally be
    # unreachable from this service. Socket retries are disabled for this probe.
    client = boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint_url,
        aws_access_key_id=settings.s3_access_key_id,
        aws_secret_access_key=settings.s3_secret_access_key,
        region_name=settings.s3_region,
        config=Config(connect_timeout=0.5, read_timeout=0.5, retries={"total_max_attempts": 1}),
    )
    try:
        client.head_bucket(Bucket=settings.s3_bucket)
        return True
    finally:
        client.close()


# Keep at most one S3 call per event loop alive after an HTTP timeout: cancellation
# cannot interrupt synchronous boto3 DNS/credential resolution. Later probes reuse
# the outstanding task instead of accumulating background worker threads.
_s3_tasks: dict[asyncio.AbstractEventLoop, asyncio.Task] = {}


async def probe_s3() -> bool:
    loop = asyncio.get_running_loop()
    task = _s3_tasks.get(loop)
    if task is None:
        task = loop.create_task(asyncio.to_thread(_s3_bucket_probe))
        _s3_tasks[loop] = task

        def finished(done):
            _s3_tasks.pop(loop, None)
            if not done.cancelled():
                done.exception()  # Retrieve failures even if the HTTP caller timed out.

        task.add_done_callback(finished)
    return await asyncio.shield(task)


async def dependency_status(probe) -> str:
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            return "healthy" if await probe() else "unavailable"
    except TimeoutError:
        return "timeout"
    except Exception:  # noqa: BLE001 -- statuses only; no exception text in responses or logs
        return "unavailable"


@router.get("/readyz")
async def ready(principal: Annotated[auth.Principal, Depends(operator)]):
    statuses = await asyncio.gather(
        *(dependency_status(probe) for probe in (probe_database, probe_temporal, probe_s3))
    )
    healthy = all(status == "healthy" for status in statuses)
    return JSONResponse(
        {
            "status": "ready" if healthy else "not_ready",
            "dependencies": dict(
                zip(("database", "temporal", "object_store"), statuses, strict=True)
            ),
        },
        status_code=200 if healthy else 503,
        headers={"Cache-Control": "no-store"},
    )


def _age(timestamp: datetime | None, now: datetime) -> float:
    if timestamp is None:
        return 0.0
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=UTC)
    return max(0.0, (now - timestamp).total_seconds())


async def collect_metrics(tenant_id: str, *, session_factory=None) -> dict:
    """All aggregation is performed by SQL with explicit identity-derived filters."""
    factory = session_factory or get_session_factory()
    async with factory() as db, db.begin():
        # A single statement gives a consistent snapshot without a long transaction
        # or any write/row lock. Scalar subqueries are indexed by tenant identity.
        columns = [
            Tenant.active_runs,
            Tenant.concurrency_limit,
            Tenant.budget_usd,
            Tenant.reserved_usd,
            Tenant.spent_usd,
        ]
        columns.extend(
            select(func.count())
            .select_from(Run)
            .where(
                Run.tenant_id == tenant_id,
                Run.status == status,
            )
            .scalar_subquery()
            .label(f"runs_{status}")
            for status in RUN_STATES
        )
        columns.extend(
            select(func.min(Run.created_at))
            .where(
                Run.tenant_id == tenant_id,
                Run.status == status,
            )
            .scalar_subquery()
            .label(f"oldest_{status}")
            for status in ("queued", "running")
        )
        pending = (Outbox.tenant_id == tenant_id, Outbox.delivered_at.is_(None))
        columns.extend(
            [
                select(func.count())
                .select_from(Outbox)
                .where(*pending)
                .scalar_subquery()
                .label("outbox_pending"),
                select(func.count())
                .select_from(Outbox)
                .where(*pending, Outbox.last_error.is_not(None))
                .scalar_subquery()
                .label("outbox_errors"),
                select(func.min(Outbox.created_at))
                .where(*pending)
                .scalar_subquery()
                .label("outbox_oldest"),
            ]
        )
        row = (
            (await db.execute(select(*columns).where(Tenant.id == tenant_id)))
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise ServiceError(404, "not_found", "Tenant not found")
        now = datetime.now(UTC)
        return {
            "runs": {state: row[f"runs_{state}"] for state in RUN_STATES},
            "oldest_run_age_seconds": {
                state: _age(row[f"oldest_{state}"], now) for state in ("queued", "running")
            },
            "outbox_pending": row["outbox_pending"],
            "outbox_errors": row["outbox_errors"],
            "outbox_oldest_age_seconds": _age(row["outbox_oldest"], now),
            "active_runs": row["active_runs"],
            "concurrency_limit": row["concurrency_limit"],
            "budget_usd": row["budget_usd"],
            "reserved_usd": row["reserved_usd"],
            "spent_usd": row["spent_usd"],
        }


def prometheus_metrics(metrics: dict) -> str:
    lines = []

    def emit(name, description, values):
        lines.extend((f"# HELP {name} {description}", f"# TYPE {name} gauge"))
        for labels, value in values:
            # Labels come exclusively from fixed enums, never database/task values.
            number = Decimal(str(value))
            if not number.is_finite() or number < 0:
                raise ValueError("Invalid aggregate")
            lines.append(f"{name}{labels} {number}")

    emit(
        "dxscale_runs",
        "Retained runs by domain status for the authenticated tenant.",
        [(f'{{status="{state}"}}', metrics["runs"][state]) for state in RUN_STATES],
    )
    emit(
        "dxscale_oldest_run_age_seconds",
        "Age since admission of oldest active run; zero when empty.",
        [
            (f'{{status="{state}"}}', metrics["oldest_run_age_seconds"][state])
            for state in ("queued", "running")
        ],
    )
    for field, description in (
        ("outbox_pending", "Undelivered outbox rows."),
        ("outbox_errors", "Undelivered outbox rows whose latest attempt failed."),
        (
            "outbox_oldest_age_seconds",
            "Age since creation of oldest undelivered outbox row; zero when empty.",
        ),
        ("active_runs", "Reserved active run capacity."),
        ("concurrency_limit", "Configured tenant concurrency limit."),
        ("budget_usd", "Configured tenant budget in USD."),
        ("reserved_usd", "Outstanding run budget reservations, including unknown-usage holds, in USD."),
        (
            "spent_usd",
            "Recorded tenant spend in USD; unknown usage remains reserved until reconciliation.",
        ),
    ):
        emit(f"dxscale_{field}", description, [("", metrics[field])])
    return "\n".join(lines) + "\n"


@router.get("/v1/operations/metrics", response_class=PlainTextResponse)
async def metrics(principal: Annotated[auth.Principal, Depends(operator)]):
    try:
        async with asyncio.timeout(METRICS_TIMEOUT_SECONDS):
            body = prometheus_metrics(await collect_metrics(principal.tenant_id))
    except Exception:  # noqa: BLE001 -- aggregate/DB failures must not expose diagnostics
        raise ServiceError(503, "metrics_unavailable", "Metrics unavailable") from None
    return PlainTextResponse(
        body, media_type="text/plain; version=0.0.4", headers={"Cache-Control": "no-store"}
    )
