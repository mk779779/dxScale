import hashlib
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from temporalio.testing import ActivityEnvironment

from dxscale.contracts.execution import (
    ExecutionEvent,
    ExecutionRequest,
    ExecutionResult,
    RunReference,
)
from dxscale.execution.artifacts import S3ReportStore
from dxscale.worker.activities import ExecutionActivities
from dxscale.worker.main import credentials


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
        workspace_key="key",
    )


class Service:
    def __init__(self, request):
        self.request = request
        self.cancel = False
        self.claimed = True
        self.results = []
        self.cost_known = []
        self.events = []
        self.artifacts = []
        self.loads = 0
        self.token = None

    async def mark_running(self, tenant, run, execution, attempt_token=None):
        self.token = attempt_token
        return self.claimed

    async def load_execution_request(self, tenant, run):
        self.loads += 1
        return self.request

    async def is_cancel_requested(self, tenant, run):
        return self.cancel

    async def finish_run(self, tenant, run, result, *, attempt_token=None, cost_known=True):
        assert attempt_token == self.token and self.token
        self.results.append(result)
        self.cost_known.append(cost_known)

    async def append_execution_event(self, tenant, run, event, *, attempt_token=None):
        assert attempt_token == self.token
        self.events.append(event)

    async def register_artifact(self, tenant, run, *, attempt_token=None, **artifact):
        assert attempt_token == self.token
        self.artifacts.append(artifact)


class Connector:
    def __init__(self):
        self.started = False
        self.evidence = False
        self.stopped = False
        self.erased = False
        self.exited = False
        self.reads = 0

    @asynccontextmanager
    async def lock(self, reference, heartbeat=None):
        yield

    async def ensure_started(self, request, credentials):
        self.started = True
        self.credentials = credentials

    async def has_execution_evidence(self, reference):
        return self.started or self.evidence

    def deadline(self, request):
        return float("inf")

    def events(self, request, offset):
        self.reads += 1
        if self.exited and offset == 0:
            return [ExecutionEvent(event_key="sdk:1", type="sdk.session")], 1
        return [], offset

    async def inspect(self, request):
        self.exited = True  # Final event races first empty event read.
        return {"State": {"Running": False, "ExitCode": 0}}

    def result(self, request):
        return ExecutionResult(status="completed", result={"answer": "private answer"})

    async def stop(self, reference):
        self.stopped = True

    async def erase_credentials(self, reference):
        self.erased = True

    async def finalize(self, request):
        pass


class Store:
    async def publish(self, reference, result):
        return {
            "object_key": "tenant/run/report.json",
            "filename": "report.json",
            "media_type": "application/json",
            "size_bytes": 10,
        }


async def no_credentials(tenant):
    return {}


@pytest.mark.asyncio
async def test_final_event_race_and_no_private_activity_result(request_):
    service, connector = Service(request_), Connector()
    activities = ExecutionActivities(connector, no_credentials, service, Store())
    result = await ActivityEnvironment().run(
        activities.execute, RunReference(tenant_id="tenant", run_id="run")
    )
    assert result is None
    assert len(service.events) == 1
    assert len(service.artifacts) == 1
    assert service.results[-1].status == "completed"
    assert connector.erased


@pytest.mark.asyncio
async def test_cancel_between_poll_and_claim_is_terminalized(request_):
    service, connector = Service(request_), Connector()
    service.claimed = False
    service.cancel = True
    activities = ExecutionActivities(connector, no_credentials, service)
    await ActivityEnvironment().run(
        activities.execute, RunReference(tenant_id="tenant", run_id="run")
    )
    assert service.results[-1].status == "cancelled"
    assert not connector.started
    assert connector.stopped and connector.erased


@pytest.mark.asyncio
async def test_deadline_prevents_launch(request_):
    service, connector = (
        Service(
            request_.model_copy(update={"deadline_at": datetime.now(UTC) - timedelta(seconds=1)})
        ),
        Connector(),
    )
    activities = ExecutionActivities(connector, no_credentials, service)
    await ActivityEnvironment().run(
        activities.execute, RunReference(tenant_id="tenant", run_id="run")
    )
    assert not connector.started
    assert service.results[-1].error_code == "deadline_exceeded"


@pytest.mark.asyncio
async def test_cleanup_does_not_load_policy_or_private_request(request_):
    service, connector = Service(request_), Connector()
    activities = ExecutionActivities(connector, no_credentials, service)
    await ActivityEnvironment().run(
        activities.cleanup, RunReference(tenant_id="tenant", run_id="run"), False
    )
    assert service.loads == 0
    assert connector.stopped and connector.erased
    assert service.results[-1].error_code == "recovery_required"


@pytest.mark.asyncio
async def test_report_is_bounded_and_scoped():
    class Client:
        def put_object(self, **kwargs):
            self.kwargs = kwargs

    client = Client()
    store = S3ReportStore(client, "bucket")
    metadata = await store.publish(
        RunReference(tenant_id="tenant", run_id="run"),
        ExecutionResult(status="completed", result={"answer": "done"}),
    )
    digest = hashlib.sha256(client.kwargs["Body"]).hexdigest()
    assert metadata["object_key"] == f"tenant/run/reports/{digest}.json"
    assert json.loads(client.kwargs["Body"])["result"] == {"answer": "done"}
    with pytest.raises(ValueError, match="scope"):
        await store.publish(
            RunReference(tenant_id="../other", run_id="run"), ExecutionResult(status="completed")
        )


@pytest.mark.asyncio
async def test_tenant_scoped_credential_grants(tmp_path, monkeypatch):
    path = tmp_path / "credentials.json"
    path.write_text(
        json.dumps(
            {
                "tenant": {
                    "ANTHROPIC_API_KEY": "secret",
                    "DXSCALE_SQL_DSN": "readonly-dsn",
                    "DXSCALE_SQL_TABLES": '{"revenue":["amount"]}',
                }
            }
        )
    )
    monkeypatch.setenv("DXSCALE_TENANT_CREDENTIALS_FILE", str(path))
    assert (await credentials("tenant"))["DXSCALE_SQL_DSN"] == "readonly-dsn"
    with pytest.raises(RuntimeError, match="tenant_credential_unavailable"):
        await credentials("other-tenant")


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_key", [None, ""])
async def test_generic_activity_without_provider_configuration(request_, monkeypatch, provider_key):
    monkeypatch.delenv("DXSCALE_TENANT_CREDENTIALS_FILE", raising=False)
    if provider_key is None:
        monkeypatch.delenv("DXSCALE_ANTHROPIC_API_KEY", raising=False)
    else:
        monkeypatch.setenv("DXSCALE_ANTHROPIC_API_KEY", provider_key)
    service, connector = Service(request_), Connector()
    activities = ExecutionActivities(connector, credentials, service, Store())
    await ActivityEnvironment().run(
        activities.execute, RunReference(tenant_id="tenant", run_id="run")
    )
    assert connector.started
    assert connector.credentials == {}
    assert service.results[-1].status == "completed"


@pytest.mark.asyncio
async def test_configured_broker_missing_model_key_remains_closed(tmp_path, monkeypatch):
    path = tmp_path / "credentials.json"
    path.write_text(json.dumps({"tenant": {}}))
    monkeypatch.setenv("DXSCALE_TENANT_CREDENTIALS_FILE", str(path))
    monkeypatch.setenv("DXSCALE_ANTHROPIC_API_KEY", "must-not-fall-back")
    with pytest.raises(RuntimeError, match="model_credential_unavailable"):
        await credentials("tenant")
    with pytest.raises(RuntimeError, match="tenant_credential_unavailable"):
        await credentials("unknown")


@pytest.mark.asyncio
async def test_global_openrouter_configuration(monkeypatch):
    monkeypatch.delenv("DXSCALE_TENANT_CREDENTIALS_FILE", raising=False)
    monkeypatch.delenv("DXSCALE_ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("DXSCALE_OPENROUTER_API_KEY", "fake-router-key")
    monkeypatch.setenv("DXSCALE_AGENT_MODEL", "anthropic/claude-haiku-4.5")
    grant = await credentials("tenant")
    assert grant == {
        "ANTHROPIC_BASE_URL": "https://openrouter.ai/api",
        "ANTHROPIC_AUTH_TOKEN": "fake-router-key",
        "ANTHROPIC_API_KEY": "",
        "ANTHROPIC_MODEL": "anthropic/claude-haiku-4.5",
    }
    monkeypatch.setenv("DXSCALE_ANTHROPIC_API_KEY", "direct-key")
    with pytest.raises(RuntimeError, match="mixed_provider"):
        await credentials("tenant")
    monkeypatch.delenv("DXSCALE_ANTHROPIC_API_KEY")
    monkeypatch.delenv("DXSCALE_AGENT_MODEL")
    with pytest.raises(ValueError, match="explicit_provider_model"):
        await credentials("tenant")


@pytest.mark.asyncio
async def test_scoped_openrouter_broker_grant(tmp_path, monkeypatch):
    grant = {
        "ANTHROPIC_BASE_URL": "https://openrouter.ai/api",
        "ANTHROPIC_AUTH_TOKEN": "fake-router-key",
        "ANTHROPIC_API_KEY": "",
        "ANTHROPIC_MODEL": "anthropic/claude-haiku-4.5",
    }
    path = tmp_path / "router-grants.json"
    path.write_text(json.dumps({"tenant": grant}))
    monkeypatch.setenv("DXSCALE_TENANT_CREDENTIALS_FILE", str(path))
    assert await credentials("tenant") == grant
    with pytest.raises(RuntimeError, match="tenant_credential_unavailable"):
        await credentials("missing")


@pytest.mark.asyncio
async def test_request_credentials_resolve_only_after_authorized_load(request_):
    service, connector = Service(request_), Connector()
    calls = []

    async def tenant_fallback(_tenant):
        pytest.fail("request-aware broker must not call tenant fallback")

    async def scoped_credentials(loaded):
        assert service.loads == 1
        assert loaded == request_
        calls.append(loaded)
        return {"OPENROUTER_API_KEY": "scoped-generic-token"}

    activities = ExecutionActivities(
        connector, tenant_fallback, service, Store(), request_credentials=scoped_credentials
    )
    await ActivityEnvironment().run(
        activities.execute, RunReference(tenant_id="tenant", run_id="run")
    )
    assert calls == [request_]
    assert connector.credentials == {"OPENROUTER_API_KEY": "scoped-generic-token"}
    assert connector.erased


@pytest.mark.asyncio
async def test_authorization_failure_never_calls_request_broker(request_):
    service, connector = (
        Service(request_.model_copy(update={"tenant_id": "wrong-tenant"})),
        Connector(),
    )

    async def no_lookup(_request):
        pytest.fail("Unauthorized execution request cannot resolve secrets")

    activities = ExecutionActivities(
        connector, no_credentials, service, Store(), request_credentials=no_lookup
    )
    with pytest.raises(ValueError, match="execution_scope_mismatch"):
        await ActivityEnvironment().run(
            activities.execute, RunReference(tenant_id="tenant", run_id="run")
        )
    assert not connector.started


@pytest.mark.asyncio
async def test_generic_tokens_are_redacted_before_database_and_report(request_):
    service, connector = Service(request_), Connector()
    original_events = connector.events

    def secret_events(request, offset):
        events, offset = original_events(request, offset)
        return [
            event.model_copy(update={"payload": {"text": "scoped-generic-token reader-password"}})
            for event in events
        ], offset

    connector.events = secret_events
    connector.result = lambda _request: ExecutionResult(
        status="completed",
        result={
            "answer": "scoped-generic-token reader-password nested-password",
            "scoped-generic-token": "value",
        },
    )

    async def scoped_credentials(_request):
        return {
            "OPENROUTER_API_KEY": "scoped-generic-token",
            "DATABASE_URL": "postgres://reader:reader-password@warehouse/data",
            "WREN_READER_PROFILE": '{"profiles":{"reader":{"password":"nested-password"}}}',
        }

    class CapturingStore(Store):
        async def publish(self, reference, result):
            self.result = result
            return await super().publish(reference, result)

    store = CapturingStore()
    activities = ExecutionActivities(
        connector, no_credentials, service, store, request_credentials=scoped_credentials
    )
    await ActivityEnvironment().run(
        activities.execute, RunReference(tenant_id="tenant", run_id="run")
    )
    raw = json.dumps(
        {
            "events": [event.model_dump() for event in service.events],
            "result": service.results[-1].model_dump(),
            "artifact": store.result.model_dump(),
        }
    )
    for secret in ["scoped-generic-token", "reader-password", "nested-password"]:
        assert secret not in raw
    assert "[REDACTED]" in raw
    assert connector.erased


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["queued_cancel", "deadline", "cleanup", "credential_validation"])
async def test_proven_prelaunch_failure_preserves_known_zero_call_shape(request_, boundary):
    service, connector = Service(request_), Connector()
    if boundary == "queued_cancel":
        service.claimed, service.cancel = False, True
    elif boundary == "deadline":
        service.request = request_.model_copy(update={"deadline_at": datetime.now(UTC) - timedelta(seconds=1)})

    async def invalid_credentials(_tenant):
        raise ValueError("private credential diagnostic")

    # This stub intentionally rejects the new keyword. Proven known paths retain
    # the preexisting call shape and can still use old service implementations.
    async def legacy_finish(tenant, run, result, *, attempt_token=None):
        assert attempt_token == service.token
        service.results.append(result)

    service.finish_run = legacy_finish
    activities = ExecutionActivities(
        connector, invalid_credentials if boundary == "credential_validation" else no_credentials,
        service,
    )
    entry = activities.cleanup if boundary == "cleanup" else activities.execute
    await ActivityEnvironment().run(entry, RunReference(tenant_id="tenant", run_id="run"))
    assert len(service.results) == 1
    assert service.results[0].cost_usd == 0 and not connector.started
    assert connector.stopped and connector.erased
    assert "private" not in service.results[0].model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["queued_cancel", "deadline", "cleanup"])
async def test_existing_intent_remains_uncertain_before_local_launch_flag(request_, boundary):
    service, connector = Service(request_), Connector()
    connector.evidence = True  # A prior Activity may have launched the process.
    if boundary == "queued_cancel":
        service.claimed, service.cancel = False, True
    elif boundary == "deadline":
        service.request = request_.model_copy(update={"deadline_at": datetime.now(UTC) - timedelta(seconds=1)})
    activities = ExecutionActivities(connector, no_credentials, service)
    entry = activities.cleanup if boundary == "cleanup" else activities.execute
    await ActivityEnvironment().run(entry, RunReference(tenant_id="tenant", run_id="run"))
    assert service.cost_known == [False] and not connector.started
    assert connector.stopped and connector.erased
    assert service.results[0].status == ("cancelled" if boundary == "queued_cancel" else "failed")


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["cancel", "deadline", "missing_result", "protocol", "exit_mismatch"])
async def test_forced_postlaunch_outcomes_never_report_known_zero(request_, boundary):
    service, connector = Service(request_), Connector()
    if boundary == "cancel":
        service.cancel = True
    elif boundary == "deadline":
        connector.deadline = lambda _request: 0
    elif boundary == "missing_result":
        connector.result = lambda _request: None
    elif boundary == "protocol":
        def invalid_events(*_args):
            raise ValueError("private protocol diagnostic")
        connector.events = invalid_events
    else:
        async def nonzero_exit(_request):
            return {"State": {"Running": False, "ExitCode": 1}}
        connector.inspect = nonzero_exit
        connector.result = lambda _request: ExecutionResult(status="completed", cost_usd=0.75)
    activities = ExecutionActivities(connector, no_credentials, service, Store())
    await ActivityEnvironment().run(activities.execute, RunReference(tenant_id="tenant", run_id="run"))
    assert connector.started and connector.erased
    assert service.cost_known == [False]
    assert service.results[0].status != "completed" and not service.artifacts
    assert "private" not in service.results[0].model_dump_json()
    expected = {"cancel": None, "deadline": "deadline_exceeded", "missing_result": "recovery_required",
                "protocol": "execution_protocol_error", "exit_mismatch": "process_exit_mismatch"}
    assert service.results[0].error_code == expected[boundary]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ValueError, OSError])
async def test_failed_start_rechecks_durable_evidence_before_accounting(request_, error):
    service, connector = Service(request_), Connector()
    async def interrupted_start(_request, _credentials):
        connector.evidence = True
        raise error("private launch diagnostic")
    connector.ensure_started = interrupted_start
    activities = ExecutionActivities(connector, no_credentials, service)
    await ActivityEnvironment().run(activities.execute, RunReference(tenant_id="tenant", run_id="run"))
    assert not connector.started and service.cost_known == [False]
    assert connector.stopped and connector.erased


@pytest.mark.asyncio
async def test_ambiguous_start_recovery_never_reinvokes_and_holds_unknown_cost(request_):
    from dxscale.execution.docker import RecoveryRequired
    service, connector = Service(request_), Connector()
    starts = []
    async def ambiguous_start(_request, _credentials):
        starts.append(1)
        connector.evidence = True
        raise RecoveryRequired("ambiguous launch")
    connector.ensure_started = ambiguous_start
    activities = ExecutionActivities(connector, no_credentials, service)
    await ActivityEnvironment().run(activities.execute, RunReference(tenant_id="tenant", run_id="run"))
    assert starts == [1] and service.cost_known == [False]
    assert service.results[0].error_code == "recovery_required"
    assert connector.stopped and connector.erased


@pytest.mark.asyncio
async def test_metered_terminal_result_keeps_actual_cost_and_legacy_service_call(request_):
    service, connector = Service(request_), Connector()
    connector.result = lambda _request: ExecutionResult(status="completed", cost_usd=0.75)
    activities = ExecutionActivities(connector, no_credentials, service, Store())
    await ActivityEnvironment().run(activities.execute, RunReference(tenant_id="tenant", run_id="run"))
    assert service.cost_known == [True]
    assert service.results[0].cost_usd == 0.75 and service.results[0].status == "completed"
    assert len(service.artifacts) == 1 and connector.erased


@pytest.mark.asyncio
async def test_cleanup_keeps_unknown_when_first_inspection_fails_then_not_found(request_, tmp_path):
    from dxscale.execution.docker import DockerConnector
    service = Service(request_)
    calls = []
    failed_list = False

    async def docker(args):
        nonlocal failed_list
        calls.append(args)
        if args[1:3] == ["container", "inspect"]:
            return 1, ""
        assert args[1:3] == ["container", "ls"]
        if not failed_list:
            failed_list = True
            return 1, "private transient daemon error"
        return 0, ""

    connector = DockerConnector(tmp_path / "ws", tmp_path / "state", runner=docker)
    activities = ExecutionActivities(connector, no_credentials, service)
    await ActivityEnvironment().run(
        activities.cleanup, RunReference(tenant_id="tenant", run_id="run"), False
    )
    assert service.cost_known == [False]
    assert service.results[0].error_code == "recovery_required"
    assert not any(command[1] in {"create", "start", "stop"} for command in calls)
    assert not connector.workspace_root.exists()
