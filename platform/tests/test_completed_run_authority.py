"""Trusted ID attestation tests against an isolated local SQLite store only."""

from datetime import UTC, datetime

import pytest
import pytest_asyncio
from pydantic import ValidationError
from sqlalchemy import event, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from dxscale.contracts.execution import CompletedRunAuthority, ExecutionRequest
from dxscale.db.models import Agent, AgentVersion, Base, Run, Session, Tenant
from dxscale.services import runs
from dxscale.services.errors import ServiceError


def make_run(id_, *, tenant="a", session="session-a", status="completed"):
    return Run(
        id=id_,
        tenant_id=tenant,
        session_id=session,
        agent_version_id=f"version-{tenant}",
        status=status,
        task="private-prompt",
        limits={"timeout_seconds": 240},
        idempotency_key=id_,
        fingerprint="f" * 64,
        reserved_usd=0,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        result={"answer": "private-answer"},
    )


@pytest_asyncio.fixture
async def store(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'authority.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(runs, "get_session_factory", lambda: factory)
    async with factory() as db, db.begin():
        for tenant in ("a", "b"):
            db.add(Tenant(id=tenant, name="tenant"))
            await db.flush()
            db.add(Agent(id=f"agent-{tenant}", tenant_id=tenant, name="agent"))
            await db.flush()
            db.add(
                AgentVersion(
                    id=f"version-{tenant}",
                    tenant_id=tenant,
                    agent_id=f"agent-{tenant}",
                    image="image@sha256:" + "a" * 64,
                    entrypoint=["agent"],
                    manifest={"capabilities": ["completed-turn-history-v1"]},
                )
            )
            await db.flush()
            db.add(
                Session(
                    id=f"session-{tenant}",
                    tenant_id=tenant,
                    workspace_key=f"{tenant}/session",
                    agent_version_id=f"version-{tenant}",
                )
            )
        await db.flush()
        db.add(make_run("current", status="queued"))
    yield factory, engine
    await engine.dispose()


def request(authority):
    return ExecutionRequest(
        tenant_id="a",
        session_id="session-a",
        run_id="current",
        agent_version_id="version-a",
        image="image",
        entrypoint=["agent"],
        task="task",
        workspace_key="a/session",
        completed_run_authority=authority,
    )


async def test_empty_authority_is_explicit_and_scoped(store):
    execution = await runs.load_execution_request("a", "current")
    assert execution.completed_run_authority.model_dump() == {
        "schema_version": 1,
        "tenant_id": "a",
        "session_id": "session-a",
        "agent_version_id": "version-a",
        "completed_run_ids": [],
        "overflowed": False,
    }
    assert execution.completed_run_authority is not None


async def test_only_completed_ids_in_exact_scope_and_no_content_selected(store):
    factory, engine = store
    async with factory() as db, db.begin():
        db.add(Session(id="other-session", tenant_id="a", workspace_key="a/other"))
        await db.flush()
        db.add_all(
            [
                make_run("done"),
                make_run("failed", status="failed"),
                make_run("cancelled", status="cancelled"),
                make_run("foreign", tenant="b", session="session-b"),
                make_run("other", session="other-session"),
            ]
        )
    statements = []

    def record(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("SELECT runs.id "):
            statements.append((statement, parameters))

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        execution = await runs.load_execution_request("a", "current")
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
    assert execution.completed_run_authority.completed_run_ids == ["done"]
    assert len(statements) == 1
    statement, params = statements[0]
    assert (
        "runs.tenant_id" in statement
        and "runs.session_id" in statement
        and "runs.status" in statement
    )
    assert "runs.task" not in statement and "runs.result" not in statement
    assert 25 in params  # Bound query cap; overflow is detected without unbounded fetch.
    assert "private" not in execution.completed_run_authority.model_dump_json()
    with pytest.raises(ServiceError) as exc:
        await runs.load_execution_request("b", "current")
    assert exc.value.status_code == 404


async def test_current_run_never_attests_itself_even_if_terminal(store):
    factory, _ = store
    async with factory() as db, db.begin():
        await db.execute(update(Run).where(Run.id == "current").values(status="completed"))
        db.add(make_run("prior"))
    authority = (await runs.load_execution_request("a", "current")).completed_run_authority
    assert authority.completed_run_ids == ["prior"]


async def test_generic_adapter_overflow_loads_explicit_marker_without_partial_allowlist(store):
    factory, _ = store
    async with factory() as db, db.begin():
        db.add_all([make_run(f"prior-{index:02d}") for index in range(24)])
    authority = (await runs.load_execution_request("a", "current")).completed_run_authority
    assert len(authority.completed_run_ids) == 24
    assert authority.overflowed is False
    async with factory() as db, db.begin():
        db.add(make_run("overflow"))
    execution = await runs.load_execution_request("a", "current")
    assert execution.completed_run_authority.overflowed is True
    assert execution.completed_run_authority.completed_run_ids == []
    assert execution.image and execution.task  # Generic adapters can continue execution.
    assert "private" not in execution.completed_run_authority.model_dump_json()


@pytest.mark.parametrize(
    "field,value",
    [
        ("tenant_id", "b"),
        ("session_id", "other-session"),
        ("agent_version_id", "version-b"),
        ("completed_run_ids", ["current"]),
    ],
)
def test_execution_dto_rejects_scope_or_current_id(field, value):
    authority = {
        "schema_version": 1,
        "tenant_id": "a",
        "session_id": "session-a",
        "agent_version_id": "version-a",
        "completed_run_ids": [],
        "overflowed": False,
    }
    authority[field] = value
    with pytest.raises(ValidationError):
        request(authority)


@pytest.mark.parametrize(
    "patch",
    [
        {"overflowed": "false"},
        {"overflowed": 0},
        {"overflowed": None},
        {"overflowed": True, "completed_run_ids": ["partial"]},
        {"schema_version": True},
        {"schema_version": 2},
        {"schema_version": "1"},
        {"completed_run_ids": ["same", "same"]},
        {"completed_run_ids": [""]},
        {"completed_run_ids": [1]},
        {"completed_run_ids": ["a" * 129]},
        {"completed_run_ids": [f"id-{i}" for i in range(25)]},
        {"task": "must-not-attest-content"},
    ],
)
def test_authority_dto_rejects_malformed_identity_version_size_and_extra_content(patch):
    base = {
        "schema_version": 1,
        "tenant_id": "a",
        "session_id": "session-a",
        "agent_version_id": "version-a",
        "completed_run_ids": [],
        "overflowed": False,
    }
    with pytest.raises(ValidationError):
        CompletedRunAuthority.model_validate({**base, **patch})


async def test_authority_excludes_prior_run_from_other_agent_version(store):
    factory, _ = store
    async with factory() as db, db.begin():
        db.add(
            AgentVersion(
                id="legacy-version",
                tenant_id="a",
                agent_id="agent-a",
                image="legacy",
                entrypoint=["agent"],
            )
        )
        await db.flush()
        previous = make_run("legacy")
        previous.agent_version_id = "legacy-version"
        db.add(previous)
        db.add(make_run("matching"))
    authority = (await runs.load_execution_request("a", "current")).completed_run_authority
    assert authority.agent_version_id == "version-a"
    assert authority.completed_run_ids == ["matching"]


def test_authority_overflow_marker_is_required():
    with pytest.raises(ValidationError):
        CompletedRunAuthority(
            tenant_id="a",
            session_id="session-a",
            agent_version_id="version-a",
            completed_run_ids=[],
        )


@pytest.mark.parametrize(
    "field,value",
    [
        (
            "completed_run_authority",
            {
                "schema_version": 1,
                "tenant_id": "a",
                "session_id": "session-a",
                "agent_version_id": "version-a",
                "completed_run_ids": ["forged"],
                "overflowed": False,
            },
        ),
        ("completed_run_ids", ["forged"]),
    ],
)
def test_public_run_create_rejects_caller_supplied_completed_authority(field, value):
    from dxscale.api.schemas import RunCreate

    with pytest.raises(ValidationError) as exc:
        RunCreate.model_validate({"agent_version_id": "version-a", "task": "work", field: value})
    assert any(
        error["loc"] == (field,) and error["type"] == "extra_forbidden"
        for error in exc.value.errors()
    )


async def test_legacy_version_has_no_authority_and_no_receipt_query_even_over_capacity(store):
    factory, engine = store
    async with factory() as db, db.begin():
        await db.execute(
            update(AgentVersion).where(AgentVersion.id == "version-a").values(manifest={})
        )
        db.add_all([make_run(f"legacy-{index}") for index in range(30)])
    queries = []

    def record(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("SELECT runs.id "):
            queries.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        execution = await runs.load_execution_request("a", "current")
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
    assert execution.completed_run_authority is None
    assert not queries


@pytest.mark.parametrize(
    "capabilities",
    [
        "prefix-completed-turn-history-v1-suffix",
        None,
        ["unknown"],
        ["completed-turn-history-v1", "completed-turn-history-v1"],
    ],
)
async def test_malformed_stored_capability_refused_with_safe_service_error(store, capabilities):
    factory, _ = store
    async with factory() as db, db.begin():
        await db.execute(
            update(AgentVersion)
            .where(AgentVersion.id == "version-a")
            .values(manifest={"capabilities": capabilities})
        )
    with pytest.raises(ServiceError) as exc:
        await runs.load_execution_request("a", "current")
    assert exc.value.status_code == 409
    assert exc.value.code == "invalid_agent_capabilities"
    assert "prefix" not in exc.value.message
