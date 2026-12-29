"""HTTP boundary tests; database invariants are verified by control-plane DB tests."""
from unittest.mock import AsyncMock

import httpx
import pytest

from dxscale.api.main import app
from dxscale.services import auth, registry, runs
from dxscale.services.auth import Principal
from dxscale.services.errors import ServiceError


@pytest.fixture
async def client(monkeypatch):
    monkeypatch.setattr(auth, "authenticate", AsyncMock(return_value=Principal("tenant-a", frozenset({"runner"}))))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


def headers(**extra):
    return {"Authorization": "Bearer secret", **extra}


async def test_authentication_required(client):
    response = await client.get("/v1/runs/unknown")
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json()["error"]["code"] == "unauthorized"


async def test_invalid_credentials_never_reach_resources(client, monkeypatch):
    monkeypatch.setattr(auth, "authenticate", AsyncMock(side_effect=ServiceError(401, "invalid_credentials", "Invalid API credentials")))
    lookup = AsyncMock()
    monkeypatch.setattr(runs, "get_run", lookup)
    response = await client.get("/v1/runs/unknown", headers=headers())
    assert response.status_code == 401
    lookup.assert_not_awaited()


async def test_deploy_requires_distinct_role(client, monkeypatch):
    create = AsyncMock()
    monkeypatch.setattr(registry, "create_agent", create)
    response = await client.post("/v1/agents", json={"name": "agent"}, headers=headers())
    assert response.status_code == 403
    create.assert_not_awaited()


async def test_admin_can_deploy(client, monkeypatch):
    monkeypatch.setattr(auth, "authenticate", AsyncMock(return_value=Principal("tenant-a", frozenset({"admin"}))))
    create = AsyncMock(return_value={"id": "agent"})
    monkeypatch.setattr(registry, "create_agent", create)
    response = await client.post("/v1/agents", json={"name": "agent"}, headers=headers())
    assert response.status_code == 201
    create.assert_awaited_once_with("tenant-a", "agent")


async def test_scope_is_credential_derived_and_not_client_supplied(client, monkeypatch):
    lookup = AsyncMock(return_value={"id": "run", "status": "queued"})
    monkeypatch.setattr(runs, "get_run", lookup)
    assert (await client.get("/v1/runs/run", headers=headers())).status_code == 200
    lookup.assert_awaited_once_with("tenant-a", "run")
    response = await client.post("/v1/sessions", json={"tenant_id": "tenant-b"}, headers=headers())
    assert response.status_code == 422


async def test_run_admission_requires_idempotency_header(client, monkeypatch):
    admit = AsyncMock()
    monkeypatch.setattr(runs, "create_run", admit)
    response = await client.post("/v1/sessions/s/runs", json={"agent_version_id": "version", "task": "task"}, headers=headers())
    assert response.status_code == 422
    admit.assert_not_awaited()


async def test_run_admission_passes_key_and_maps_conflict(client, monkeypatch):
    admit = AsyncMock(side_effect=ServiceError(409, "idempotency_conflict", "Different request"))
    monkeypatch.setattr(runs, "create_run", admit)
    response = await client.post("/v1/sessions/s/runs", json={"agent_version_id": "version", "task": "task"}, headers=headers(**{"Idempotency-Key": "key"}))
    assert response.status_code == 409
    assert response.json() == {"error": {"code": "idempotency_conflict", "message": "Different request"}}
    assert admit.await_args.args[:4] == ("tenant-a", "s", "version", "task")
    assert admit.await_args.args[5] == "key"


async def test_sse_replays_after_cursor_and_escapes_event_data(client, monkeypatch):
    monkeypatch.setattr(runs, "get_run", AsyncMock(return_value={"status": "completed"}))
    events = AsyncMock(side_effect=[[
        {"sequence": 2, "event_key": "done", "type": "completed\n", "payload": {"text": "line1\nline2"}, "schema_version": 1},
    ], []])
    monkeypatch.setattr(runs, "list_events", events)
    response = await client.get("/v1/runs/r/events", headers=headers(**{"Last-Event-ID": "1"}))
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert "id: 2\nevent: execution\ndata: " in response.text
    assert 'line1\\nline2' in response.text
    assert "type\":\"completed\\n\"" in response.text
    assert events.await_args_list[0].args == ("tenant-a", "r", 1, 200)


async def test_sse_authorizes_before_stream_headers(client, monkeypatch):
    monkeypatch.setattr(runs, "get_run", AsyncMock(side_effect=ServiceError(404, "not_found", "Run not found")))
    response = await client.get("/v1/runs/foreign/events", headers=headers())
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")


@pytest.mark.parametrize("cursor", ["-1", "hello", "9223372036854775808"])
async def test_sse_rejects_invalid_cursors(client, cursor):
    response = await client.get("/v1/runs/r/events", headers=headers(**{"Last-Event-ID": cursor}))
    assert response.status_code == 422


async def test_unpinned_image_rejected_before_service(client, monkeypatch):
    monkeypatch.setattr(auth, "authenticate", AsyncMock(return_value=Principal("tenant-a", frozenset({"deployer"}))))
    publish = AsyncMock()
    monkeypatch.setattr(registry, "publish_version", publish)
    response = await client.post("/v1/agents/a/versions", json={"image": "image:latest", "entrypoint": ["python", "agent.py"]}, headers=headers())
    assert response.status_code == 422
    publish.assert_not_awaited()


async def test_version_limits_persist_in_immutable_manifest(client, monkeypatch):
    monkeypatch.setattr(auth, "authenticate", AsyncMock(return_value=Principal("tenant-a", frozenset({"deployer"}))))
    publish = AsyncMock(return_value={"id": "version"})
    monkeypatch.setattr(registry, "publish_version", publish)
    response = await client.post("/v1/agents/a/versions", json={
        "image": "registry/agent@sha256:" + "a" * 64,
        "entrypoint": ["python", "agent.py"],
        "limits": {"max_cost_usd": 2}, "manifest": {"schema_version": 1},
    }, headers=headers())
    assert response.status_code == 201
    payload = publish.await_args.kwargs
    assert payload["manifest"]["limits"]["max_cost_usd"] == 2
    assert payload["manifest"]["schema_version"] == 1
    assert "limits" not in payload


async def test_artifact_download_is_tenant_authorized(client, monkeypatch):
    artifact = AsyncMock(return_value="https://objects.test/private?signature=short-lived")
    monkeypatch.setattr(runs, "get_artifact", artifact)
    response = await client.get("/v1/runs/r/artifacts/a", headers=headers())
    assert response.status_code == 307
    assert response.headers["location"].startswith("https://objects.test/private")
    assert response.headers["cache-control"] == "no-store"
    artifact.assert_awaited_once_with("tenant-a", "r", "a")
