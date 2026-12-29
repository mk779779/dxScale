"""Local-only operations tests. Never contact configured live dependencies."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from dxscale.api import operations
from dxscale.api.main import app
from dxscale.db.models import Agent, AgentVersion, Base, Outbox, Run, Session, Tenant
from dxscale.services import auth
from dxscale.services.auth import Principal
from dxscale.services.errors import ServiceError

HEADERS = {"Authorization": "Bearer private-api-key"}


@pytest_asyncio.fixture
async def client(monkeypatch):
    monkeypatch.setattr(
        auth, "authenticate", AsyncMock(return_value=Principal("tenant-a", frozenset({"admin"})))
    )
    for name in ("probe_database", "probe_temporal", "probe_s3"):
        monkeypatch.setattr(operations, name, AsyncMock(return_value=True))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest_asyncio.fixture
async def store(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'operations.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    async with factory() as db, db.begin():
        for tenant, states, age in (
            ("tenant-a", ("queued", "failed"), 20),
            ("tenant-b", ("running", "running", "failed"), 86400),
        ):
            db.add(
                Tenant(
                    id=tenant,
                    name="private-tenant-name",
                    active_runs=1,
                    concurrency_limit=4,
                    spent_usd=Decimal("1.2345"),
                    reserved_usd=Decimal("2.25"),
                    budget_usd=Decimal(10),
                )
            )
            await db.flush()
            db.add(Agent(id=f"agent-{tenant}", tenant_id=tenant, name="private-agent"))
            await db.flush()
            db.add(
                AgentVersion(
                    id=f"version-{tenant}",
                    tenant_id=tenant,
                    agent_id=f"agent-{tenant}",
                    image="private-registry/image@sha256:abc",
                    entrypoint=["private/path"],
                )
            )
            await db.flush()
            for index, state in enumerate(states):
                sid, rid = f"session-{tenant}-{index}", f"run-{tenant}-{index}"
                db.add(Session(id=sid, tenant_id=tenant, workspace_key=f"private/{sid}"))
                await db.flush()
                db.add(
                    Run(
                        id=rid,
                        tenant_id=tenant,
                        session_id=sid,
                        agent_version_id=f"version-{tenant}",
                        status=state,
                        task="private-prompt",
                        limits={},
                        idempotency_key=str(index),
                        fingerprint="f" * 64,
                        reserved_usd=Decimal(2),
                        created_at=now - timedelta(seconds=age),
                        result={"answer": "private-answer"},
                    )
                )
                await db.flush()
                db.add(
                    Outbox(
                        id=f"outbox-{tenant}-{index}",
                        tenant_id=tenant,
                        run_id=rid,
                        kind="start",
                        last_error="postgresql://secret@private-host/private-path",
                        attempts=1,
                        created_at=now - timedelta(seconds=age),
                        delivered_at=now if state == "failed" else None,
                    )
                )
    yield factory
    await engine.dispose()


@pytest.mark.parametrize("path", ["/readyz", "/v1/operations/metrics"])
async def test_operator_authentication_required(client, path):
    assert (await client.get(path)).status_code == 401
    for role in ("viewer", "runner", "deployer"):
        auth.authenticate.return_value = Principal("tenant-a", frozenset({role}))
        assert (await client.get(path, headers=HEADERS)).status_code == 403
    operations.probe_database.assert_not_awaited()
    operations.probe_temporal.assert_not_awaited()
    operations.probe_s3.assert_not_awaited()


async def test_liveness_never_checks_dependencies(client):
    auth.authenticate.side_effect = RuntimeError("private-host/password")
    for path in ("/healthz", "/livez"):
        response = await client.get(path)
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
    auth.authenticate.assert_not_awaited()
    operations.probe_database.assert_not_awaited()


async def test_ready_uses_concurrent_generic_checks(client):
    response = await client.get("/readyz", headers=HEADERS)
    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "dependencies": {"database": "healthy", "temporal": "healthy", "object_store": "healthy"},
    }
    assert response.headers["cache-control"] == "no-store"


async def test_dependency_failures_are_redacted_and_fail_readiness(client):
    operations.probe_database.side_effect = RuntimeError(
        "postgresql://secret@private-host/private-path"
    )
    operations.probe_temporal.return_value = False
    response = await client.get("/readyz", headers=HEADERS)
    assert response.status_code == 503
    assert response.json()["dependencies"] == {
        "database": "unavailable",
        "temporal": "unavailable",
        "object_store": "healthy",
    }
    assert not any(
        secret in response.text
        for secret in ("secret", "private-host", "private-path", "RuntimeError")
    )


async def test_readiness_timeout_is_bounded_and_cancels_async_probes(client, monkeypatch):
    monkeypatch.setattr(operations, "PROBE_TIMEOUT_SECONDS", 0.01)
    cancelled = []

    async def hangs():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    operations.probe_database.side_effect = hangs
    operations.probe_temporal.side_effect = hangs
    operations.probe_s3.side_effect = hangs
    async with asyncio.timeout(0.5):
        response = await client.get("/readyz", headers=HEADERS)
    assert response.status_code == 503
    assert set(response.json()["dependencies"].values()) == {"timeout"}
    assert len(cancelled) == 3


@pytest.mark.parametrize(
    "exception,status",
    [(ServiceError(401, "private", "private-secret"), 401), (RuntimeError("private-secret"), 503)],
)
async def test_auth_backend_error_is_redacted(client, exception, status):
    auth.authenticate.side_effect = exception
    response = await client.get("/readyz", headers=HEADERS)
    assert response.status_code == status
    assert "private-secret" not in response.text
    operations.probe_database.assert_not_awaited()


async def test_auth_backend_timeout_is_bounded(client, monkeypatch):
    monkeypatch.setattr(operations, "AUTH_TIMEOUT_SECONDS", 0.01)

    async def hangs(*args):
        await asyncio.Event().wait()

    auth.authenticate.side_effect = hangs
    async with asyncio.timeout(0.5):
        response = await client.get("/readyz", headers=HEADERS)
    assert response.status_code == 503
    operations.probe_database.assert_not_awaited()


async def test_metrics_are_aggregate_and_credential_tenant_scoped(client, monkeypatch, store):
    monkeypatch.setattr(operations, "get_session_factory", lambda: store)
    response = await client.get("/v1/operations/metrics?tenant_id=tenant-b", headers=HEADERS)
    assert response.status_code == 200
    assert 'dxscale_runs{status="queued"} 1' in response.text
    assert 'dxscale_runs{status="running"} 0' in response.text
    assert 'dxscale_runs{status="failed"} 1' in response.text
    assert "dxscale_outbox_pending 1" in response.text
    assert "dxscale_outbox_errors 1" in response.text
    assert "dxscale_spent_usd 1.234500" in response.text
    assert "dxscale_reserved_usd 2.250000" in response.text
    metrics = await operations.collect_metrics("tenant-a", session_factory=store)
    assert 20 <= metrics["outbox_oldest_age_seconds"] < 60
    for private in ("tenant-a", "tenant-b", "private", "run-", "session-", "version-", "secret"):
        assert private not in response.text
    assert "version=0.0.4" in response.headers["content-type"]
    assert response.headers["cache-control"] == "no-store"
    auth.authenticate.return_value = Principal("tenant-b", frozenset({"admin"}))
    other = await client.get("/v1/operations/metrics", headers=HEADERS)
    assert 'dxscale_runs{status="running"} 2' in other.text
    assert 'dxscale_runs{status="queued"} 0' in other.text


async def test_empty_metrics_age_is_zero(store):
    async with store() as db, db.begin():
        db.add(Tenant(id="empty", name="empty"))
    metrics = await operations.collect_metrics("empty", session_factory=store)
    assert not any(metrics["runs"].values())
    assert metrics["outbox_oldest_age_seconds"] == 0
    assert not any(metrics["oldest_run_age_seconds"].values())


async def test_metrics_failure_and_timeout_are_safe(client, monkeypatch):
    collect = AsyncMock(side_effect=RuntimeError("private-host/password"))
    monkeypatch.setattr(operations, "collect_metrics", collect)
    response = await client.get("/v1/operations/metrics", headers=HEADERS)
    assert response.status_code == 503
    assert "private" not in response.text
    monkeypatch.setattr(operations, "METRICS_TIMEOUT_SECONDS", 0.01)

    async def hangs(*args):
        await asyncio.Event().wait()

    collect.side_effect = hangs
    async with asyncio.timeout(0.5):
        response = await client.get("/v1/operations/metrics", headers=HEADERS)
    assert response.status_code == 503


async def test_temporal_probe_checks_health_and_configured_namespace(monkeypatch):
    from temporalio.client import Client

    client = SimpleNamespace(
        service_client=SimpleNamespace(check_health=AsyncMock(return_value=True)),
        workflow_service=SimpleNamespace(describe_namespace=AsyncMock()),
    )
    connect = AsyncMock(return_value=client)
    monkeypatch.setattr(Client, "connect", connect)
    assert await operations.probe_temporal()
    assert connect.call_args.kwargs["lazy"] is True
    assert (
        client.workflow_service.describe_namespace.call_args.args[0].namespace
        == operations.get_settings().temporal_namespace
    )
    assert client.service_client.check_health.call_args.kwargs["timeout"] == timedelta(
        seconds=operations.PROBE_TIMEOUT_SECONDS
    )


def test_s3_probe_uses_internal_endpoint_bounded_socket_config_and_no_writes(monkeypatch):
    import boto3

    from dxscale.settings import Settings

    settings = Settings(
        s3_endpoint_url="http://internal",
        s3_public_endpoint_url="http://public",
        s3_access_key_id="fake",
        s3_secret_access_key="fake",
        s3_bucket="test-bucket",
    )
    monkeypatch.setattr(operations, "get_settings", lambda: settings)
    client = SimpleNamespace(head_bucket=Mock(), close=Mock())
    factory = Mock(return_value=client)
    monkeypatch.setattr(boto3, "client", factory)
    assert operations._s3_bucket_probe()
    assert factory.call_args.kwargs["endpoint_url"] == "http://internal"
    config = factory.call_args.kwargs["config"]
    assert config.connect_timeout == 0.5 and config.read_timeout == 0.5
    assert config.retries["total_max_attempts"] == 1
    client.head_bucket.assert_called_once_with(Bucket="test-bucket")
    client.close.assert_called_once()


async def test_s3_timeouts_reuse_single_inflight_thread(monkeypatch):
    import threading

    release = threading.Event()
    started = threading.Event()
    calls = []

    def blocking_probe():
        calls.append(True)
        started.set()
        return release.wait(1)

    monkeypatch.setattr(operations, "_s3_bucket_probe", blocking_probe)
    monkeypatch.setattr(operations, "PROBE_TIMEOUT_SECONDS", 0.01)
    try:
        assert await operations.dependency_status(operations.probe_s3) == "timeout"
        assert started.is_set()
        assert await operations.dependency_status(operations.probe_s3) == "timeout"
        assert len(calls) == 1
    finally:
        release.set()
        if task := operations._s3_tasks.get(asyncio.get_running_loop()):
            await task
            await asyncio.sleep(0)
    assert asyncio.get_running_loop() not in operations._s3_tasks


def test_example_alert_rules_parse_and_reference_only_emitted_metric_families():
    import re
    from pathlib import Path

    import yaml

    config = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "monitoring" / "alerts.yml").read_text()
    )
    metrics = {
        "runs": dict.fromkeys(operations.RUN_STATES, 0),
        "oldest_run_age_seconds": {"queued": 0, "running": 0},
    }
    metrics.update(
        dict.fromkeys(
            (
                "outbox_pending",
                "outbox_errors",
                "outbox_oldest_age_seconds",
                "active_runs",
                "concurrency_limit",
                "budget_usd",
                "reserved_usd",
                "spent_usd",
            ),
            0,
        )
    )
    emitted = set(
        re.findall(
            r"^# TYPE (dxscale_[a-z_]+) gauge$",
            operations.prometheus_metrics(metrics),
            re.MULTILINE,
        )
    )
    rules = config["groups"][0]["rules"]
    names = [rule["alert"] for rule in rules]
    assert len(names) == len(set(names)) == 7
    assert {
        "DxscaleOutboxDispatchDelayed",
        "DxscaleQueuedRunAging",
        "DxscaleRunningRunAging",
        "DxscaleCapacityAccountingMismatch",
        "DxscaleBudgetCommitmentsExceeded",
    } <= set(names)
    for rule in rules:
        referenced = set(re.findall(r"\bdxscale_[a-z_]+", rule["expr"]))
        assert referenced and referenced <= emitted
        assert rule["for"] and rule["annotations"]["description"]
        assert rule["labels"]["severity"] in {"warning", "critical"}
    serialized = str(config).lower()
    assert "bearer" not in serialized and "authorization" not in serialized
