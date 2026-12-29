"""Local report identity and real metadata-service checks; no network or live DB."""

import hashlib
import json
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from dxscale.contracts.execution import ExecutionResult, RunReference
from dxscale.db.models import Agent, AgentVersion, Base, Session, Tenant
from dxscale.execution.artifacts import S3ReportStore
from dxscale.services import runs
from dxscale.services.errors import ServiceError


class Objects:
    def __init__(self):
        self.objects = {}
        self.signed = []

    def put_object(self, *, Bucket, Key, Body, ContentType):
        self.objects[Key] = Body

    def generate_presigned_url(self, operation, *, Params, ExpiresIn):
        assert operation == "get_object"
        self.signed.append(Params["Key"])
        return "https://objects.invalid/" + Params["Key"]


async def test_reports_have_stable_content_identity_and_preserve_published_bytes():
    objects = Objects()
    store = S3ReportStore(objects, "reports")
    ref = RunReference(tenant_id="tenant", run_id="run")
    original = ExecutionResult(status="completed", result={"answer": "é", "nested": {"b": 2, "a": 1}})
    first = await store.publish(ref, original)
    first_bytes = objects.objects[first["object_key"]]
    # JSON key order may change when a result is reloaded from durable metadata.
    retry = await store.publish(ref, ExecutionResult(status="completed", result={
        "nested": {"a": 1, "b": 2}, "answer": "é",
    }))
    changed = await store.publish(ref, ExecutionResult(status="completed", result={"answer": "changed"}))
    assert retry == first
    assert changed["object_key"] != first["object_key"]
    assert len(objects.objects) == 2
    assert objects.objects[first["object_key"]] == first_bytes
    assert json.loads(first_bytes)["result"] == original.result
    for metadata in (first, changed):
        body = objects.objects[metadata["object_key"]]
        assert metadata["object_key"] == f"tenant/run/reports/{hashlib.sha256(body).hexdigest()}.json"
        assert metadata["size_bytes"] == len(body)
        assert metadata["filename"] == "report.json"
    other = await store.publish(RunReference(tenant_id="other", run_id="run"), original)
    assert other["object_key"].startswith("other/run/reports/")
    with pytest.raises(ValueError):
        await store.publish(ref, ExecutionResult(status="completed", result={"answer": float("nan")}))


async def test_report_retry_metadata_deduplicates_and_downloads_remain_scoped(tmp_path, monkeypatch):
    import boto3

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'reports.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(runs, "get_session_factory", lambda: factory)
    objects = Objects()
    monkeypatch.setattr(boto3, "client", lambda *args, **kwargs: objects)
    monkeypatch.setattr("dxscale.settings.get_settings", lambda: SimpleNamespace(
        s3_public_endpoint_url="https://objects.invalid", s3_endpoint_url=None,
        s3_access_key_id="fixture", s3_secret_access_key="fixture", s3_region="us-east-1",
        s3_bucket="reports", artifact_url_expiry_seconds=60,
    ))
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with factory() as db, db.begin():
            db.add(Tenant(id="tenant", name="fixture"))
            await db.flush()
            db.add(Agent(id="agent", tenant_id="tenant", name="fixture"))
            await db.flush()
            db.add(AgentVersion(id="version", tenant_id="tenant", agent_id="agent",
                                image="image", entrypoint=["agent"]))
            await db.flush()
            db.add(Session(id="session", tenant_id="tenant", workspace_key="tenant/session"))
        run = await runs.create_run("tenant", "session", "version", "fixture", {}, "report")
        rid = run["id"]
        assert await runs.mark_running("tenant", rid, "container", attempt_token="owner")
        result = ExecutionResult(status="completed", result={"answer": "first"})
        store = S3ReportStore(objects, "reports")
        ref = RunReference(tenant_id="tenant", run_id=rid)
        metadata = await store.publish(ref, result)
        registered = await runs.register_artifact("tenant", rid, **metadata, attempt_token="owner")
        retry = await store.publish(ref, result)
        assert await runs.register_artifact("tenant", rid, **retry, attempt_token="owner") == registered
        assert len(await runs.list_artifacts("tenant", rid)) == 1
        changed = await store.publish(ref, ExecutionResult(status="completed", result={"answer": "second"}))
        await runs.register_artifact("tenant", rid, **changed, attempt_token="owner")
        url = await runs.get_artifact("tenant", rid, registered["id"])
        assert url.endswith(metadata["object_key"])
        assert json.loads(objects.objects[objects.signed[-1]])["result"] == {"answer": "first"}
        # Existing records keep their legacy keys and are retrieved without a rewrite.
        legacy = await runs.register_artifact("tenant", rid, object_key=f"tenant/{rid}/report.json",
            filename="report.json", media_type="application/json", size_bytes=1, attempt_token="owner")
        assert (await runs.get_artifact("tenant", rid, legacy["id"])).endswith(f"tenant/{rid}/report.json")
        signed_count = len(objects.signed)
        with pytest.raises(ServiceError) as denied:
            await runs.get_artifact("other", rid, registered["id"])
        assert denied.value.status_code == 404
        assert len(objects.signed) == signed_count
    finally:
        await engine.dispose()
