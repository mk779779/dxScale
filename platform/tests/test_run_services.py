import asyncio
import os
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select

from dxscale.contracts.execution import ExecutionEvent, ExecutionResult
from dxscale.db.models import Agent, AgentVersion, Base, Outbox, Session, Tenant
from dxscale.db.session import configure_database, dispose_database
from dxscale.services import registry, runs
from dxscale.services.errors import ServiceError


@pytest_asyncio.fixture
async def data():
    url = os.getenv("DXSCALE_TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires isolated PostgreSQL DXSCALE_TEST_DATABASE_URL")
    factory = configure_database(url)
    async with factory.kw["bind"].begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    tid, sid, aid, vid = [str(uuid4()) for _ in range(4)]
    async with factory() as db, db.begin():
        db.add(Tenant(id=tid, name="test", concurrency_limit=2, budget_usd=Decimal(20)))
        await db.flush()
        db.add(Agent(id=aid, tenant_id=tid, name="agent"))
        await db.flush()
        db.add(
            AgentVersion(
                id=vid,
                tenant_id=tid,
                agent_id=aid,
                image="image@sha256:" + "a" * 64,
                entrypoint=["python", "agent.py"],
            )
        )
        db.add(Session(id=sid, tenant_id=tid, workspace_key=f"{tid}/{sid}"))
    yield factory, tid, sid, vid
    await dispose_database()


async def admit(data, key="key", task="work"):
    _, tid, sid, vid = data
    return await runs.create_run(tid, sid, vid, task, {"max_cost_usd": 5}, key)


async def test_idempotency_and_tenant_isolation(data):
    first = await admit(data)
    assert (await admit(data))["id"] == first["id"]
    with pytest.raises(ServiceError, match="different request"):
        await admit(data, task="changed")
    with pytest.raises(ServiceError) as exc:
        await runs.get_run(str(uuid4()), first["id"])
    assert exc.value.status_code == 404
    with pytest.raises(ServiceError, match="active run"):
        await admit(data, key="other")


async def test_concurrent_admission_one_session(data):
    results = await asyncio.gather(admit(data, "a"), admit(data, "b"), return_exceptions=True)
    assert sum(isinstance(x, dict) for x in results) == 1
    assert sum(isinstance(x, ServiceError) for x in results) == 1


async def test_concurrent_sample_deploy_returns_one_persisted_version(data, monkeypatch):
    factory, tenant_id, _, _ = data
    image = "registry.example.invalid/sample@sha256:" + "a" * 64
    settings = SimpleNamespace(approved_agent_images=[image], console_sample_image=image)
    monkeypatch.setattr(registry, "get_settings", lambda: settings)

    first, second = await asyncio.gather(
        registry.deploy_sample(tenant_id, "langgraph"),
        registry.deploy_sample(tenant_id, "langgraph"),
    )
    assert first == second
    async with factory() as db:
        versions = await db.scalars(select(AgentVersion).where(
            AgentVersion.tenant_id == tenant_id, AgentVersion.agent_id == first["agent_id"],
        ))
        assert [(row.id, row.image) for row in versions] == [(first["agent_version_id"], image)]


async def test_terminal_event_capacity(data):
    factory, tid, _, _ = data
    rid = (await admit(data))["id"]
    assert await runs.mark_running(tid, rid, "execution")
    with pytest.raises(ServiceError, match="another execution"):
        await runs.mark_running(tid, rid, "stale")
    event = ExecutionEvent(event_key="message:1", type="message", payload={"text": "ok"})
    await runs.append_execution_event(tid, rid, event)
    await runs.append_execution_event(tid, rid, event)
    result = ExecutionResult(status="completed", cost_usd=1.25)
    await runs.finish_run(tid, rid, result)
    await runs.finish_run(tid, rid, result)
    with pytest.raises(ServiceError, match="immutable"):
        await runs.finish_run(tid, rid, ExecutionResult(status="failed"))
    assert not await runs.mark_running(tid, rid, "execution")
    assert [e["sequence"] for e in await runs.list_events(tid, rid)] == [1, 2, 3, 4]
    async with factory() as db:
        tenant = await db.get(Tenant, tid)
        assert tenant.active_runs == 0 and tenant.reserved_usd == 0
        assert tenant.spent_usd == Decimal("1.25")
        assert len((await db.scalars(select(Outbox).where(Outbox.run_id == rid))).all()) == 1


async def test_cancel_outbox(data):
    factory, tid, _, _ = data
    rid = (await admit(data))["id"]
    await runs.cancel_run(tid, rid)
    await runs.cancel_run(tid, rid)
    assert await runs.is_cancel_requested(tid, rid)
    assert not await runs.mark_running(tid, rid, "execution")
    async with factory() as db:
        assert len((await db.scalars(select(Outbox).where(Outbox.run_id == rid))).all()) == 2


async def test_attempt_fence_and_session_pin(data):
    factory, tid, sid, vid = data
    rid = (await admit(data))["id"]
    assert await runs.mark_running(tid, rid, "container", "attempt1")
    assert await runs.mark_running(tid, rid, "container", "attempt2")
    event = ExecutionEvent(event_key="one", type="message")
    with pytest.raises(ServiceError, match="no longer owns"):
        await runs.append_execution_event(tid, rid, event, attempt_token="attempt1")
    with pytest.raises(ServiceError, match="no longer owns"):
        await runs.finish_run(tid, rid, ExecutionResult(status="failed"))
    await runs.append_execution_event(tid, rid, event, attempt_token="attempt2")
    await runs.finish_run(tid, rid, ExecutionResult(status="completed"), attempt_token="attempt2")
    async with factory() as db, db.begin():
        version = await db.get(AgentVersion, vid)
        other = str(uuid4())
        db.add(
            AgentVersion(
                id=other,
                tenant_id=tid,
                agent_id=version.agent_id,
                image=version.image,
                entrypoint=version.entrypoint,
            )
        )
    with pytest.raises(ServiceError, match="pinned"):
        await runs.create_run(tid, sid, other, "next", {}, "new")


async def test_artifact_scope_and_fencing(data):
    _, tid, _, _ = data
    rid = (await admit(data))["id"]
    await runs.mark_running(tid, rid, "container", "token")
    with pytest.raises(ServiceError, match="outside run scope"):
        await runs.register_artifact(
            tid,
            rid,
            object_key="other/object",
            filename="x",
            media_type="text/plain",
            size_bytes=1,
            attempt_token="token",
        )
    with pytest.raises(ServiceError, match="no longer owns"):
        await runs.register_artifact(
            tid,
            rid,
            object_key=f"{tid}/{rid}/report",
            filename="x",
            media_type="text/plain",
            size_bytes=1,
            attempt_token="stale",
        )
    metadata = {
        "object_key": f"{tid}/{rid}/report",
        "filename": "report.txt",
        "media_type": "text/plain",
        "size_bytes": 1,
        "attempt_token": "token",
    }
    first = await runs.register_artifact(tid, rid, **metadata)
    assert (await runs.register_artifact(tid, rid, **metadata)) == first
    assert (await runs.list_artifacts(tid, rid))[0]["filename"] == "report.txt"
    with pytest.raises(ServiceError) as exc:
        await runs.list_artifacts(str(uuid4()), rid)
    assert exc.value.status_code == 404


async def test_registry_policy_and_auth(data, monkeypatch):
    from dxscale.services import auth, registry
    from dxscale.services.bootstrap import bootstrap
    from dxscale.settings import get_settings

    factory, tid, _, vid = data
    provisioned = await bootstrap("provisioned", roles=["viewer"], session_factory=factory)
    principal = await auth.authenticate(provisioned["api_key"])
    assert principal.tenant_id == provisioned["tenant_id"]
    assert principal.roles == frozenset({"viewer"})
    with pytest.raises(ServiceError) as exc:
        await auth.authenticate("invalid")
    assert exc.value.status_code == 401
    async with factory() as db:
        version = await db.get(AgentVersion, vid)
        image, aid = version.image, version.agent_id
    monkeypatch.setattr(get_settings(), "approved_agent_images", [])
    with pytest.raises(ServiceError, match="operator-approved"):
        await registry.publish_version(tid, aid, image, ["python"], [])
    monkeypatch.setattr(get_settings(), "approved_agent_images", [image])
    with pytest.raises(ServiceError, match="exceed tenant policy"):
        await registry.publish_version(tid, aid, image, ["python"], ["dangerous"])
    result = await registry.publish_version(tid, aid, image, ["python"], [])
    assert result["image"] == image


async def test_cancel_before_claim_can_finish_with_token(data):
    _, tid, _, _ = data
    rid = (await admit(data))["id"]
    await runs.cancel_run(tid, rid)
    assert not await runs.mark_running(tid, rid, "container", "cancel_attempt")
    await runs.finish_run(
        tid, rid, ExecutionResult(status="cancelled"), attempt_token="cancel_attempt"
    )
    assert (await runs.get_run(tid, rid))["status"] == "cancelled"


async def test_budget_and_tenant_capacity_are_reserved(data):
    factory, tid, _, vid = data
    await admit(data)
    sid2, sid3 = str(uuid4()), str(uuid4())
    async with factory() as db, db.begin():
        db.add_all(
            [
                Session(id=sid2, tenant_id=tid, workspace_key=f"{tid}/{sid2}"),
                Session(id=sid3, tenant_id=tid, workspace_key=f"{tid}/{sid3}"),
            ]
        )
        tenant = await db.get(Tenant, tid)
        tenant.budget_usd = Decimal(7)
    with pytest.raises(ServiceError, match="budget"):
        await runs.create_run(tid, sid2, vid, "task", {"max_cost_usd": 5}, "budget")
    async with factory() as db, db.begin():
        tenant = await db.get(Tenant, tid)
        tenant.budget_usd = Decimal(20)
    await runs.create_run(tid, sid2, vid, "task", {"max_cost_usd": 5}, "second")
    with pytest.raises(ServiceError, match="concurrent run limit"):
        await runs.create_run(tid, sid3, vid, "task", {"max_cost_usd": 5}, "third")


@pytest.mark.parametrize("public_endpoint", [None, "http://localhost:9000"])
async def test_artifact_presigner_uses_public_endpoint(data, monkeypatch, public_endpoint):
    from urllib.parse import urlsplit

    import boto3
    from botocore.config import Config

    from dxscale.settings import get_settings

    _, tid, _, _ = data
    rid = (await admit(data))["id"]
    registered = await runs.register_artifact(
        tid,
        rid,
        object_key=f"{tid}/{rid}/report.txt",
        filename="report.txt",
        media_type="text/plain",
        size_bytes=1,
    )
    settings = get_settings()
    monkeypatch.setattr(settings, "s3_endpoint_url", "http://minio:9000")
    monkeypatch.setattr(settings, "s3_public_endpoint_url", public_endpoint)
    monkeypatch.setattr(settings, "s3_access_key_id", "test-access")
    monkeypatch.setattr(settings, "s3_secret_access_key", "test-secret")
    actual_client = boto3.client
    endpoints = []

    def recording_client(service, **kwargs):
        endpoints.append(kwargs["endpoint_url"])
        return actual_client(service, config=Config(signature_version="s3v4"), **kwargs)

    monkeypatch.setattr(boto3, "client", recording_client)
    url = await runs.get_artifact(tid, rid, registered["id"])
    expected = public_endpoint or "http://minio:9000"
    assert endpoints == [expected]
    assert urlsplit(url).netloc == urlsplit(expected).netloc
    assert "X-Amz-Signature=" in url


@pytest.mark.parametrize(
    "status,reason,explicit_unknown",
    [
        ("failed", "sdk_cost_unknown", False),
        ("failed", "deadline_exceeded", True),
        ("cancelled", "cancelled", True),
        ("failed", "recovery_required", True),
    ],
)
async def test_unknown_cost_hold_survives_real_postgres_terminal_retries_and_trigger(
    data, status, reason, explicit_unknown
):
    """Requires migrated PG: prove hold accounting and the actual terminal trigger."""
    from sqlalchemy import text, update
    from sqlalchemy.exc import IntegrityError

    from dxscale.db.models import Run

    factory, tid, sid, vid = data
    rid = (await admit(data))["id"]
    async with factory() as db, db.begin():
        assert await db.scalar(text("SELECT version_num FROM alembic_version"))
        tenant = await db.get(Tenant, tid)
        tenant.budget_usd = Decimal(5)
        session = await db.get(Session, sid)
        session.sdk_session_id = "previous-accepted-sdk"
    result = ExecutionResult(
        status=status,
        error_code=reason,
        cost_usd=0,
        sdk_session_id="unmetered-sdk",
        result={"usage": {"cost_status": "unknown", "cost_usd": None}},
    )
    await runs.finish_run(tid, rid, result, cost_known=not explicit_unknown)
    await runs.finish_run(tid, rid, result, cost_known=not explicit_unknown)
    async with factory() as db:
        tenant = await db.get(Tenant, tid)
        assert tenant.active_runs == 0 and tenant.reserved_usd == Decimal(5)
        assert tenant.spent_usd == 0
        assert (await db.get(Session, sid)).sdk_session_id == "previous-accepted-sdk"
        saved = await db.get(Run, rid)
        assert saved.status == status and saved.result["cost_usd"] is None
        assert saved.result["error_code"] == reason
    events = await runs.list_events(tid, rid)
    terminal = [event for event in events if event["type"] == f"run.{status}"]
    assert len(terminal) == 1
    assert terminal[0]["payload"] == {
        "error_code": reason,
        "cost_usd": None,
        "cost_status": "unknown",
        "budget_reservation": "held",
    }
    assert (await runs.get_run(tid, rid))["result"]["cost_usd"] is None
    with pytest.raises(ServiceError) as rejected:
        await runs.create_run(tid, sid, vid, "next", {}, "after-unknown")
    assert rejected.value.code == "budget_limit"
    with pytest.raises(ServiceError) as rejected:
        await runs.finish_run(
            tid,
            rid,
            ExecutionResult(
                status=status, error_code=reason if explicit_unknown else None, cost_usd=0
            ),
        )
    assert rejected.value.code == "terminal_run"
    # Bypass service checks: the migrated database itself forbids clearing null.
    with pytest.raises(IntegrityError):
        async with factory() as db, db.begin():
            await db.execute(update(Run).where(Run.id == rid).values(result={"cost_usd": 0}))
    async with factory() as db:
        tenant = await db.get(Tenant, tid)
        assert tenant.reserved_usd == Decimal(5) and tenant.spent_usd == 0


async def test_known_zero_terminal_retries_release_postgres_reservation_once(data):
    factory, tid, sid, _ = data
    rid = (await admit(data))["id"]
    result = ExecutionResult(status="completed", cost_usd=0, sdk_session_id="accepted-zero-sdk")
    await runs.finish_run(tid, rid, result)
    await runs.finish_run(tid, rid, result)
    async with factory() as db:
        tenant = await db.get(Tenant, tid)
        assert tenant.active_runs == 0 and tenant.reserved_usd == 0 and tenant.spent_usd == 0
        assert (await db.get(Session, sid)).sdk_session_id == "accepted-zero-sdk"
