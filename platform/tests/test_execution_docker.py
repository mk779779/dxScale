import asyncio
import json
from datetime import datetime

import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from dxscale.contracts.execution import ExecutionEvent, ExecutionRequest
from dxscale.execution.docker import DockerConnector, RecoveryRequired, identity


@pytest.fixture
def request_():
    return ExecutionRequest(
        tenant_id="tenant",
        run_id="run",
        session_id="session",
        agent_version_id="version",
        image="repo/agent@sha256:" + "a" * 64,
        entrypoint=["python", "-m", "dxscale.agent_runtime.main"],
        task="private",
        workspace_key="../../escape",
    )


class Docker:
    def __init__(self, request):
        self.commands = []
        self.exists = False
        self.running = False
        self.request = request

    async def __call__(self, args):
        self.commands.append(args)
        if args[1:3] == ["container", "inspect"]:
            if not self.exists:
                return 1, ""
            return 0, json.dumps(
                [
                    {
                        "Config": {
                            "Image": self.request.image,
                            "Labels": {"dxscale.identity": identity("tenant", "run")},
                        },
                        "State": {
                            "Status": "running" if self.running else "exited",
                            "Running": self.running,
                            "ExitCode": 0,
                        },
                    }
                ]
            )
        if args[1:3] == ["container", "ls"]:
            return 0, ""
        if args[1] == "create":
            self.exists = True
        if args[1] == "start":
            self.running = True
        if args[1] == "stop":
            self.running = False
        return 0, ""


@pytest.mark.asyncio
async def test_launch_and_retry_reattach_without_duplicate(tmp_path, request_):
    docker = Docker(request_)
    connector = DockerConnector(tmp_path / "workspace", tmp_path / "state", runner=docker)
    await connector.ensure_started(request_, {"ANTHROPIC_API_KEY": "secret"})
    deadline = connector.deadline(request_)
    await connector.ensure_started(request_, {})
    assert connector.deadline(request_) == deadline
    assert sum(c[1] == "create" for c in docker.commands) == 1
    command = next(c for c in docker.commands if c[1] == "create")
    for flag in [
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--pids-limit",
        "--memory-swap",
        "--restart=no",
        "--log-driver=none",
    ]:
        assert flag in command
    assert "secret" not in str(command)
    assert connector.workspace(request_).is_relative_to(tmp_path / "workspace")
    assert "escape" not in str(connector.workspace(request_))
    await connector.stop(request_)
    await connector.erase_credentials(request_)
    assert not (connector.state_directory(request_) / "credentials.json").exists()


@pytest.mark.asyncio
async def test_missing_container_after_launch_never_reinvokes(tmp_path, request_):
    docker = Docker(request_)
    connector = DockerConnector(tmp_path / "ws", tmp_path / "state", runner=docker)
    await connector.ensure_started(request_, {})
    docker.exists = False
    with pytest.raises(RecoveryRequired):
        await connector.ensure_started(request_, {})
    assert sum(c[1] == "create" for c in docker.commands) == 1


@pytest.mark.asyncio
async def test_ambiguous_create_leaves_durable_claim(tmp_path, request_):
    docker = Docker(request_)

    async def broken(args):
        if args[1] == "create":
            return 1, ""
        return await docker(args)

    connector = DockerConnector(tmp_path / "ws", tmp_path / "state", runner=broken)
    with pytest.raises(RecoveryRequired):
        await connector.ensure_started(request_, {})
    with pytest.raises(RecoveryRequired, match="missing"):
        await connector.ensure_started(request_, {})


@pytest.mark.asyncio
async def test_lock_fences_cleanup_and_execution(tmp_path, request_):
    connector = DockerConnector(tmp_path / "ws", tmp_path / "state")
    entered = asyncio.Event()

    async def waiter():
        async with connector.lock(request_):
            entered.set()

    async with connector.lock(request_):
        task = asyncio.create_task(waiter())
        await asyncio.sleep(0.25)
        assert not entered.is_set()
    await task
    assert entered.is_set()


def test_event_partial_append_and_bounds(tmp_path, request_):
    connector = DockerConnector(tmp_path / "ws", tmp_path / "state")
    path = connector.run_directory(request_)
    path.mkdir(parents=True)
    event = ExecutionEvent(event_key="sdk:1", type="message", payload={"text": "ok"})
    encoded = event.model_dump_json().encode()
    (path / "events.jsonl").write_bytes(encoded)
    assert connector.events(request_, 0) == ([], 0)
    (path / "events.jsonl").write_bytes(encoded + b"\n")
    events, offset = connector.events(request_, 0)
    assert events == [event]
    assert offset == len(encoded) + 1
    (path / "events.jsonl").write_bytes(b"x" * 65537 + b"\n")
    with pytest.raises(ValueError, match="event_too_large"):
        connector.events(request_, 0)


def test_immutable_image_and_entrypoint(tmp_path, request_):
    connector = DockerConnector(tmp_path / "ws", tmp_path / "state")
    with pytest.raises(ValueError):
        connector.command(request_.model_copy(update={"image": "repo:latest"}))
    with pytest.raises(ValueError):
        connector.command(request_.model_copy(update={"entrypoint": []}))


def test_approved_image_can_supply_generic_protocol_entrypoint(tmp_path, request_):
    connector = DockerConnector(tmp_path / "ws", tmp_path / "state")
    request_ = request_.model_copy(
        update={"entrypoint": ["python", "/app/research_agent.py", "--mode", "investigate"]}
    )
    command = connector.command(request_)
    assert command[-6:] == [
        "--entrypoint",
        "python",
        request_.image,
        "/app/research_agent.py",
        "--mode",
        "investigate",
    ]


@pytest.mark.asyncio
async def test_generic_secrets_only_in_readonly_file_and_erased_after_exit(tmp_path, request_):
    from dxscale.execution.docker import DockerError

    docker = Docker(request_)
    connector = DockerConnector(tmp_path / "workspace", tmp_path / "state", runner=docker)
    grant = {"OPENROUTER_API_KEY": "generic-private-token", "DATABASE_URL": "readonly-database-dsn"}
    await connector.ensure_started(request_, grant)
    path = connector.state_directory(request_) / "credentials.json"
    assert json.loads(path.read_text()) == grant
    assert path.stat().st_mode & 0o777 == 0o600
    command = next(c for c in docker.commands if c[1] == "create")
    assert "generic-private-token" not in str(command)
    assert "readonly-database-dsn" not in str(command)
    assert f"type=bind,src={path},dst=/run/dxscale/credentials.json,readonly" in command
    with pytest.raises(DockerError, match="cannot_erase_live_credentials"):
        await connector.erase_credentials(request_)
    assert path.exists()
    await connector.stop(request_)
    await connector.erase_credentials(request_)
    assert not path.exists()


# Frozen pre-authority protocol: independent fields/defaults ensure changes to
# the current DTO cannot accidentally weaken the immutable-image regression.
class FrozenLegacyLimits(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    timeout_seconds: int = 3600
    memory_mb: int = 2048
    cpus: float = 1
    max_cost_usd: float = 5
    pids_limit: int = 128


class FrozenLegacyExecutionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    tenant_id: str
    run_id: str
    session_id: str
    agent_version_id: str
    image: str
    entrypoint: list[str]
    task: str
    limits: FrozenLegacyLimits = Field(default_factory=FrozenLegacyLimits)
    deadline_at: datetime | None = None
    workspace_key: str
    sdk_session_id: str | None = None
    allowed_tools: list[str] = Field(default_factory=list)


@pytest.mark.parametrize("customized", [False, True])
async def test_legacy_request_file_preserves_frozen_schema_and_bytes(tmp_path, request_, customized):
    if customized:
        request_ = request_.model_copy(update={
            "sdk_session_id": "prior-sdk-session", "allowed_tools": ["Read"],
            "deadline_at": datetime.fromisoformat("2026-11-17T23:59:00+00:00"),
        })
    docker = Docker(request_)
    connector = DockerConnector(tmp_path / "ws", tmp_path / "state", runner=docker)
    await connector.ensure_started(request_, {})
    encoded = (connector.state_directory(request_) / "request.json").read_bytes()
    payload = json.loads(encoded)
    assert "completed_run_authority" not in payload
    legacy = FrozenLegacyExecutionRequest.model_validate_json(encoded)
    assert encoded == json.dumps(legacy.model_dump(mode="json")).encode()
    assert payload["sdk_session_id"] == request_.sdk_session_id
    assert payload["deadline_at"] == request_.model_dump(mode="json")["deadline_at"]
    assert payload["allowed_tools"] == request_.allowed_tools
    assert set(payload) == set(FrozenLegacyExecutionRequest.model_fields)


async def test_opted_in_request_file_contains_only_negotiated_authority_extension(tmp_path, request_):
    from dxscale.contracts.execution import CompletedRunAuthority

    authority = CompletedRunAuthority(
        tenant_id=request_.tenant_id, session_id=request_.session_id,
        agent_version_id=request_.agent_version_id,
        completed_run_ids=["durably-completed-prior"], overflowed=False,
    )
    request_ = request_.model_copy(update={"completed_run_authority": authority})
    connector = DockerConnector(tmp_path / "ws", tmp_path / "state", runner=Docker(request_))
    await connector.ensure_started(request_, {})
    payload = json.loads((connector.state_directory(request_) / "request.json").read_bytes())
    assert payload["completed_run_authority"] == authority.model_dump(mode="json")
    assert set(payload) == set(FrozenLegacyExecutionRequest.model_fields) | {"completed_run_authority"}
    with pytest.raises(ValidationError):
        FrozenLegacyExecutionRequest.model_validate(payload)
    del payload["completed_run_authority"]
    FrozenLegacyExecutionRequest.model_validate(payload)


@pytest.mark.asyncio
async def test_absent_execution_evidence_requires_clean_not_found_and_never_mutates(tmp_path, request_):
    docker = Docker(request_)
    connector = DockerConnector(tmp_path / "ws", tmp_path / "state", runner=docker)
    assert await connector.has_execution_evidence(request_) is False
    assert not connector.state_root.exists() and not connector.workspace_root.exists()
    assert all(c[1] == "container" for c in docker.commands)
    assert not any(c[1] in {"create", "start", "stop"} for c in docker.commands)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["intent", "corrupt_intent", "dangling_intent"])
async def test_persisted_intent_is_uncertain_even_without_a_container(tmp_path, request_, kind):
    async def no_daemon_call(_args):
        pytest.fail("Existing intent alone establishes uncertainty")
    connector = DockerConnector(tmp_path / "ws", tmp_path / "state", runner=no_daemon_call)
    directory = connector.state_directory(request_)
    directory.mkdir(parents=True)
    intent = directory / "intent.json"
    if kind == "dangling_intent":
        intent.symlink_to(tmp_path / "absent")
    else:
        intent.write_text('{}' if kind == "intent" else 'invalid')
    assert await connector.has_execution_evidence(request_) is True
    assert not connector.workspace_root.exists()


@pytest.mark.asyncio
async def test_existing_container_without_intent_is_uncertain(tmp_path, request_):
    docker = Docker(request_)
    docker.exists = True
    connector = DockerConnector(tmp_path / "ws", tmp_path / "state", runner=docker)
    assert await connector.has_execution_evidence(request_) is True
    assert len(docker.commands) == 1 and not connector.state_root.exists()


@pytest.mark.asyncio
async def test_failed_daemon_inspection_never_establishes_known_zero(tmp_path, request_):
    calls = []
    async def daemon_error(args):
        calls.append(args)
        return 1, "private daemon diagnostic"
    connector = DockerConnector(tmp_path / "ws", tmp_path / "state", runner=daemon_error)
    assert await connector.has_execution_evidence(request_) is True
    assert len(calls) == 2 and not connector.state_root.exists()


@pytest.mark.asyncio
async def test_unreadable_journal_metadata_is_uncertain(tmp_path, request_, monkeypatch):
    connector = DockerConnector(tmp_path / "ws", tmp_path / "state")
    class Unreadable:
        def __truediv__(self, other):
            return self
        def lstat(self):
            raise PermissionError("private path diagnostic")
    monkeypatch.setattr(connector, "state_directory", lambda _request: Unreadable())
    assert await connector.has_execution_evidence(request_) is True
