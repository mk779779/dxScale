import json
import subprocess
import tarfile
from pathlib import Path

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


def test_build_uses_committed_project_and_returns_pushed_digest(tmp_path, monkeypatch):
    from dxscale.cli import source

    checkout = tmp_path / "repo"
    project = checkout / "agents" / "local"
    project.mkdir(parents=True)
    (checkout / "unrelated.txt").write_text("belongs to another project")
    (project / "Dockerfile").write_text("FROM scratch\n")
    (project / "dxscale.yaml").write_text("schema_version: 1\nname: local\nentrypoint: [python, /app/agent.py]\n")
    for args in (["init", "-q"], ["add", "."], ["-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                           "commit", "-qm", "fixture"]):
        subprocess.run(["git", "-C", str(checkout), *args], check=True)
    (checkout / "untracked.txt").write_text("outside selected project")

    run = subprocess.run

    def execute(command, **kwargs):
        if command[0] != "docker":
            return run(command, **kwargs)
        assert command[:4] == ["docker", "buildx", "build", "--push"]
        with tarfile.open(fileobj=kwargs["stdin"]) as archive:
            assert sorted(archive.getnames()) == ["Dockerfile", "dxscale.yaml"]
        metadata = Path(command[command.index("--metadata-file") + 1])
        metadata.write_text(json.dumps({"containerimage.digest": "sha256:" + "d" * 64}))

    monkeypatch.setattr(source.subprocess, "run", execute)
    args = ["build", str(project), "--repository", "registry.example/team/agent"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert Manifest.model_validate_json(result.stdout).image == "registry.example/team/agent@sha256:" + "d" * 64
    (project / "Dockerfile").write_text("FROM changed\n")
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 2
    assert "Commit the selected project's changes" in result.stderr


def test_list_agents_follows_workspace_cursor(monkeypatch):
    queries = []

    def handle(request):
        queries.append(dict(request.url.params))
        cursor = request.url.params.get("after")
        return httpx.Response(200, json={"items": [{"id": cursor or "first"}],
                                         "next_cursor": None if cursor else "second"})

    result = invoke(monkeypatch, handle, ["agents", "--query", "local"])
    assert result.exit_code == 0, result.output
    assert queries == [{"q": "local"}, {"q": "local", "after": "second"}]
    assert [json.loads(row)["id"] for row in result.stdout.splitlines()] == ["first", "second"]


def test_agent_lifecycle_commands_use_tenant_api(monkeypatch):
    def handle(request):
        assert request.url.path == "/v1/agents/agent-1"
        if request.method == "PATCH":
            assert json.loads(request.content) == {"name": "renamed"}
            return httpx.Response(200, json={"id": "agent-1", "name": "renamed"})
        if request.method == "DELETE":
            return httpx.Response(204)
        assert request.method == "GET"
        return httpx.Response(200, json={"id": "agent-1", "name": "original", "version_count": 1})

    for args, field, expected in (
        (["agent", "agent-1"], "name", "original"),
        (["rename-agent", "agent-1", "renamed"], "name", "renamed"),
        (["delete-agent", "agent-1"], "archived", True),
    ):
        result = invoke(monkeypatch, handle, args)
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)[field] == expected


def test_cluster_create_writes_an_owner_only_kubeconfig(tmp_path, monkeypatch):
    from dxscale.cli import kubernetes

    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=b"kubeconfig credentials")

    monkeypatch.setattr(kubernetes.subprocess, "run", run)
    config = tmp_path / "local.config"
    args = ["cluster", "create", "test", "--kubeconfig", str(config), "--native-snapshotter"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert "kubeconfig credentials" not in result.output
    assert config.stat().st_mode & 0o777 == 0o600
    assert "--kubeconfig-update-default=false" in commands[0]
    assert "--k3s-arg=--snapshotter=native@server:0" in commands[0]
    assert CliRunner().invoke(app, args).exit_code == 2
    assert len(commands) == 2


def test_openrouter_secret_reaches_kubectl_only_over_stdin(monkeypatch):
    from dxscale.cli import kubernetes

    key = "synthetic-openrouter-credential"

    def run(command, **kwargs):
        assert key not in str(command)
        assert "OPENROUTER_API_KEY" not in kwargs["env"]
        assert kwargs["stderr"] == subprocess.DEVNULL
        secret = json.loads(kwargs["input"])
        assert secret["metadata"]["namespace"] == "sandbox"
        assert secret["stringData"]["api-key"] == key
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(kubernetes.subprocess, "run", run)
    monkeypatch.setenv("OPENROUTER_API_KEY", key)
    result = CliRunner().invoke(app, ["cluster", "openrouter-secret", "--context", "test", "--sandbox", "sandbox"])
    assert result.exit_code == 0, result.output
    assert key not in result.output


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


def test_diagnose_checks_workspace_and_run_without_kubectl(monkeypatch):
    def handle(request):
        assert request.method == "GET"
        if request.url.path == "/v1/console/overview":
            return httpx.Response(200, json={"tenant": {"id": "workspace"}, "secret": "never-display"})
        assert request.url.path == "/v1/runs/run-1"
        return httpx.Response(200, json={
            "run_id": "run-1", "status": "completed", "result": {"secret": "never-display"},
        })

    monkeypatch.setattr(subprocess, "run", lambda *_a, **_kw: pytest.fail("kubectl without context"))
    result = invoke(monkeypatch, handle, ["diagnose", "--expected-workspace", "workspace", "--run-id", "run-1"])
    assert result.exit_code == 0, result.output
    assert [check["status"] for check in json.loads(result.stdout)["checks"]] == ["ok", "ok"]
    assert "never-display" not in result.output


@pytest.mark.parametrize(("status", "expected"), [(401, "unauthenticated"), (403, "forbidden"), (404, "wrong_endpoint")])
def test_diagnose_auth_and_wrong_endpoint_do_not_echo_upstream(monkeypatch, status, expected):
    response = httpx.Response(status, text="secret response", headers={"X-Request-ID": "secret header"})
    result = invoke(monkeypatch, lambda _: response, ["diagnose"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["checks"][0]["status"] == expected
    assert "secret" not in result.output


def test_diagnose_never_looks_up_a_run_in_the_wrong_workspace(monkeypatch):
    def handle(request):
        assert request.url.path == "/v1/console/overview"
        return httpx.Response(200, json={"tenant": {"id": "other"}})

    result = invoke(monkeypatch, handle, ["diagnose", "--expected-workspace", "workspace", "--run-id", "run-1"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["checks"][0]["status"] == "workspace_mismatch"


def test_diagnose_unreachable_engine_and_explicit_kubernetes_context(monkeypatch):
    def handle(request):
        raise httpx.ConnectError("hostname and credentials", request=request)

    result = invoke(monkeypatch, handle, ["diagnose"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["checks"][0]["status"] == "unreachable"
    assert "credentials" not in result.output
    result = invoke(monkeypatch, lambda _: pytest.fail("invalid options"), ["diagnose", "--sandbox", "agents"])
    assert result.exit_code == 2
    assert "Kubernetes checks require" in result.output
    result = invoke(monkeypatch, lambda _: pytest.fail("invalid context"), ["diagnose", "--context", " "])
    assert result.exit_code == 2
    assert "nonempty kubeconfig context" in result.output


def test_deploy_unapproved_image_reports_only_known_remediation(tmp_path, monkeypatch):
    manifest = tmp_path / "dxscale.yaml"
    manifest.write_text(f"schema_version: 1\nname: analyst\nimage: {IMAGE}\nentrypoint: [python, -m, agent]\n")

    def handle(request):
        assert request.method == "POST"
        assert request.url.path == "/v1/agents/agent-1/versions"
        return httpx.Response(422, json={
            "error": {"code": "unapproved_image", "message": "secret upstream detail"},
        })

    result = invoke(monkeypatch, handle, ["deploy", str(manifest), "--agent-id", "agent-1"])
    assert result.exit_code == 1
    assert "approve the exact image digest" in result.output
    assert "secret upstream detail" not in result.output


@pytest.mark.parametrize(("matching_pod", "read_dispatcher"), [(False, True), (True, True), (True, False)])
def test_diagnose_kubernetes_checks_rollout_and_only_the_authorized_job(monkeypatch, matching_pod, read_dispatcher):
    calls = []
    kubectl_secret = "synthetic-kubernetes-secret"
    monkeypatch.setenv("DXSCALE_API_KEY", "synthetic-environment-workspace-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-environment-provider-key")

    def handle(request):
        if request.url.path == "/v1/console/overview":
            return httpx.Response(200, json={"tenant": {"id": "workspace"}})
        assert request.url.path == "/v1/runs/run-1"
        return httpx.Response(200, json={"run_id": "run-1", "status": "running"})

    def waiting_pod(owner):
        return {
            "metadata": {"ownerReferences": [{"kind": "Job", "controller": True, "uid": owner}]},
            "status": {"containerStatuses": [
                {"state": {"waiting": {"reason": "ErrImagePull", "message": kubectl_secret}}},
            ]},
        }

    def run(command, **kwargs):
        calls.append(command)
        assert command[:5] == ["kubectl", "--context=selected", command[2], "--request-timeout=8s", "get"]
        assert kwargs["stderr"] == subprocess.DEVNULL
        assert "DXSCALE_API_KEY" not in kwargs["env"] and "OPENROUTER_API_KEY" not in kwargs["env"]
        if command[5] == "deployment":
            assert command[2] == "--namespace=engine"
            status = {"availableReplicas": 1, "replicas": 1, "observedGeneration": 3, "updatedReplicas": 1}
            if command[6] == "review-dispatcher":
                if not read_dispatcher:
                    raise subprocess.CalledProcessError(1, command, stderr=kubectl_secret)
                status["observedGeneration"] = 2
            payload = {"metadata": {"generation": 3}, "spec": {}, "status": status}
        elif command[5] == "job":
            assert command[2] == "--namespace=agents"
            # This name is also used by Jobs created before the CLI added diagnostics.
            assert command[6] == "dxscale-bcc0207d2a0a0ed0d6d4d495b2c06c4555b3f592"
            payload = {"metadata": {"uid": "job-123"}}
        else:
            assert command[2] == "--namespace=agents" and command[5:7] == [
                "pods", "--selector=batch.kubernetes.io/controller-uid=job-123",
            ]
            payload = {"items": [waiting_pod("other-job")]}
            if matching_pod:
                payload["items"].append(waiting_pod("job-123"))
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload).encode())

    monkeypatch.setattr(subprocess, "run", run)
    result = invoke(monkeypatch, handle, [
        "diagnose", "--run-id", "run-1", "--context", "selected",
        "--namespace", "engine", "--release", "review", "--sandbox", "agents",
    ])
    assert result.exit_code == 1, result.output
    checks = {check["check"]: check["status"] for check in json.loads(result.stdout)["checks"]}
    assert checks == {
        "engine": "ok", "run": "running", "kubernetes_api": "ok",
        "kubernetes_dispatcher": "not_ready" if read_dispatcher else "unavailable",
        "kubernetes_worker": "ok",
        "kubernetes_run": "image_pull_failed" if matching_pod else "no_pull_failure_observed",
    }
    assert len(calls) == 5
    assert kubectl_secret not in result.output
