"""Pure in-memory service/HTTP harness: no database, SDK transport or network I/O.

These verify transition/accounting semantics, not SQL locking or concurrency.
Unknown usage holds the original reservation indefinitely. There is no automated
reconciliation endpoint; a separately reviewed reconciliation is required.
Trusted workers can explicitly mark unavailable metering without changing the
execution DTO. This is not a generic meter or an invoice reconciliation service.
"""

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from dxscale.agent_runtime.main import unknown_cost_result
from dxscale.api.main import app
from dxscale.contracts.execution import ExecutionResult
from dxscale.db.models import AgentVersion, Event, Run, Session, Tenant
from dxscale.services import auth, runs
from dxscale.services.auth import Principal
from dxscale.services.errors import ServiceError


class MemoryTransaction:
    def __init__(self):
        self.responses = []
        self.events = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def begin(self):
        return self

    async def scalar(self, _statement):
        assert self.responses, "Unexpected database operation"
        return self.responses.pop(0)

    def add(self, value):
        assert isinstance(value, Event)
        self.events.append(value)

    async def scalars(self, statement):
        # Reflect the actual cursor predicate so a terminal SSE drain can close.
        after = statement.compile().params["sequence_1"]
        return SimpleNamespace(
            all=lambda: [event for event in self.events if event.sequence > after]
        )


@pytest.fixture
def state(monkeypatch):
    db = MemoryTransaction()
    monkeypatch.setattr(runs, "get_session_factory", lambda: lambda: db)
    tenant = Tenant(
        id="tenant",
        name="tenant",
        concurrency_limit=1,
        active_runs=1,
        budget_usd=Decimal(5),
        reserved_usd=Decimal(5),
        spent_usd=Decimal(0),
        allowed_tools=[],
    )
    session = Session(
        id="session", tenant_id="tenant", workspace_key="workspace", sdk_session_id="accepted-sdk"
    )
    run = Run(
        id="run",
        tenant_id="tenant",
        session_id="session",
        agent_version_id="version",
        status="running",
        task="task",
        limits={},
        idempotency_key="key",
        fingerprint="fp",
        reserved_usd=Decimal(5),
        event_sequence=1,
        execution_attempt_token="owner",
        result=None,
        cancel_requested=False,
        created_at=datetime.now(UTC),
    )
    return db, tenant, session, run


async def finish(state, result, **kwargs):
    db, tenant, session, run = state
    db.responses = [tenant, run, session, run]
    if run.status not in runs.TERMINAL:
        db.responses.append(None)  # No previous terminal event.
    await runs.finish_run("tenant", "run", result, attempt_token="owner", **kwargs)
    assert not db.responses


async def test_unknown_cost_is_null_in_actual_http_and_event_projection_and_holds_budget(
    state, monkeypatch
):
    db, tenant, session, run = state
    result = unknown_cost_result(session_id="unmetered-sdk")
    await finish(state, result)
    await finish(state, result)
    assert run.status == "failed" and tenant.active_runs == 0
    assert session.sdk_session_id == "accepted-sdk"
    assert tenant.spent_usd == 0 and tenant.reserved_usd == 5
    assert len(db.events) == 1 and run.event_sequence == 2
    assert db.events[0].payload == {
        "error_code": "sdk_cost_unknown",
        "cost_usd": None,
        "cost_status": "unknown",
        "budget_reservation": "held",
    }
    monkeypatch.setattr(
        auth, "authenticate", AsyncMock(return_value=Principal("tenant", frozenset({"viewer"})))
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        db.responses = [run]
        response = await client.get("/v1/runs/run", headers={"Authorization": "Bearer test"})
        assert response.status_code == 200
        public = response.json()["result"]
        assert public["cost_usd"] is None and public["cost_status"] == "unknown"
        assert public["budget_reservation"] == "held"
        db.responses = [run, run, run, run]
        response = await client.get("/v1/runs/run/events", headers={"Authorization": "Bearer test"})
        assert response.status_code == 200 and '"cost_usd":null' in response.text
        assert '"budget_reservation":"held"' in response.text

    version = AgentVersion(id="version", allowed_tools=[], manifest={})
    db.responses = [tenant, None, session, version, None]
    with pytest.raises(ServiceError) as rejected:
        await runs.create_run("tenant", "session", "version", "another run", {}, "new-key")
    assert rejected.value.code == "budget_limit"
    assert tenant.reserved_usd == 5 and tenant.spent_usd == 0


async def test_known_zero_releases_hold_once(state):
    db, tenant, session, run = state
    result = ExecutionResult(status="completed", cost_usd=0, sdk_session_id="next-sdk")
    await finish(state, result)
    await finish(state, result)
    assert tenant.active_runs == 0 and tenant.reserved_usd == 0 and tenant.spent_usd == 0
    assert len(db.events) == 1 and db.events[0].payload["cost_usd"] == 0
    assert run.result["cost_usd"] == 0
    assert session.sdk_session_id == "next-sdk"


async def test_unknown_hold_cannot_be_cleared_by_repeated_or_conflicting_terminal_commit(state):
    db, tenant, _, run = state
    await finish(state, unknown_cost_result())
    await finish(state, unknown_cost_result())
    with pytest.raises(ServiceError) as conflict:
        await finish(state, ExecutionResult(status="failed", cost_usd=0))
    assert conflict.value.code == "terminal_run"
    assert tenant.reserved_usd == 5 and tenant.active_runs == 0 and tenant.spent_usd == 0
    assert len(db.events) == 1 and run.result["cost_usd"] is None


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
async def test_legacy_business_usage_dictionary_does_not_change_accounting(state, status):
    _, tenant, _, run = state
    result = ExecutionResult(
        status=status,
        cost_usd=0.25,
        result={"usage": {"cost_status": "unknown", "cost_usd": None}},
    )
    await finish(state, result)
    await finish(state, result)
    assert run.result == result.model_dump(mode="json")
    assert tenant.reserved_usd == 0 and tenant.spent_usd == Decimal("0.25")


async def test_unknown_cost_marker_cannot_complete_successfully(state):
    _, tenant, _, run = state
    malformed = unknown_cost_result().model_copy(update={"status": "completed"})
    with pytest.raises(ServiceError) as rejected:
        await finish(state, malformed)
    assert rejected.value.code == "unknown_cost"
    assert run.status == "running" and tenant.reserved_usd == 5 and tenant.active_runs == 1


async def test_unknown_cost_report_contains_explicit_null_without_transport_placeholder():
    import json

    from dxscale.contracts.execution import RunReference
    from dxscale.execution.artifacts import S3ReportStore

    class MemoryObjectStore:
        def put_object(self, **kwargs):
            self.body = kwargs["Body"]

    objects = MemoryObjectStore()
    await S3ReportStore(objects, "unused").publish(
        RunReference(tenant_id="tenant", run_id="run"), unknown_cost_result()
    )
    document = json.loads(objects.body)
    assert document["result"]["usage"] == {"cost_status": "unknown", "cost_usd": None}
    assert b'"cost_usd":0' not in objects.body


@pytest.mark.parametrize(
    "status,reason",
    [
        ("failed", "deadline_exceeded"),
        ("cancelled", "cancelled"),
        ("failed", "recovery_required"),
    ],
)
async def test_explicit_unknown_preserves_terminal_reason_business_output_and_idempotence(
    state, status, reason
):
    db, tenant, session, run = state
    business = {"usage": {"cost_status": "ordinary-agent-output", "cost_usd": 8.5}}
    result = ExecutionResult(
        status=status, error_code=reason, sdk_session_id="unmetered", result=business
    )
    await finish(state, result, cost_known=False)
    await finish(state, result, cost_known=False)
    assert run.status == status and run.result["error_code"] == reason
    assert run.result["cost_usd"] is None and run.result["cost_status"] == "unknown"
    assert run.result["result"] == business
    assert runs._view(run)["result"]["budget_reservation"] == "held"
    assert session.sdk_session_id == "accepted-sdk"
    assert tenant.active_runs == 0 and tenant.reserved_usd == 5 and tenant.spent_usd == 0
    assert len(db.events) == 1 and db.events[0].payload["error_code"] == reason
    assert db.events[0].payload["cost_usd"] is None
    with pytest.raises(ServiceError) as conflict:
        await finish(state, result)  # A legacy/default-known retry cannot clear a hold.
    assert conflict.value.code == "terminal_run"
    assert tenant.reserved_usd == 5 and len(db.events) == 1


async def test_explicit_unknown_completed_rejected(state):
    _, tenant, _, run = state
    with pytest.raises(ServiceError) as rejected:
        await finish(state, ExecutionResult(status="completed"), cost_known=False)
    assert rejected.value.code == "unknown_cost"
    assert run.status == "running" and tenant.active_runs == 1 and tenant.reserved_usd == 5


@pytest.mark.parametrize("value", [None, 0, 1, "false"])
async def test_internal_cost_known_requires_a_boolean(value):
    with pytest.raises(ValueError, match="cost_known must be a boolean"):
        await runs.finish_run(
            "unused", "unused", ExecutionResult(status="failed"), cost_known=value
        )
