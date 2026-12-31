import asyncio
import os
from datetime import timedelta
from uuid import uuid4

import pytest
from temporalio import activity, workflow
from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.worker import Replayer, Worker
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner

from dxscale.contracts.execution import RunReference
from dxscale.worker.workflow import RunWorkflow


async def test_run_workflow_loads_in_temporal_sandbox():
    definition = workflow._Definition.must_from_class(RunWorkflow)
    SandboxedWorkflowRunner().prepare_workflow(definition)


async def test_run_workflow_replays_completed_temporal_history():
    address = os.getenv("DXSCALE_TEST_TEMPORAL_REPLAY_ADDRESS")
    if not address:
        pytest.skip("Set DXSCALE_TEST_TEMPORAL_REPLAY_ADDRESS to a disposable Temporal server")

    test_id = f"dxscale-replay-{uuid4()}"
    reference = RunReference(tenant_id="synthetic-tenant", run_id=test_id)
    executions = []
    cleanups = []

    @activity.defn(name="dxscale.execute.v1")
    async def record_execution(run: RunReference) -> None:
        executions.append(run)

    @activity.defn(name="dxscale.cleanup.v1")
    async def record_cleanup(run: RunReference, cancelled: bool) -> None:
        cleanups.append((run, cancelled))

    async with asyncio.timeout(45):
        client = await Client.connect(address, data_converter=pydantic_data_converter)
        async with Worker(
            client,
            task_queue=test_id,
            workflows=[RunWorkflow],
            activities=[record_execution, record_cleanup],
        ):
            handle = await client.start_workflow(
                RunWorkflow.run,
                reference,
                id=test_id,
                task_queue=test_id,
                execution_timeout=timedelta(seconds=30),
            )
            assert await handle.result() is None
            history = await handle.fetch_history()

        assert executions == [reference]
        assert cleanups == []
        await Replayer(
            workflows=[RunWorkflow], data_converter=pydantic_data_converter
        ).replay_workflow(history)
