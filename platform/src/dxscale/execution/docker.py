"""Trusted-image Docker connector with durable intent and fail-closed reconciliation.

The journal and Docker daemon must share one host. A missing container after an
intent was committed is ambiguous, never authorization to launch another process.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import math
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Protocol

from dxscale.contracts.execution import (
    ExecutionEvent,
    ExecutionRequest,
    ExecutionResult,
    RunReference,
)


class RecoveryRequired(RuntimeError):
    pass


class DockerError(RuntimeError):
    pass


class CommandRunner(Protocol):
    async def __call__(self, args: list[str]) -> tuple[int, str]: ...


async def run_command(args: list[str]) -> tuple[int, str]:
    process = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), 30)
    except BaseException:
        process.kill()
        await process.wait()
        raise
    # Docker responses contain only metadata; never forward stderr (may contain secrets).
    if len(stdout) > 1024 * 1024:
        raise DockerError("docker_response_too_large")
    return process.returncode or 0, stdout.decode()


def identity(tenant_id: str, run_id: str) -> str:
    return "dxscale-" + hashlib.sha256(f"{tenant_id}\0{run_id}".encode()).hexdigest()[:40]


def atomic_json(path: Path, value: dict) -> None:
    temporary = path.with_suffix(".tmp")
    with temporary.open("w") as stream:
        os.chmod(temporary, 0o600)
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class DockerConnector:
    def __init__(
        self,
        workspace_root: Path,
        state_root: Path,
        *,
        network: str = "dxscale-agent",
        runner: CommandRunner = run_command,
    ):
        self.workspace_root = workspace_root.resolve()
        self.state_root = state_root.resolve()
        self.uid = os.getuid() or 10001
        self.gid = os.getgid() or 10001
        self.network = network
        self.runner = runner

    def workspace(self, request: ExecutionRequest) -> Path:
        # Ignore opaque caller-provided path keys; derive scope from authorized metadata.
        key = hashlib.sha256(f"{request.tenant_id}\0{request.session_id}".encode()).hexdigest()
        return self.workspace_root / key

    def run_directory(self, request: ExecutionRequest) -> Path:
        return (
            self.workspace(request)
            / ".dxscale"
            / "runs"
            / hashlib.sha256(request.run_id.encode()).hexdigest()
        )

    def state_directory(self, request: ExecutionRequest) -> Path:
        return self.state_root / identity(request.tenant_id, request.run_id)

    @asynccontextmanager
    async def lock(self, reference, heartbeat=lambda: None):
        """Fence Activities across processes on this execution host, including cleanup.

        Do not unlink lock files: removing one permits two locks on different inodes.
        A worker death releases flock; an Activity timeout alone does not.
        """
        self.state_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.state_root / (identity(reference.tenant_id, reference.run_id) + ".lock")
        with path.open("a") as stream:
            while True:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    heartbeat()
                    await asyncio.sleep(0.2)
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    async def has_execution_evidence(self, reference: RunReference) -> bool:
        """Conservative accounting probe, called while the execution lock is held.

        An intent records an ambiguous launch boundary, even if Docker currently
        has no container. Absence is established only by clean journal not-found
        and Docker not-found; inspection errors never establish a free execution.
        This does not read credentials, mutate state or authorize another start.
        """
        try:
            try:
                (self.state_directory(reference) / "intent.json").lstat()
            except FileNotFoundError:
                pass
            else:
                return True
            return await self.inspect(reference) is not None
        except Exception:  # noqa: BLE001 -- unknown evidence must retain the reservation
            return True

    async def erase_credentials(self, request: ExecutionRequest) -> None:
        data = await self.inspect(request)
        if data and data["State"]["Running"]:
            raise DockerError("cannot_erase_live_credentials")
        (self.state_directory(request) / "credentials.json").unlink(missing_ok=True)

    async def inspect(self, request: ExecutionRequest) -> dict | None:
        code, output = await self.runner(
            ["docker", "container", "inspect", identity(request.tenant_id, request.run_id)]
        )
        if code:
            # Differentiate not-found from daemon/network failures using list, not stderr.
            code, output = await self.runner(
                [
                    "docker",
                    "container",
                    "ls",
                    "-a",
                    "--filter",
                    f"name=^{identity(request.tenant_id, request.run_id)}$",
                    "--format",
                    "{{.Names}}",
                ]
            )
            if code or output.strip():
                raise DockerError("docker_inspection_failed")
            return None
        try:
            data = json.loads(output)[0]
            labels = data["Config"]["Labels"]
            if labels.get("dxscale.identity") != identity(request.tenant_id, request.run_id):
                raise RecoveryRequired("container_identity_mismatch")
            if hasattr(request, "image") and data["Config"]["Image"] != request.image:
                raise RecoveryRequired("container_image_mismatch")
            return data
        except (KeyError, IndexError, ValueError) as exc:
            raise DockerError("invalid_docker_inspection") from exc

    def command(self, request: ExecutionRequest) -> list[str]:
        if not re.fullmatch(r"[^\s@]+@sha256:[a-f0-9]{64}", request.image):
            raise ValueError("immutable_image_digest_required")
        if (
            not request.entrypoint
            or len(request.entrypoint) > 64
            or any(
                not isinstance(arg, str) or not arg or len(arg) > 1024 or "\0" in arg
                for arg in request.entrypoint
            )
        ):
            raise ValueError("invalid_entrypoint")
        state = self.state_directory(request)
        limits = request.limits
        return [
            "docker",
            "create",
            "--name",
            identity(request.tenant_id, request.run_id),
            "--label",
            f"dxscale.identity={identity(request.tenant_id, request.run_id)}",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--user",
            f"{self.uid}:{self.gid}",
            "--init",
            "--restart=no",
            "--memory",
            f"{limits.memory_mb}m",
            "--memory-swap",
            f"{limits.memory_mb}m",
            "--cpus",
            str(limits.cpus),
            "--pids-limit",
            str(limits.pids_limit),
            "--ulimit",
            "nofile=1024:1024",
            "--network",
            self.network,
            "--log-driver=none",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=128m",
            "--mount",
            f"type=bind,src={self.workspace(request)},dst=/workspace",
            "--mount",
            f"type=bind,src={state / 'request.json'},dst=/run/dxscale/request.json,readonly",
            "--mount",
            f"type=bind,src={state / 'credentials.json'},dst=/run/dxscale/credentials.json,readonly",
            "--env",
            "HOME=/workspace",
            "--workdir",
            "/workspace",
            "--entrypoint",
            request.entrypoint[0],
            request.image,
            *request.entrypoint[1:],
        ]

    async def ensure_started(self, request: ExecutionRequest, credentials: dict[str, str]) -> dict:
        command = self.command(request)  # Validate before creating any journal.
        state = self.state_directory(request)
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.run_directory(request).mkdir(parents=True, exist_ok=True, mode=0o700)
        existing = await self.inspect(request)
        journal = state / "intent.json"
        if existing:
            if not journal.exists():
                raise RecoveryRequired("container_without_journal")
            # Created may mean docker start ran and the daemon lost its response; never
            # call start again. A persisted started/running container can be reattached.
            if existing["State"]["Status"] == "created":
                raise RecoveryRequired("ambiguous_container_start")
            return existing
        if journal.exists():
            raise RecoveryRequired("execution_container_missing")
        # O_EXCL fences concurrent/retried Activities before any process side effect.
        try:
            descriptor = os.open(journal, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            raise RecoveryRequired("execution_claimed") from exc
        with os.fdopen(descriptor, "w") as stream:
            json.dump(
                {
                    "created_at": time.time(),
                    "deadline": request.deadline_at.timestamp()
                    if request.deadline_at
                    else time.time() + request.limits.timeout_seconds,
                },
                stream,
            )
            stream.flush()
            os.fsync(stream.fileno())
        directory_fd = os.open(state, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        request_payload = request.model_dump(mode="json")
        # Immutable pre-capability images reject unknown fields. Omit only this
        # negotiated extension; retain every legacy default and explicit null.
        if request.completed_run_authority is None:
            request_payload.pop("completed_run_authority")
        atomic_json(state / "request.json", request_payload)
        atomic_json(state / "credentials.json", credentials)
        if os.getuid() == 0:
            for path in [
                self.workspace(request),
                self.workspace(request) / ".dxscale",
                self.workspace(request) / ".dxscale" / "runs",
                self.run_directory(request),
                state / "request.json",
                state / "credentials.json",
            ]:
                os.chown(path, self.uid, self.gid)
        code, _ = await self.runner(command)
        if code:
            raise RecoveryRequired("container_create_ambiguous")
        code, _ = await self.runner(
            ["docker", "start", identity(request.tenant_id, request.run_id)]
        )
        if code:
            raise RecoveryRequired("container_start_ambiguous")
        data = await self.inspect(request)
        if data is None:
            raise RecoveryRequired("container_missing_after_start")
        return data

    def deadline(self, request: ExecutionRequest) -> float:
        return float(
            json.loads((self.state_directory(request) / "intent.json").read_text())["deadline"]
        )

    async def stop(self, request: ExecutionRequest) -> None:
        data = await self.inspect(request)
        if data and data["State"]["Running"]:
            code, _ = await self.runner(
                ["docker", "stop", "--time", "10", identity(request.tenant_id, request.run_id)]
            )
            if code:
                raise DockerError("container_stop_failed")

    def result(self, request: ExecutionRequest) -> ExecutionResult | None:
        path = self.run_directory(request) / "result.json"
        if not path.exists():
            return None
        if path.stat().st_size > 262144:
            raise ValueError("result_too_large")
        result = ExecutionResult.model_validate_json(path.read_bytes())
        if not math.isfinite(result.cost_usd):
            raise ValueError("invalid_usage")
        return result

    def events(self, request: ExecutionRequest, offset: int) -> tuple[list[ExecutionEvent], int]:
        path = self.run_directory(request) / "events.jsonl"
        if not path.exists():
            return [], offset
        if path.stat().st_size > 16 * 1024 * 1024:
            raise ValueError("event_stream_too_large")
        events = []
        with path.open("rb") as stream:
            stream.seek(offset)
            while len(events) < 100:
                line = stream.readline(65538)
                if not line or not line.endswith(b"\n"):
                    break  # Writer may be between writes. Re-read partial line next poll.
                if len(line) > 65536:
                    raise ValueError("event_too_large")
                event = ExecutionEvent.model_validate_json(line)
                if event.schema_version != 1:
                    raise ValueError("unsupported_event_schema")
                events.append(event)
                offset = stream.tell()
        return events, offset
