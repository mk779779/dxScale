import json

import httpx
import pytest
from typer.testing import CliRunner

from dxscale.cli.client import APIError, Client
from dxscale.cli.main import app
from dxscale.cli.manifest import Manifest

IMAGE = "registry.example/approved@sha256:" + "a" * 64


def invoke(monkeypatch, handler, args):
    from dxscale.cli import main
    monkeypatch.setattr(main, "Client", lambda **kw: Client(**kw, transport=httpx.MockTransport(handler)))
    return CliRunner().invoke(app, ["--api-key", "test-key", *args])


def test_deploy_matches_api(tmp_path, monkeypatch):
    requests = []

    def handle(request):
        requests.append(request)
        assert request.headers["authorization"] == "Bearer test-key"
        return httpx.Response(201, json={"id": "agent-1" if len(requests) == 1 else "version-1"})

    path = tmp_path / "dxscale.yaml"
    path.write_text(f"schema_version: 1\nname: analyst\nimage: {IMAGE}\nentrypoint: [python, -m, agent]\n")
    result = invoke(monkeypatch, handle, ["deploy", str(path)])
    assert result.exit_code == 0, result.output
    assert requests[0].url.path == "/v1/agents"
    assert requests[1].url.path == "/v1/agents/agent-1/versions"
    from dxscale.api.schemas import AgentCreate, VersionCreate
    AgentCreate.model_validate_json(requests[0].content)
    payload = VersionCreate.model_validate_json(requests[1].content)
    assert payload.image == IMAGE
    assert payload.manifest["schema_version"] == 1
    from dxscale.contracts.execution import ExecutionLimits
    assert payload.limits == ExecutionLimits()
    assert payload.manifest["limits"] == ExecutionLimits().model_dump()


@pytest.mark.parametrize("image", ["image:latest", "image@sha256:abcd", "image@sha256:" + "A" * 64])
def test_mutable_or_invalid_image_rejected(image):
    with pytest.raises(ValueError):
        Manifest(schema_version=1, name="agent", image=image, entrypoint=["agent"])


def test_invalid_manifest_no_network(tmp_path, monkeypatch):
    path = tmp_path / "dxscale.yaml"
    path.write_text("schema_version: 1\nname: agent\nimage: image:latest\nentrypoint: [agent]\n")
    result = invoke(monkeypatch, lambda _: pytest.fail("network"), ["deploy", str(path)])
    assert result.exit_code == 2


def test_run_preserves_key_and_limits(monkeypatch):
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(202, json={"run_id": "run-1", "status": "queued"})

    result = invoke(monkeypatch, handle, ["run", "session-1", "version-1", "--task", "investigate",
        "--idempotency-key", "stable-key", "--timeout-seconds", "30"])
    assert result.exit_code == 0, result.output
    assert seen[0].headers["idempotency-key"] == "stable-key"
    from dxscale.api.schemas import RunCreate
    assert RunCreate.model_validate_json(seen[0].content).limits.timeout_seconds == 30
    assert "stable-key" in result.stderr


def test_event_replay_multiline_keepalive():
    def handle(request):
        assert request.headers["last-event-id"] == "3"
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
            text=": keepalive\n\nid: 4\nevent: execution\ndata: first\ndata: second\n\n")

    with Client("https://api.example", "key", transport=httpx.MockTransport(handle)) as client:
        assert list(client.events("run-1", "3")) == [
            {"id": "4", "event": "execution", "data": "first\nsecond"}]


def test_error_no_body_no_retry():
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(403, text="secret reflected API key")

    with (
        Client("https://api.example", "key", transport=httpx.MockTransport(handle)) as client,
        pytest.raises(APIError, match="HTTP 403") as exc,
    ):
        client.request("POST", "v1/sessions", body={})
    assert "secret" not in str(exc.value)
    assert len(calls) == 1


@pytest.mark.parametrize("url", ["http://api.example", "https://user:secret@api.example", "file:///etc/passwd"])
def test_remote_credentials_require_safe_url(url):
    with pytest.raises(APIError):
        Client(url, "key")


@pytest.mark.parametrize(("command", "method", "path"), [
    (["session"], "POST", "/v1/sessions"),
    (["status", "r-1"], "GET", "/v1/runs/r-1"),
    (["cancel", "r-1"], "POST", "/v1/runs/r-1/cancel"),
    (["artifacts", "r-1"], "GET", "/v1/runs/r-1/artifacts"),
])
def test_operation_routes(command, method, path, monkeypatch):
    def handle(request):
        assert (request.method, request.url.path) == (method, path)
        return httpx.Response(200, json={"ok": True})
    result = invoke(monkeypatch, handle, command)
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("custom_limits", [False, True])
def test_deploy_through_actual_asgi_routes(tmp_path, monkeypatch, custom_limits):
    import asyncio
    from types import SimpleNamespace

    from dxscale.api.main import app as api
    from dxscale.api.main import deploy
    from dxscale.services import registry

    async def create_agent(tenant_id, name):
        assert tenant_id == "tenant-1"
        return {"id": "agent-1", "name": name}

    async def publish(tenant_id, agent_id, **payload):
        assert (tenant_id, agent_id) == ("tenant-1", "agent-1")
        assert payload["image"] == IMAGE
        from dxscale.contracts.execution import ExecutionLimits
        expected = ExecutionLimits(timeout_seconds=240, memory_mb=3072, max_cost_usd=2) if custom_limits else ExecutionLimits()
        assert payload["manifest"]["limits"] == expected.model_dump()
        return {"id": "version-1"}

    monkeypatch.setattr(registry, "create_agent", create_agent)
    monkeypatch.setattr(registry, "publish_version", publish)
    api.dependency_overrides[deploy] = lambda: SimpleNamespace(tenant_id="tenant-1")

    class ASGISyncTransport(httpx.BaseTransport):
        def handle_request(self, request):
            async def call():
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api)) as client:
                    response = await client.send(request)
                    return httpx.Response(response.status_code, headers=response.headers,
                                          content=await response.aread(), request=request)
            return asyncio.run(call())

    from dxscale.cli import main
    monkeypatch.setattr(main, "Client", lambda **kw: Client(**kw, transport=ASGISyncTransport()))
    path = tmp_path / "dxscale.yaml"
    path.write_text(f"schema_version: 1\nname: analyst\ndescription: useful metadata\nimage: {IMAGE}\nentrypoint: [python, -m, dxscale.agent_runtime.main]\n")
    if custom_limits:
        with path.open("a") as stream:
            stream.write("limits:\n  timeout_seconds: 240\n  memory_mb: 3072\n  max_cost_usd: 2\n")
    try:
        result = CliRunner().invoke(app, ["--api-key", "key", "deploy", str(path)])
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["id"] == "version-1"
    finally:
        api.dependency_overrides.clear()


def test_deploy_existing_agent_does_not_create_new_agent(tmp_path, monkeypatch):
    path = tmp_path / "dxscale.yaml"
    path.write_text(f"schema_version: 1\nname: analyst\nimage: {IMAGE}\n")
    requests = []

    def handle(request):
        requests.append(request)
        assert request.url.path == "/v1/agents/existing-agent/versions"
        assert json.loads(request.content)["entrypoint"] == [
            "python", "-m", "dxscale.agent_runtime.main"]
        return httpx.Response(201, json={"id": "version-2"})

    result = invoke(monkeypatch, handle, ["deploy", str(path), "--agent-id", "existing-agent"])
    assert result.exit_code == 0, result.output
    assert len(requests) == 1


@pytest.mark.parametrize("limits", [{"memory_mb": 127}, {"max_cost_usd": 0}, {"timeout_seconds": 86401}])
def test_manifest_rejects_invalid_limits(limits):
    with pytest.raises(ValueError):
        Manifest(schema_version=1, name="agent", image=IMAGE, limits=limits)
