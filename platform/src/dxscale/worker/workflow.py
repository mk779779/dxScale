"""Deterministic orchestration. Only run references cross the history boundary."""

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, CancelledError, is_cancelled_exception

with workflow.unsafe.imports_passed_through():
    from dxscale.contracts.execution import RunReference


@workflow.defn(name="dxscale.run.v1")
class RunWorkflow:
    @workflow.run
    async def run(self, reference: RunReference) -> None:
        try:
            await workflow.execute_activity(
                "dxscale.execute.v1",
                reference,
                start_to_close_timeout=timedelta(days=1, minutes=5),
                schedule_to_close_timeout=timedelta(days=2),
                heartbeat_timeout=timedelta(seconds=30),
                cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
                retry_policy=RetryPolicy(initial_interval=timedelta(seconds=2), maximum_attempts=3),
            )
        except asyncio.CancelledError:
            await asyncio.shield(
                workflow.execute_activity(
                    "dxscale.cleanup.v1",
                    args=[reference, True],
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=RetryPolicy(maximum_attempts=5),
                )
            )
            raise
        except ActivityError as exc:
            cancelled = is_cancelled_exception(exc)
            await workflow.execute_activity(
                "dxscale.cleanup.v1",
                args=[reference, cancelled],
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=RetryPolicy(maximum_attempts=5),
            )

            if cancelled:
                raise CancelledError("Run execution cancelled") from exc
