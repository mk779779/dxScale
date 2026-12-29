"""Temporal worker; deploy on the Docker/workspace host (trusted agents only)."""

import asyncio
import json
import os
import signal
from datetime import timedelta
from pathlib import Path

from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.worker import Worker

from dxscale.agent_runtime.provider import (
    CREDENTIAL_FIELDS,
    OPENROUTER_BASE_URL,
    provider_environment,
)
from dxscale.execution.docker import DockerConnector
from dxscale.worker.activities import ExecutionActivities
from dxscale.worker.credentials import request_credentials
from dxscale.worker.workflow import RunWorkflow


async def credentials(tenant_id: str) -> dict[str, str]:
    # Initial operator credential is dedicated to the approved workload; no DB,
    # Temporal, object store, or platform API credentials enter the sandbox.
    broker_path = os.environ.get("DXSCALE_TENANT_CREDENTIALS_FILE")
    if broker_path:
        path = Path(broker_path)
        if path.stat().st_size > 1024 * 1024:
            raise RuntimeError("credential_config_too_large")
        tenants = json.loads(path.read_text())
        grant = tenants.get(tenant_id)
        permitted = CREDENTIAL_FIELDS
        if (
            not isinstance(grant, dict)
            or set(grant) - permitted
            or not all(isinstance(value, str) for value in grant.values())
        ):
            raise RuntimeError("tenant_credential_unavailable")
        try:
            provider_environment(grant)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from None
        if bool(grant.get("DXSCALE_SQL_DSN")) != bool(grant.get("DXSCALE_SQL_TABLES")):
            raise RuntimeError("incomplete_sql_grant")
        return grant
    key = os.environ.get("DXSCALE_ANTHROPIC_API_KEY")
    gateway_key = os.environ.get("DXSCALE_OPENROUTER_API_KEY")
    model = os.environ.get("DXSCALE_AGENT_MODEL")
    if gateway_key:
        if key:
            raise RuntimeError("mixed_provider_configuration")
        grant = {
            "ANTHROPIC_BASE_URL": OPENROUTER_BASE_URL,
            "ANTHROPIC_AUTH_TOKEN": gateway_key,
            "ANTHROPIC_API_KEY": "",
            "ANTHROPIC_MODEL": model or "",
        }
        provider_environment(grant)
        return grant
    if model:
        grant = {"ANTHROPIC_API_KEY": key or "", "ANTHROPIC_MODEL": model}
        provider_environment(grant)
        return grant
    # Generic approved entrypoints need not invoke a provider. The SDK adapter
    # validates its own required model credential inside the container.
    return {"ANTHROPIC_API_KEY": key} if key else {}


async def run() -> None:
    client = await Client.connect(
        os.environ.get("DXSCALE_TEMPORAL_ADDRESS", "localhost:7233"),
        namespace=os.environ.get("DXSCALE_TEMPORAL_NAMESPACE", "default"),
        data_converter=pydantic_data_converter,
    )
    connector = DockerConnector(
        Path(os.environ.get("DXSCALE_WORKSPACE_ROOT", "/var/lib/dxscale/workspaces")),
        Path(
            os.environ.get(
                "DXSCALE_EXECUTION_STATE_ROOT",
                os.environ.get("DXSCALE_WORKSPACE_ROOT", "/var/lib/dxscale/workspaces")
                + "/.execution",
            )
        ),
        network=os.environ.get("DXSCALE_AGENT_NETWORK", "dxscale-agent"),
    )
    activities = ExecutionActivities(
        connector, credentials, request_credentials=request_credentials
    )
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stopping.set)
    async with Worker(
        client,
        task_queue=os.environ.get("DXSCALE_TEMPORAL_TASK_QUEUE", "dxscale-runs-v1"),
        workflows=[RunWorkflow],
        activities=[activities.execute, activities.cleanup],
        max_concurrent_activities=int(os.environ.get("DXSCALE_WORKER_CONCURRENCY", "8")),
        graceful_shutdown_timeout=timedelta(seconds=45),
    ):
        await stopping.wait()


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
