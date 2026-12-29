"""Transactional Temporal delivery. Run admission never calls Temporal directly."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.orm import aliased
from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.exceptions import WorkflowAlreadyStartedError

from dxscale.contracts.execution import ExecutionResult, RunReference
from dxscale.db.models import Outbox, Run
from dxscale.db.session import get_session_factory
from dxscale.services.errors import ServiceError
from dxscale.services.runs import finish_run
from dxscale.settings import get_settings

logger = logging.getLogger(__name__)
RPC_TIMEOUT = timedelta(seconds=15)


async def deliver(client: Client, item: Outbox) -> None:
    """External operation is safe to repeat after a process/commit failure."""
    workflow_id = f"run/{item.run_id}"
    if item.kind == "start":
        try:
            await client.start_workflow(
                "dxscale.run.v1",
                RunReference(tenant_id=item.tenant_id, run_id=item.run_id),
                id=workflow_id,
                task_queue=get_settings().temporal_task_queue,
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                rpc_timeout=RPC_TIMEOUT,
            )
        except WorkflowAlreadyStartedError:
            # Includes a completed workflow: never create a second execution.
            pass
    elif item.kind == "cancel":
        await client.get_workflow_handle(workflow_id).cancel(rpc_timeout=RPC_TIMEOUT)
    else:
        raise ValueError(f"Unsupported outbox operation: {item.kind}")


async def dispatch_once(client: Client, *, session_factory=None) -> bool:
    """Claim one ready row and retain the lock until its outcome is committed.

    SKIP LOCKED permits multiple dispatchers. The bounded RPC occurs inside the
    transaction so a crashed dispatcher releases its claim automatically. A cancel
    cannot overtake the corresponding committed start delivery.
    """
    factory = session_factory or get_session_factory()
    now = datetime.now(UTC)
    start = aliased(Outbox)
    start_delivered = exists(
        select(start.id).where(
            start.tenant_id == Outbox.tenant_id,
            start.run_id == Outbox.run_id,
            start.kind == "start",
            start.delivered_at.is_not(None),
        )
    )
    async with factory() as db, db.begin():
        item = await db.scalar(
            select(Outbox)
            .where(
                Outbox.delivered_at.is_(None),
                Outbox.available_at <= now,
                or_(Outbox.kind != "cancel", start_delivered),
            )
            .order_by(Outbox.available_at, Outbox.id)
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if item is None:
            return False
        item.attempts += 1
        try:
            run = await db.scalar(
                select(Run).where(
                    and_(
                        Run.id == item.run_id,
                        Run.tenant_id == item.tenant_id,
                    )
                )
            )
            if run is None:
                raise RuntimeError("outbox run is missing")
            # Terminal cancellation is already satisfied. Starting a terminal
            # run cannot happen in normal admission but is unnecessary on repair.
            if run.status not in {"completed", "failed", "cancelled"}:
                await deliver(client, item)
            item.delivered_at = datetime.now(UTC)
            item.last_error = None
        except Exception as exc:  # noqa: BLE001 — persist delivery failures for retry
            # Store only a class name: dependency exception messages can contain
            # connection credentials or private payloads.
            item.last_error = type(exc).__name__
            item.available_at = datetime.now(UTC) + timedelta(
                seconds=min(300, 2 ** min(item.attempts, 9))
            )
            logger.warning(
                "outbox delivery deferred",
                extra={
                    "outbox_id": item.id,
                    "attempt": item.attempts,
                    "error_type": type(exc).__name__,
                },
            )
    return True


async def reap_expired_admissions(*, session_factory=None) -> int:
    """Release expired unclaimed admissions even when Temporal is unavailable.

    The read transaction is closed before finalization acquires admission locks.
    finish_run rechecks eligibility under its run lock, fencing worker-claim races.
    """
    factory = session_factory or get_session_factory()
    async with factory() as db:
        candidates = (
            await db.execute(
                select(Run.tenant_id, Run.id, Run.created_at, Run.limits).where(
                    Run.status == "queued",
                    Run.execution_attempt_token.is_(None),
                )
            )
        ).all()
    now = datetime.now(UTC)
    expired = 0
    for tenant_id, run_id, created_at, limits in candidates:
        # SQLite's test adapter returns naive UTC datetimes.
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        if created_at + timedelta(seconds=limits["timeout_seconds"]) > now:
            continue
        try:
            await finish_run(
                tenant_id,
                run_id,
                ExecutionResult(
                    status="failed",
                    error_code="admission_deadline_exceeded",
                ),
            )
            expired += 1
        except ServiceError as exc:
            if exc.code not in {"expiry_race", "terminal_run", "stale_execution"}:
                raise
    return expired


async def run_dispatcher() -> None:
    settings = get_settings()
    client = None
    while True:
        await reap_expired_admissions()
        if client is None:
            try:
                client = await asyncio.wait_for(
                    Client.connect(
                        settings.temporal_address,
                        namespace=settings.temporal_namespace,
                        data_converter=pydantic_data_converter,
                    ),
                    timeout=RPC_TIMEOUT.total_seconds(),
                )
            except Exception as exc:  # noqa: BLE001 — dependency outage must not stop expiry
                logger.warning(
                    "Temporal connection deferred",
                    extra={
                        "error_type": type(exc).__name__,
                    },
                )
                await asyncio.sleep(settings.outbox_poll_seconds)
                continue
        if not await dispatch_once(client):
            await asyncio.sleep(settings.outbox_poll_seconds)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_dispatcher())


if __name__ == "__main__":
    main()
