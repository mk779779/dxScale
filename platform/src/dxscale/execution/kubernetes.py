"""Namespace-scoped Kubernetes execution for approved Python agents."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Protocol
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from dxscale.contracts.execution import (
    ExecutionEvent,
    ExecutionRequest,
    ExecutionResult,
    PublishedImage,
    RunReference,
    parse_execution_result,
)
from dxscale.contracts.source_build import PYTHON_SOURCE_EXECUTABLES, valid_source_entrypoint_args
from dxscale.execution.kubernetes_sample import MESSAGE_LIMIT
from dxscale.execution.state import ExecutionState, RecoveryRequired, atomic_json, identity

SAMPLE_BOOTSTRAP = Path(__file__).with_name("kubernetes_sample.py").read_text(encoding="utf-8")
IDENTITY_LABEL = "dxscale.io/execution"
CLAIM_ANNOTATION = "dxscale.io/launch-claim"
OPENROUTER_LABEL = "dxscale.io/openrouter"
SAMPLE_CONTAINER = "sample"
TTL_SECONDS = 600
DEFAULT_MAX_TIMEOUT_SECONDS = 120
MAX_TIMEOUT_SECONDS = 3600
API_LIMIT = 1024 * 1024
TASK_LIMIT = 8 * 1024
DNS_NAME = r"^[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?$"


class KubernetesError(RuntimeError):
    pass


class OpenRouterBinding(BaseModel):
    """Operator-owned reference to one Secret and one trusted workload."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    image: PublishedImage
    tenant_id: str = Field(min_length=1, max_length=128)
    entrypoint: list[str]
    secret_name: str = Field(pattern=DNS_NAME)
    model: str = Field(pattern=r"^[a-z0-9_-]+/[a-zA-Z0-9_.-]+:free$", max_length=128)

    @field_validator("entrypoint")
    @classmethod
    def valid_entrypoint(cls, value):
        if not valid_source_entrypoint_args(value) or value[0] not in PYTHON_SOURCE_EXECUTABLES:
            raise ValueError("unsupported_kubernetes_entrypoint")
        return value


class KubernetesRequest(Protocol):
    async def __call__(
        self, method: str, path: str, *, params: dict | None = None, body: dict | None = None
    ) -> dict | None: ...


class InClusterAPI:
    """Read the projected token for each call so kubelet rotation is transparent."""

    def __init__(self, client: httpx.AsyncClient, token_path: Path):
        self.client = client
        self.token_path = token_path

    async def __call__(
        self, method: str, path: str, *, params: dict | None = None, body: dict | None = None
    ) -> dict | None:
        try:
            with self.token_path.open(encoding="ascii") as stream:
                token = stream.read(65537).strip()
            if not token or len(token) > 65536:
                raise KubernetesError("kubernetes_token_invalid")
            async with self.client.stream(
                method,
                path,
                params=params,
                json=body,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            ) as response:
                if response.status_code == 404 and method in {"GET", "DELETE"}:
                    return None
                if not response.is_success:
                    raise KubernetesError(f"kubernetes_{method.lower()}_{response.status_code}")
                buffer = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    buffer.extend(chunk)
                    if len(buffer) > API_LIMIT:
                        raise KubernetesError("kubernetes_response_too_large")
            document = json.loads(buffer)
            if not isinstance(document, dict):
                raise KubernetesError("kubernetes_invalid_response")
            return document
        except (OSError, httpx.HTTPError, ValueError):
            raise KubernetesError("kubernetes_api_unavailable") from None


class KubernetesConnector(ExecutionState):
    def __init__(
        self, state_root: Path, namespace: str, image: str | None, request: KubernetesRequest,
        *, approved_images: list[str] | None = None, image_pull_secrets: list[str] | None = None,
        openrouter: OpenRouterBinding | None = None,
        max_timeout_seconds: int = DEFAULT_MAX_TIMEOUT_SECONDS,
    ):
        super().__init__(state_root)
        if not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?", namespace):
            raise ValueError("invalid_kubernetes_namespace")
        if not 1 <= max_timeout_seconds <= MAX_TIMEOUT_SECONDS:
            raise ValueError("invalid_kubernetes_max_timeout_seconds")
        self.namespace = namespace
        self.max_timeout_seconds = max_timeout_seconds
        adapter = TypeAdapter(PublishedImage)
        self.sample_image = adapter.validate_python(image) if image else None
        self.approved_images = frozenset(adapter.validate_python(item) for item in approved_images or [])
        self.image_pull_secrets = image_pull_secrets or []
        self.openrouter = openrouter
        if any(not re.fullmatch(DNS_NAME, item) for item in self.image_pull_secrets):
            raise ValueError("kubernetes_invalid_image_pull_secret")
        if openrouter and (openrouter.image == self.sample_image or openrouter.image not in self.approved_images):
            raise ValueError("kubernetes_openrouter_requires_custom_approved_image")
        self.api = request
        self.jobs = f"/apis/batch/v1/namespaces/{namespace}/jobs"
        self.pods = f"/api/v1/namespaces/{namespace}/pods"
        self.outputs: dict[str, tuple[list[ExecutionEvent], ExecutionResult]] = {}

    @asynccontextmanager
    async def lock(self, reference: RunReference, heartbeat=lambda: None):
        async with super().lock(reference, heartbeat):
            try:
                yield
            finally:
                self.outputs.pop(identity(reference.tenant_id, reference.run_id), None)

    def _job_path(self, reference: RunReference) -> str:
        return f"{self.jobs}/{identity(reference.tenant_id, reference.run_id)}"

    def _journal(self, reference: RunReference) -> Path:
        return self.state_root / (
            identity(reference.tenant_id, reference.run_id) + ".kubernetes.json"
        )

    def _intent(self, reference: RunReference) -> dict | None:
        try:
            return json.loads(self._journal(reference).read_text())
        except FileNotFoundError:
            return None

    async def _owned_job(self, reference: RunReference, intent: dict) -> dict | None:
        job = await self.api("GET", self._job_path(reference))
        if job is None:
            return None
        metadata = job["metadata"]
        expected = identity(reference.tenant_id, reference.run_id)
        if (
            metadata.get("name") != expected
            or metadata.get("namespace") != self.namespace
            or metadata.get("labels", {}).get(IDENTITY_LABEL) != expected
            or metadata.get("annotations", {}).get(CLAIM_ANNOTATION) != intent["claim"]
            or not metadata.get("uid")
            or (intent.get("uid") and metadata["uid"] != intent["uid"])
        ):
            raise RecoveryRequired("kubernetes_job_identity_mismatch")
        return job

    async def has_execution_evidence(self, reference: RunReference) -> bool:
        try:
            return (
                self._journal(reference).exists()
                or (await self.api("GET", self._job_path(reference))) is not None
            )
        except (OSError, KubernetesError):
            return True

    def _sample_payload(self, request: ExecutionRequest) -> str:
        if request.entrypoint != ["python", "/opt/agent/agent.py"]:
            raise ValueError("kubernetes_sample_scope_required")
        if len(request.task) > 1024:
            raise ValueError("kubernetes_sample_task_too_large")
        task = json.loads(request.task)
        if (
            not isinstance(task, dict)
            or task.keys() != {"a", "b"}
            or any(type(value) is not int or abs(value) > 1_000_000 for value in task.values())
        ):
            raise ValueError("kubernetes_sample_task_required")
        # Only the fields read by the sample enter the Job spec. Encode the
        # payload to prevent Kubernetes environment-variable expansion.
        payload = {"run_id": request.run_id, "task": json.dumps(task)}
        return base64.b64encode(json.dumps(payload).encode()).decode()

    def _payload(self, request: ExecutionRequest, credentials: dict[str, str]) -> tuple[str, bool]:
        if (
            credentials or request.allowed_tools or request.sdk_session_id is not None
            or request.completed_run_authority is not None
        ):
            raise ValueError("unsupported_kubernetes_runtime_authority")
        if request.image == self.sample_image:
            return self._sample_payload(request), False
        if request.image not in self.approved_images:
            raise ValueError("kubernetes_image_not_approved")
        if (
            not valid_source_entrypoint_args(request.entrypoint)
            or request.entrypoint[0] not in PYTHON_SOURCE_EXECUTABLES
        ):
            raise ValueError("unsupported_kubernetes_entrypoint")
        if len(request.task.encode()) > TASK_LIMIT:
            raise ValueError("kubernetes_task_too_large")
        provider = self.openrouter is not None and self.openrouter.image == request.image
        if provider and (
            self.openrouter.tenant_id != request.tenant_id or self.openrouter.entrypoint != request.entrypoint
        ):
            raise ValueError("kubernetes_openrouter_scope_mismatch")
        payload = {"run_id": request.run_id, "task": request.task, "entrypoint": request.entrypoint}
        return base64.b64encode(json.dumps(payload).encode()).decode(), provider

    def _job(self, request: ExecutionRequest, payload: str, claim: str, remaining: int, provider: bool) -> dict:
        name = identity(request.tenant_id, request.run_id)
        limits = request.limits
        resources = {
            "cpu": f"{math.floor(min(limits.cpus, 1) * 1000)}m",
            "memory": f"{min(limits.memory_mb, 512)}Mi",
            "ephemeral-storage": "64Mi",
        }
        if resources["cpu"] == "0m":
            raise ValueError("unsupported_kubernetes_cpu_limit")
        sandbox = {
            "runAsNonRoot": True,
            "runAsUser": 10001,
            "runAsGroup": 10001,
            "fsGroup": 10001,
            "seccompProfile": {"type": "RuntimeDefault"},
        }
        mounts = {"workspace": "/workspace", "request": "/run/dxscale", "tmp": "/tmp"}
        labels = {IDENTITY_LABEL: name}
        environment = [
            {"name": "DXSCALE_SAMPLE_REQUEST", "value": payload},
            {"name": "HOME", "value": "/workspace"},
            {"name": "PYTHONDONTWRITEBYTECODE", "value": "1"},
        ]
        if provider and self.openrouter is not None:
            labels[OPENROUTER_LABEL] = "enabled"
            environment.extend([
                {"name": "OPENROUTER_API_KEY", "valueFrom": {"secretKeyRef": {
                    "name": self.openrouter.secret_name, "key": "api-key",
                }}},
                {"name": "OPENROUTER_MODEL", "value": self.openrouter.model},
            ])
        return {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {
                "name": name,
                "namespace": self.namespace,
                "labels": labels,
                "annotations": {CLAIM_ANNOTATION: claim},
            },
            "spec": {
                "parallelism": 1,
                "completions": 1,
                "backoffLimit": 0,
                "activeDeadlineSeconds": remaining,
                "ttlSecondsAfterFinished": TTL_SECONDS,
                # Fail the entire Job on an unsuccessful or disrupted Pod.
                # Presence of this policy also delays replacement of terminating Pods.
                "podFailurePolicy": {
                    "rules": [
                        {
                            "action": "FailJob",
                            "onPodConditions": [{"type": "DisruptionTarget", "status": "True"}],
                        },
                        {
                            "action": "FailJob",
                            "onExitCodes": {
                                "containerName": SAMPLE_CONTAINER,
                                "operator": "NotIn",
                                "values": [0],
                            },
                        },
                    ],
                },
                "template": {
                    "metadata": {"labels": labels},
                    "spec": {
                        "restartPolicy": "Never",
                        "terminationGracePeriodSeconds": 5,
                        "serviceAccountName": "default",
                        "imagePullSecrets": [{"name": secret} for secret in self.image_pull_secrets],
                        "automountServiceAccountToken": False,
                        "enableServiceLinks": False,
                        "securityContext": sandbox,
                        "containers": [
                            {
                                "name": SAMPLE_CONTAINER,
                                "image": request.image,
                                "imagePullPolicy": "IfNotPresent",
                                "command": [request.entrypoint[0], "-c", SAMPLE_BOOTSTRAP],
                                "workingDir": "/workspace",
                                "env": environment,
                                "resources": {"requests": resources, "limits": resources},
                                "terminationMessagePolicy": "File",
                                "securityContext": {
                                    "allowPrivilegeEscalation": False,
                                    "readOnlyRootFilesystem": True,
                                    "capabilities": {"drop": ["ALL"]},
                                },
                                "volumeMounts": [
                                    {"name": volume, "mountPath": path}
                                    for volume, path in mounts.items()
                                ],
                            }
                        ],
                        "volumes": [
                            {"name": volume, "emptyDir": {"medium": "Memory", "sizeLimit": "16Mi"}}
                            for volume in mounts
                        ],
                    },
                },
            },
        }

    async def ensure_started(self, request: ExecutionRequest, credentials: dict[str, str]) -> None:
        payload, provider = self._payload(request, credentials)
        intent = self._intent(request)
        if intent is not None:
            job = await self._owned_job(request, intent)
            if job is None:
                raise RecoveryRequired("kubernetes_job_missing")
        else:
            now = time.time()
            deadline = min(
                request.deadline_at.timestamp() if request.deadline_at else math.inf,
                now + min(request.limits.timeout_seconds, self.max_timeout_seconds),
            )
            remaining = math.floor(deadline - now)
            if remaining <= 0:
                raise ValueError("kubernetes_deadline_expired")
            intent = {"deadline": deadline, "claim": uuid4().hex}
            manifest = self._job(request, payload, intent["claim"], remaining, provider)
            # The durable marker precedes the only create attempt. If the
            # response was lost, recover by matching the Job's name and claim.
            atomic_json(self._journal(request), intent)
            await self.api("POST", self.jobs, body=manifest)
            job = await self._owned_job(request, intent)
            if job is None:
                raise RecoveryRequired("kubernetes_job_missing_after_create")
        if job["spec"]["template"]["spec"]["containers"][0]["image"] != request.image:
            raise RecoveryRequired("kubernetes_job_image_mismatch")
        if "uid" not in intent:
            intent["uid"] = job["metadata"]["uid"]
            atomic_json(self._journal(request), intent)

    def deadline(self, request: ExecutionRequest) -> float:
        return float(self._intent(request)["deadline"])

    async def inspect(self, request: ExecutionRequest) -> dict | None:
        intent = self._intent(request)
        if intent is None:
            return None
        job = await self._owned_job(request, intent)
        if job is None:
            return None
        if not any(
            condition["type"] in {"Complete", "Failed"} and condition["status"] == "True"
            for condition in job.get("status", {}).get("conditions", [])
        ):
            return {"State": {"Running": True}}
        uid = job["metadata"]["uid"]
        pods = await self.api(
            "GET", self.pods, params={"labelSelector": f"batch.kubernetes.io/controller-uid={uid}"}
        )
        if pods is None or len(pods["items"]) != 1:
            raise RecoveryRequired("kubernetes_job_pod_unavailable")
        pod = pods["items"][0]
        if not any(
            owner.get("uid") == uid
            and owner.get("kind") == "Job"
            and owner.get("controller") is True
            for owner in pod["metadata"].get("ownerReferences", [])
        ):
            raise RecoveryRequired("kubernetes_job_pod_mismatch")
        terminated = next(
            (
                container.get("state", {}).get("terminated", {})
                for container in pod.get("status", {}).get("containerStatuses", [])
                if container["name"] == SAMPLE_CONTAINER
            ),
            {},
        )
        message = terminated.get("message")
        if message:
            self.outputs[identity(request.tenant_id, request.run_id)] = self._output(message)
        return {"State": {"Running": False, "ExitCode": terminated.get("exitCode")}}

    @staticmethod
    def _output(message: str) -> tuple[list[ExecutionEvent], ExecutionResult]:
        if len(message.encode()) > MESSAGE_LIMIT:
            raise ValueError("kubernetes_sample_result_too_large")
        payload = json.loads(message)
        if (
            not isinstance(payload, dict)
            or payload.keys() != {"schema_version", "events", "result"}
            or type(payload["schema_version"]) is not int
            or payload["schema_version"] != 1
            or not isinstance(payload["events"], list)
        ):
            raise ValueError("kubernetes_sample_result_invalid")
        events = [ExecutionEvent.model_validate(event) for event in payload["events"]]
        if any(
            event.schema_version != 1 or event.event_key.startswith("platform:") for event in events
        ):
            raise ValueError("kubernetes_sample_event_invalid")
        result = parse_execution_result(json.dumps(payload["result"]).encode())
        if result.cost_usd != 0 or result.sdk_session_id is not None:
            raise ValueError("kubernetes_sample_result_scope")
        return events, result

    def events(self, request: ExecutionRequest, offset: int) -> tuple[list[ExecutionEvent], int]:
        output = self.outputs.get(identity(request.tenant_id, request.run_id))
        return (output[0][offset:], len(output[0])) if output else ([], offset)

    def result(self, request: ExecutionRequest) -> ExecutionResult | None:
        output = self.outputs.get(identity(request.tenant_id, request.run_id))
        return output[1] if output else None

    async def stop(self, reference: RunReference) -> None:
        intent = self._intent(reference)
        if intent is None:
            return
        try:
            job = await self._owned_job(reference, intent)
        except RecoveryRequired:
            return  # Never delete a foreign Job even if it has the expected name.
        if job is None:
            return
        await self.api(
            "DELETE",
            self._job_path(reference),
            body={
                "apiVersion": "v1",
                "kind": "DeleteOptions",
                "propagationPolicy": "Foreground",
                "preconditions": {"uid": job["metadata"]["uid"]},
            },
        )
        for _ in range(30):
            try:
                remaining = await self._owned_job(reference, intent)
            except RecoveryRequired:
                return  # Foreground deletion ended and the name has been replaced.
            if remaining is None:
                return
            await asyncio.sleep(0.5)
        raise KubernetesError("kubernetes_job_deletion_unconfirmed")

    async def erase_credentials(self, reference: RunReference) -> None:
        # Kubernetes projects the referenced Secret into the ephemeral Job only.
        pass

    async def finalize(self, request: ExecutionRequest) -> None:
        try:
            await self.stop(request)
        except KubernetesError:
            # The terminal result has already been recorded. Job TTL is the backstop.
            pass
