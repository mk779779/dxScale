import base64
import copy
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from dxscale.contracts.execution import ExecutionLimits, ExecutionRequest, RunReference
from dxscale.execution.kubernetes import (
    InClusterAPI,
    KubernetesConnector,
    KubernetesError,
    OpenRouterBinding,
)
from dxscale.execution.state import RecoveryRequired, identity

IMAGE = "repo/sample@sha256:" + "a" * 64
CUSTOM_IMAGE = "repo/agent@sha256:" + "b" * 64
NAMESPACE = "test-sandbox"
UID = "test-job-uid"


@pytest.fixture
def sample():
    return ExecutionRequest(
        tenant_id="tenant",
        run_id="run",
        session_id="session",
        agent_version_id="version",
        image=IMAGE,
        entrypoint=["python", "/opt/agent/agent.py"],
        task='{"b": 40, "a": 2}',
        workspace_key="private-workspace-key",
        limits=ExecutionLimits(timeout_seconds=120, memory_mb=512, max_cost_usd=0.01),
    )


class ControlPlane:
    def __init__(self):
        self.job = None
        self.pods = []
        self.creates = 0
        self.deletes = []
        self.drop_create_response = False

    async def __call__(self, method, path, *, params=None, body=None):
        assert f"/namespaces/{NAMESPACE}/" in path
        if method == "POST":
            self.creates += 1
            assert self.job is None
            self.job = copy.deepcopy(body)
            self.job["metadata"]["uid"] = UID
            if self.drop_create_response:
                raise KubernetesError("transport_lost")
        if method == "DELETE":
            self.deletes.append(body)
            self.job = None
            self.pods = []
        if path.endswith("/pods"):
            assert params == {"labelSelector": f"batch.kubernetes.io/controller-uid={UID}"}
            return {"items": copy.deepcopy(self.pods)}
        return copy.deepcopy(self.job)

    def finish(self, message):
        self.job["status"] = {"conditions": [{"type": "Complete", "status": "True"}]}
        self.pods = [
            {
                "metadata": {"ownerReferences": [{"kind": "Job", "controller": True, "uid": UID}]},
                "status": {
                    "containerStatuses": [
                        {
                            "name": "sample",
                            "state": {"terminated": {"message": message, "exitCode": 0}},
                        }
                    ]
                },
            }
        ]


def make_connector(tmp_path, api):
    return KubernetesConnector(tmp_path / "state", NAMESPACE, IMAGE, api)


@pytest.mark.parametrize(
    ("operator_limit", "requested", "remaining", "expected"),
    [(None, 900, 800, 120), (600, 900, 800, 600), (600, 420, 800, 420), (600, 900, 300, 300)],
)
async def test_job_deadline_respects_operator_run_and_absolute_limits(
    tmp_path, sample, monkeypatch, operator_limit, requested, remaining, expected,
):
    now = 1_800_000_000
    monkeypatch.setattr("dxscale.execution.kubernetes.time.time", lambda: now)
    api = ControlPlane()
    options = {} if operator_limit is None else {"max_timeout_seconds": operator_limit}
    connector = KubernetesConnector(tmp_path, NAMESPACE, IMAGE, api, **options)
    request = sample.model_copy(update={
        "limits": sample.limits.model_copy(update={"timeout_seconds": requested}),
        "deadline_at": datetime.fromtimestamp(now + remaining, UTC),
    })
    await connector.ensure_started(request, {})
    assert api.job["spec"]["activeDeadlineSeconds"] == expected
    assert connector.deadline(request) == now + expected


async def test_custom_job_uses_pinned_image_and_safe_runtime_input(tmp_path, sample):
    api = ControlPlane()
    request = sample.model_copy(update={"image": CUSTOM_IMAGE, "entrypoint": ["python3", "/app/custom.py"],
                                        "task": "Ask about $(SECRET)"})
    connector = KubernetesConnector(tmp_path, NAMESPACE, None, api, approved_images=[CUSTOM_IMAGE],
                                    image_pull_secrets=["registry-creds"])
    await connector.ensure_started(request, {})
    pod = api.job["spec"]["template"]["spec"]
    container, = pod["containers"]
    assert pod["imagePullSecrets"] == [{"name": "registry-creds"}]
    assert pod["automountServiceAccountToken"] is False
    assert container["image"] == CUSTOM_IMAGE
    assert container["command"][:2] == ["python3", "-c"]
    env = {item["name"]: item["value"] for item in container["env"]}
    assert json.loads(base64.b64decode(env["DXSCALE_SAMPLE_REQUEST"])) == {
        "run_id": request.run_id, "task": request.task, "entrypoint": request.entrypoint,
    }
    assert "OPENROUTER_API_KEY" not in env
    assert request.workspace_key not in json.dumps(api.job)


async def test_openrouter_job_uses_secret_ref_only_for_bound_workspace_and_entrypoint(tmp_path, sample):
    binding = OpenRouterBinding(image=CUSTOM_IMAGE, tenant_id=sample.tenant_id, entrypoint=sample.entrypoint,
                                model="vendor/model:free", secret_name="provider-key")
    api = ControlPlane()
    connector = KubernetesConnector(tmp_path, NAMESPACE, IMAGE, api, approved_images=[CUSTOM_IMAGE],
                                    openrouter=binding)
    request = sample.model_copy(update={"image": CUSTOM_IMAGE})
    for mismatch in ({"tenant_id": "another"}, {"entrypoint": ["python", "-c", "print(1)"]}):
        with pytest.raises(ValueError, match="kubernetes_openrouter_scope_mismatch"):
            await connector.ensure_started(request.model_copy(update=mismatch), {})
    assert api.creates == 0
    await connector.ensure_started(request, {})
    template = api.job["spec"]["template"]
    assert template["metadata"]["labels"]["dxscale.io/openrouter"] == "enabled"
    env = {item["name"]: item for item in template["spec"]["containers"][0]["env"]}
    assert env["OPENROUTER_API_KEY"] == {
        "name": "OPENROUTER_API_KEY", "valueFrom": {"secretKeyRef": {"name": "provider-key", "key": "api-key"}},
    }
    assert env["OPENROUTER_MODEL"]["value"] == "vendor/model:free"


async def test_job_spec_scope_and_reattachment(tmp_path, sample):
    api = ControlPlane()
    api.drop_create_response = True
    connector = make_connector(tmp_path, api)
    async with connector.lock(sample):
        with pytest.raises(KubernetesError, match="transport_lost"):
            await connector.ensure_started(sample, {})
    connector = make_connector(tmp_path, api)
    async with connector.lock(sample):
        await connector.ensure_started(sample, {})
        assert api.creates == 1
        job = api.job
        assert job["metadata"]["name"] == identity(sample.tenant_id, sample.run_id)
        spec = job["spec"]
        assert spec["backoffLimit"] == 0
        assert spec["activeDeadlineSeconds"] <= sample.limits.timeout_seconds
        assert spec["parallelism"] == spec["completions"] == 1
        assert spec["ttlSecondsAfterFinished"] > 0
        pod = spec["template"]["spec"]
        assert pod["automountServiceAccountToken"] is False
        assert pod["enableServiceLinks"] is False
        assert pod["restartPolicy"] == "Never"
        assert not pod.get("hostNetwork", False)
        assert all(volume.keys() == {"name", "emptyDir"} for volume in pod["volumes"])
        container = pod["containers"][0]
        assert container["image"] == IMAGE
        assert container["securityContext"] == {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        }
        assert container["resources"]["limits"] == {
            "cpu": "1000m",
            "memory": "512Mi",
            "ephemeral-storage": "64Mi",
        }
        env = {value["name"]: value["value"] for value in container["env"]}
        payload = json.loads(base64.b64decode(env["DXSCALE_SAMPLE_REQUEST"]))
        assert payload == {"run_id": sample.run_id, "task": json.dumps({"b": 40, "a": 2})}
        assert await connector.inspect(sample) == {"State": {"Running": True}}


@pytest.mark.parametrize(
    ("changes", "grant"),
    [
        ({"image": "repo/changed@sha256:" + "a" * 64}, {}),
        ({"entrypoint": ["python", "/opt/agent/agent.py", "other"]}, {}),
        ({"sdk_session_id": "prior"}, {}),
        ({"allowed_tools": ["provider"]}, {}),
        ({"task": '{"a": "$(PRIVATE)", "b": 1}'}, {}),
        ({"task": '{"a":true,"b":1}'}, {}),
        ({}, {"PROVIDER_KEY": "private"}),
    ],
)
async def test_rejects_non_sample_requests_before_launch(tmp_path, sample, changes, grant):
    api = ControlPlane()
    connector = make_connector(tmp_path, api)
    async with connector.lock(sample):
        with pytest.raises(ValueError):
            await connector.ensure_started(sample.model_copy(update=changes), grant)
        assert not await connector.has_execution_evidence(sample)
    assert api.creates == 0


async def test_missing_claimed_job_never_relaunched(tmp_path, sample):
    api = ControlPlane()
    connector = make_connector(tmp_path, api)
    async with connector.lock(sample):
        await connector.ensure_started(sample, {})
        api.job = None
        assert await connector.has_execution_evidence(sample)
        with pytest.raises(RecoveryRequired, match="kubernetes_job_missing"):
            await connector.ensure_started(sample, {})
        assert api.creates == 1


async def test_foreign_job_is_neither_adopted_nor_deleted(tmp_path, sample):
    api = ControlPlane()
    connector = make_connector(tmp_path, api)
    async with connector.lock(sample):
        await connector.ensure_started(sample, {})
        api.job["metadata"]["uid"] = "replacement"
        with pytest.raises(RecoveryRequired, match="kubernetes_job_identity_mismatch"):
            await connector.ensure_started(sample, {})
        await connector.stop(sample)
        assert api.deletes == []


async def test_terminal_output_and_cleanup(tmp_path, sample):
    api = ControlPlane()
    connector = make_connector(tmp_path, api)
    event = {
        "type": "tool.completed",
        "event_key": "langgraph:add-1",
        "payload": {"tool": "add_numbers", "call_id": "add-1"},
    }
    report = {"value": 42, "tool": "add_numbers"}
    message = json.dumps(
        {
            "schema_version": 1,
            "events": [event],
            "result": {"status": "completed", "result": report, "cost_usd": 0},
        }
    )
    async with connector.lock(sample):
        await connector.ensure_started(sample, {})
        api.finish(message)
        assert await connector.inspect(sample) == {"State": {"Running": False, "ExitCode": 0}}
        events, offset = connector.events(sample, 0)
        assert events[0].model_dump() == {**event, "schema_version": 1}
        assert connector.events(sample, offset) == ([], offset)
        assert connector.result(sample).result == report
        await connector.finalize(sample)
        assert api.deletes[0]["propagationPolicy"] == "Foreground"
        assert api.deletes[0]["preconditions"] == {"uid": UID}
        assert api.job is None
    assert connector.result(sample) is None
    assert await connector.has_execution_evidence(
        RunReference(tenant_id=sample.tenant_id, run_id=sample.run_id)
    )


@pytest.mark.parametrize("message", ["x" * 4097, '{"schema_version":1,"result":{}}'])
async def test_invalid_termination_message_is_not_projected(tmp_path, sample, message):
    api = ControlPlane()
    connector = make_connector(tmp_path, api)
    async with connector.lock(sample):
        await connector.ensure_started(sample, {})
        api.finish(message)
        with pytest.raises(ValueError):
            await connector.inspect(sample)
        assert connector.result(sample) is None


async def test_api_rotates_tokens_and_keeps_error_bodies_out(tmp_path):
    token = tmp_path / "token"
    token.write_text("first")
    seen = []

    def mock(request: httpx.Request):
        seen.append(request.headers["authorization"])
        return httpx.Response(403, text="private body")

    async with httpx.AsyncClient(
        base_url="https://kubernetes.test", transport=httpx.MockTransport(mock)
    ) as client:
        request = InClusterAPI(client, Path(token))
        for value in ("first", "second"):
            token.write_text(value)
            with pytest.raises(KubernetesError, match="^kubernetes_get_403$"):
                await request("GET", "/api")
    assert seen == ["Bearer first", "Bearer second"]
