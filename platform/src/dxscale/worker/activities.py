"""All private metadata, execution and event I/O lives in Activities."""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import time
from collections.abc import Awaitable, Callable

from temporalio import activity

from dxscale.contracts.execution import ExecutionRequest, ExecutionResult, RunReference
from dxscale.execution.artifacts import S3ReportStore
from dxscale.execution.docker import DockerConnector
from dxscale.execution.kubernetes import KubernetesConnector
from dxscale.execution.redaction import redact_projection, workload_secrets
from dxscale.execution.state import RecoveryRequired, identity


class ExecutionActivities:
    def __init__(
        self,
        connector: DockerConnector | KubernetesConnector,
        credentials: Callable[[str], Awaitable[dict[str, str]]],
        service=None,
        report_store=None,
        request_credentials: Callable[[ExecutionRequest], Awaitable[dict[str, str]]] | None = None,
    ):
        self.connector = connector
        self.credentials = credentials
        self._service = service
        self.report_store = report_store
        self.request_credentials = request_credentials

    @property
    def service(self):
        # Missing control-plane service is a hard integration failure, never simulated success.
        return self._service or importlib.import_module("dxscale.services.runs")

    @activity.defn(name="dxscale.execute.v1")
    async def execute(self, reference: RunReference) -> None:
        async with self.connector.lock(reference, activity.heartbeat):
            token = hashlib.sha256(activity.info().task_token).hexdigest()
            heartbeat = asyncio.create_task(self._heartbeat())
            try:
                await self._execute(reference, token)
            finally:
                heartbeat.cancel()
                try:
                    await heartbeat
                except asyncio.CancelledError:
                    pass

    async def _heartbeat(self):
        while True:
            activity.heartbeat()
            await asyncio.sleep(5)

    async def _finish(self, reference, result, token, *, cost_known=True):
        try:
            # Keep the established call shape for metered and proven prelaunch
            # outcomes; only uncertainty opts into the new internal service flag.
            options = {"attempt_token": token}
            if not cost_known:
                options["cost_known"] = False
            await self.service.finish_run(
                reference.tenant_id, reference.run_id, result, **options
            )
        except Exception as exc:
            if getattr(exc, "code", None) not in {"stale_execution", "terminal_run"}:
                raise
            # A terminal outcome or replacement claim has already won. Never overwrite it.

    async def _force_finish(self, reference, result, token, *, uncertain=None):
        # Caller holds the execution lock. Inspect durable evidence before stop;
        # cancellation/recovery never grants permission to start another process.
        if uncertain is None:
            uncertain = await self.connector.has_execution_evidence(reference)
        await self.connector.stop(reference)
        await self.connector.erase_credentials(reference)
        await self._finish(reference, result, token, cost_known=not uncertain)

    async def _execute(self, reference: RunReference, token: str) -> None:
        service = self.service
        claimed = await service.mark_running(
            reference.tenant_id,
            reference.run_id,
            identity(reference.tenant_id, reference.run_id),
            attempt_token=token,
        )
        if not claimed:
            if await service.is_cancel_requested(reference.tenant_id, reference.run_id):
                await self._force_finish(reference, ExecutionResult(status="cancelled"), token)
            return
        request = await service.load_execution_request(reference.tenant_id, reference.run_id)
        if request.tenant_id != reference.tenant_id or request.run_id != reference.run_id:
            raise ValueError("execution_scope_mismatch")
        if request.deadline_at and time.time() >= request.deadline_at.timestamp():
            await self._force_finish(
                request, ExecutionResult(status="failed", error_code="deadline_exceeded"), token
            )
            return
        started = False
        try:
            grant = (
                await self.request_credentials(request)
                if self.request_credentials
                else await self.credentials(reference.tenant_id)
            )
            secrets = workload_secrets(grant)
            await self.connector.ensure_started(request, grant)
            started = True
            offset = 0  # Event keys deduplicate replay after worker loss.
            while True:
                activity.heartbeat()  # No prompts, secrets, SDK messages or output in history.
                if await service.is_cancel_requested(reference.tenant_id, reference.run_id):
                    await self._force_finish(
                        request, ExecutionResult(status="cancelled"), token, uncertain=True
                    )
                    return
                if time.time() >= self.connector.deadline(request):
                    await self._force_finish(
                        request,
                        ExecutionResult(status="failed", error_code="deadline_exceeded"),
                        token,
                        uncertain=True,
                    )
                    return
                events, offset = self.connector.events(request, offset)
                for event in events:
                    await service.append_execution_event(
                        reference.tenant_id,
                        reference.run_id,
                        event.model_copy(
                            update={"payload": redact_projection(event.payload, secrets)}
                        ),
                        attempt_token=token,
                    )
                data = await self.connector.inspect(request)
                if data is None:
                    raise RecoveryRequired("execution_container_missing")
                if not data["State"]["Running"]:
                    # Drain all committed events before projecting terminal state.
                    while True:
                        events, offset = self.connector.events(request, offset)
                        for event in events:
                            await service.append_execution_event(
                                reference.tenant_id,
                                reference.run_id,
                                event.model_copy(
                                    update={"payload": redact_projection(event.payload, secrets)}
                                ),
                                attempt_token=token,
                            )
                        if not events:
                            break
                    result = self.connector.result(request)
                    if result is None:
                        raise RecoveryRequired("process_exited_without_result")
                    cost_known = True
                    if data["State"].get("ExitCode") != 0 and result.status == "completed":
                        cost_known = False
                        result = ExecutionResult(
                            status="failed", error_code="process_exit_mismatch"
                        )
                    result = result.model_copy(
                        update={
                            "result": redact_projection(result.result, secrets),
                            "error_code": redact_projection(result.error_code, secrets),
                            "sdk_session_id": redact_projection(result.sdk_session_id, secrets),
                        }
                    )
                    await self.connector.erase_credentials(request)
                    if result.status == "completed":
                        store = self.report_store or S3ReportStore.from_settings()
                        artifact = await store.publish(reference, result)
                        await service.register_artifact(
                            reference.tenant_id, reference.run_id, **artifact, attempt_token=token
                        )
                    await self._finish(reference, result, token, cost_known=cost_known)
                    await self.connector.finalize(request)
                    return
                await asyncio.sleep(1)
        except RecoveryRequired:
            await self._force_finish(
                request, ExecutionResult(status="failed", error_code="recovery_required"), token,
                uncertain=True if started else None,
            )
        except asyncio.CancelledError:
            # Server cancellation or shutdown must stop the process before publishing terminal state.
            await asyncio.shield(self._stop_and_erase(request))
            raise
        except (ValueError, OSError):
            await self._force_finish(
                request,
                ExecutionResult(status="failed", error_code="execution_protocol_error"),
                token,
                uncertain=True if started else None,
            )

    async def _stop_and_erase(self, reference):
        await self.connector.stop(reference)
        await self.connector.erase_credentials(reference)

    @activity.defn(name="dxscale.cleanup.v1")
    async def cleanup(self, reference: RunReference, cancelled: bool = False) -> None:
        async with self.connector.lock(reference):
            token = hashlib.sha256(activity.info().task_token).hexdigest()
            await self._cleanup(reference, cancelled, token)

    async def _cleanup(self, reference: RunReference, cancelled: bool, token: str) -> None:
        # Cleanup must still work after policy revocation. Container identity and
        # secret journal are derived only from the authorized run reference.
        claimed = await self.service.mark_running(
            reference.tenant_id,
            reference.run_id,
            identity(reference.tenant_id, reference.run_id),
            attempt_token=token,
        )
        requested = await self.service.is_cancel_requested(reference.tenant_id, reference.run_id)
        if not claimed and not requested:
            return  # Already terminal.
        cancelled = cancelled or requested
        await self._force_finish(
            reference,
            ExecutionResult(
                status="cancelled" if cancelled else "failed",
                error_code=None if cancelled else "recovery_required",
            ),
            token,
        )
