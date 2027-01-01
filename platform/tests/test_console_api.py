"""Console reads use real isolated SQLite rows and real API-key authentication."""

import asyncio
import io
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from botocore.exceptions import ClientError, ReadTimeoutError
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from dxscale.api.main import app
from dxscale.db.models import (
    Agent,
    AgentVersion,
    APIKey,
    Artifact,
    Base,
    Event,
    Run,
    Session,
    Tenant,
)
from dxscale.services import auth, console, registry, runs
from dxscale.services.auth import hash_key

READ_PATHS = [
    "/v1/console/overview", "/v1/agents", "/v1/agents/a2",
    "/v1/agents/a2/versions", "/v1/sessions", "/v1/sessions/s2", "/v1/runs",
    "/v1/console/runs/r3",
]


def headers(token="viewer"):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def client(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'console.db'}")

    @event.listens_for(engine.sync_engine, "connect")
    def enable_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(auth, "get_session_factory", lambda: factory)
    monkeypatch.setattr(console, "get_session_factory", lambda: factory)
    monkeypatch.setattr(registry, "get_session_factory", lambda: factory)
    monkeypatch.setattr(runs, "get_session_factory", lambda: factory)
    async with factory() as db, db.begin():
        db.add_all([
            Tenant(id="ta", name="Tenant A", budget_usd=Decimal("42.123456"),
                   reserved_usd=Decimal("2.5"), spent_usd=Decimal("1.25"),
                   active_runs=2, allowed_tools=["sql"]),
            Tenant(id="tb", name="Foreign tenant"),
        ])
        await db.flush()
        for role in ("viewer", "runner", "deployer", "admin", "unsupported"):
            db.add(APIKey(id=role, tenant_id="ta", roles=[role], key_hash=hash_key(role)))
        db.add(APIKey(id="foreign", tenant_id="tb", roles=["admin"], key_hash=hash_key("foreign")))
        db.add(APIKey(id="revoked", tenant_id="ta", roles=["admin"], revoked=True,
                      key_hash=hash_key("revoked")))
        db.add_all([Agent(id="a1", tenant_id="ta", name="Literal % agent"),
                    Agent(id="a2", tenant_id="ta", name="Alpha"),
                    Agent(id="a3", tenant_id="ta", name="Beta"),
                    Agent(id="foreign-agent", tenant_id="tb", name="Secret")])
        await db.flush()
        for version_id, agent_id, tenant_id in (
            ("v1", "a1", "ta"), ("v2", "a2", "ta"), ("v3", "a2", "ta"),
            ("foreign-version", "foreign-agent", "tb"),
        ):
            db.add(AgentVersion(
                id=version_id, tenant_id=tenant_id, agent_id=agent_id,
                image="registry/image@sha256:" + "a" * 64, entrypoint=["python", "agent.py"],
                allowed_tools=["sql"], manifest={"capabilities": [], "limits": {"cpus": 1}},
            ))
        await db.flush()
        for number in range(1, 6):
            db.add(Session(id=f"s{number}", tenant_id="ta", agent_version_id="v2",
                           workspace_key=f"private/workspace/{number}", sdk_session_id="sdk-secret"))
        db.add(Session(id="foreign-session", tenant_id="tb", agent_version_id="foreign-version",
                       workspace_key="foreign/private/workspace"))
        await db.flush()
        now = datetime(2026, 11, 18, tzinfo=UTC)
        for number, state in enumerate(console.STATES, start=1):
            db.add(Run(
                id=f"r{number}", tenant_id="ta", session_id=f"s{number}",
                agent_version_id="v2", status=state, task="T" * 500 + "hidden-tail",
                limits={"cpus": 1, "max_cost_usd": 2, "timeout_seconds": 60},
                idempotency_key=f"key-{number}", fingerprint="private-fingerprint",
                execution_attempt_token="private-token", execution_id="private-execution",
                reserved_usd=1, created_at=now - timedelta(days=number),
                finished_at=now if number >= 3 else None, cancel_requested=number == 2,
                result={"cost_usd": 0.125, "output": "private-full-output"} if number == 3 else (
                    {"cost_usd": 9, "error_code": "sdk_cost_unknown", "output": "private-output"}
                    if number == 4 else None
                ),
            ))
        db.add(Run(id="foreign-run", tenant_id="tb", session_id="foreign-session",
                   agent_version_id="foreign-version", status="completed", task="Foreign task",
                   limits={}, idempotency_key="foreign-key", fingerprint="foreign-fingerprint",
                   reserved_usd=1, created_at=now))
        await db.flush()
        db.add(Event(tenant_id="ta", run_id="r3", sequence=1, event_key="done",
                     type="run.completed", payload={"message": "test"}, schema_version=1,
                     created_at=now))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client
    await engine.dispose()


@pytest.mark.parametrize("path", READ_PATHS)
async def test_all_console_routes_enforce_authentication_and_roles(client, path):
    for token, expected in ((None, 401), ("invalid", 401), ("revoked", 401), ("unsupported", 403)):
        response = await client.get(path, headers=headers(token) if token else {})
        assert response.status_code == expected
        assert response.headers["cache-control"] == "no-store"
    for role in ("viewer", "runner", "deployer", "admin"):
        response = await client.get(path, headers=headers(role))
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"


async def test_overview_has_tenant_money_counts_states_and_chronological_recent_runs(client):
    result = (await client.get("/v1/console/overview", headers=headers())).json()
    assert result["tenant"] == {
        "id": "ta", "name": "Tenant A", "roles": ["viewer"], "active_runs": 2,
        "concurrency_limit": 4, "budget_usd": "42.123456", "reserved_usd": "2.500000",
        "spent_usd": "1.250000", "allowed_tools": ["sql"],
    }
    assert result["counts"] == {"agents": 3, "versions": 3, "sessions": 5, "runs": 5}
    assert result["run_states"] == dict.fromkeys(console.STATES, 1)
    assert [run["id"] for run in result["recent_runs"]] == ["r1", "r2", "r3", "r4", "r5"]
    other = (await client.get("/v1/console/overview", headers=headers("foreign"))).json()
    assert other["counts"] == dict.fromkeys(("agents", "versions", "sessions", "runs"), 1)
    assert other["run_states"] == {**dict.fromkeys(console.STATES, 0), "completed": 1}


async def test_deployer_can_rename_and_archive_an_agent_without_losing_runs(client):
    path = "/v1/agents/a2"
    deployer = headers("deployer")
    assert (await client.patch(path, json={"name": "Other"}, headers=headers())).status_code == 403
    assert (await client.delete(path, headers=headers("foreign"))).status_code == 404
    assert (await client.patch(path, json={"name": "Beta"}, headers=deployer)).status_code == 409
    updated = await client.patch(path, json={"name": "Alpha-renamed"}, headers=deployer)
    assert updated.status_code == 200
    assert (await client.get(path, headers=headers())).json() == {
        "id": "a2", "name": "Alpha-renamed", "version_count": 2,
    }

    assert (await client.delete(path, headers=deployer)).status_code == 204
    assert (await client.delete(path, headers=deployer)).status_code == 204
    assert (await client.get(path, headers=headers())).status_code == 404
    assert (await client.get(path + "/versions", headers=headers())).status_code == 404
    page = await client.get("/v1/agents", params={"q": "Alpha-renamed"}, headers=headers())
    assert page.json()["items"] == []
    admission = await client.post(
        "/v1/sessions/s5/runs", json={"agent_version_id": "v2", "task": "test"},
        headers={**headers("runner"), "Idempotency-Key": "archived-agent-run"},
    )
    assert admission.status_code == 404
    history = await client.get("/v1/console/runs/r3", headers=headers())
    assert history.json()["status"] == "completed"


@pytest.mark.parametrize("path,ids", [
    ("/v1/agents", ["a3", "a2", "a1"]),
    ("/v1/agents/a2/versions", ["v3", "v2"]),
    ("/v1/sessions", ["s5", "s4", "s3", "s2", "s1"]),
    ("/v1/runs", ["r5", "r4", "r3", "r2", "r1"]),
])
async def test_stable_descending_pagination(client, path, ids):
    seen, cursor = [], None
    for _ in range(10):
        params = {"limit": 1}
        if cursor:
            params["after"] = cursor
        response = await client.get(path, params=params, headers=headers())
        assert response.status_code == 200
        page = response.json()
        seen.extend(item["id"] for item in page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == ids
    assert cursor is None


@pytest.mark.parametrize("path,cursor", [
    ("/v1/agents", "foreign-agent"), ("/v1/agents", "missing"),
    ("/v1/agents/a2/versions", "v1"), ("/v1/agents/a2/versions", "foreign-version"),
    ("/v1/sessions", "foreign-session"), ("/v1/runs", "foreign-run"),
    ("/v1/runs?status=completed", "r1"),
])
async def test_cursors_must_exist_in_current_tenant_collection(client, path, cursor):
    response = await client.get(
        path.split("?")[0],
        params={"after": cursor, **({"status": "completed"} if "?" in path else {})},
        headers=headers(),
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_cursor"


@pytest.mark.parametrize("path", [
    "/v1/agents/foreign-agent", "/v1/agents/foreign-agent/versions",
    "/v1/sessions/foreign-session", "/v1/agents/missing", "/v1/sessions/missing",
    "/v1/console/runs/foreign-run", "/v1/console/runs/missing",
])
async def test_details_never_disclose_foreign_resources(client, path):
    response = await client.get(path, headers=headers())
    assert response.status_code == 404
    assert response.json() == {"error": {"code": "not_found", "message": "Resource not found"}}


async def test_search_counts_version_and_session_projections(client):
    result = (await client.get("/v1/agents?q=ALP", headers=headers())).json()
    assert result["items"] == [{"id": "a2", "name": "Alpha", "version_count": 2}]
    literal = (await client.get("/v1/agents", params={"q": "%"}, headers=headers())).json()
    assert [row["id"] for row in literal["items"]] == ["a1"]
    assert (await client.get("/v1/agents/a2", headers=headers())).json() == result["items"][0]
    session = (await client.get("/v1/sessions/s2", headers=headers())).json()
    assert session == {"id": "s2", "agent_version_id": "v2", "run_count": 1}
    versions = (await client.get("/v1/agents/a2/versions", headers=headers())).json()["items"]
    assert versions[0]["manifest"] == {"capabilities": [], "limits": {"cpus": 1}}
    assert set(versions[0]) == {"id", "agent_id", "image", "entrypoint", "allowed_tools", "manifest"}


@pytest.mark.parametrize("params,ids", [
    ({"status": "completed"}, ["r3"]),
    ({"agent_id": "a2", "session_id": "s2", "status": "running"}, ["r2"]),
    ({"agent_id": "a1"}, []), ({"agent_id": "foreign-agent"}, []),
    ({"session_id": "foreign-session"}, []), ({"status": "failed", "session_id": "s2"}, []),
])
async def test_run_filters_intersect_and_remain_tenant_scoped(client, params, ids):
    response = await client.get("/v1/runs", params=params, headers=headers())
    assert response.status_code == 200
    assert [row["id"] for row in response.json()["items"]] == ids


async def test_summaries_bound_tasks_preserve_unknown_cost_and_omit_private_fields(client):
    response = await client.get("/v1/runs", headers=headers())
    rows = {row["id"]: row for row in response.json()["items"]}
    assert rows["r3"]["cost_usd"] == 0.125 and rows["r3"]["cost_status"] == "known"
    for run_id in ("r1", "r2", "r4", "r5"):
        assert rows[run_id]["cost_usd"] is None
        assert rows[run_id]["cost_status"] == "unknown"
    assert rows["r2"]["cancel_requested"] is True
    assert all(len(row["task_preview"]) == 200 for row in rows.values())
    assert all(set(row) == {
        "id", "agent_id", "agent_name", "agent_version_id", "session_id", "status",
        "cancel_requested", "created_at", "finished_at", "task_preview", "cost_usd", "cost_status",
    } for row in rows.values())
    for path in ("/v1/runs", "/v1/console/overview", "/v1/sessions"):
        text = (await client.get(path, headers=headers())).text
        assert not any(secret in text for secret in (
            "private-", "private/", "sdk-secret", "hidden-tail", "Foreign task", "foreign-run",
        ))


@pytest.mark.parametrize("path,params", [
    ("/v1/runs", {"status": "invalid"}), ("/v1/runs", {"agent_id": ""}),
    ("/v1/runs", {"session_id": "x" * 37}), ("/v1/agents", {"q": "x" * 256}),
    *[(path, {"limit": limit}) for path in (
        "/v1/agents", "/v1/agents/a2/versions", "/v1/sessions", "/v1/runs"
    ) for limit in (0, -1, 101, "nope")],
    ("/v1/runs", {"after": ""}), ("/v1/runs", {"after": "x" * 37}),
])
async def test_invalid_query_parameters_are_rejected_without_caching(client, path, params):
    response = await client.get(path, params=params, headers=headers())
    assert response.status_code == 422
    assert response.headers["cache-control"] == "no-store"


async def test_empty_tenant_has_zero_counts_and_no_invented_cost_or_activity(client):
    async with console.get_session_factory()() as db, db.begin():
        db.add(Tenant(id="empty", name="Empty"))
        await db.flush()
        db.add(APIKey(id="empty-key", tenant_id="empty", roles=["viewer"],
                      key_hash=hash_key("empty-key")))
    response = await client.get("/v1/console/overview", headers=headers("empty-key"))
    result = response.json()
    assert result["counts"] == dict.fromkeys(("agents", "versions", "sessions", "runs"), 0)
    assert result["run_states"] == dict.fromkeys(console.STATES, 0)
    assert result["recent_runs"] == []
    for path in ("/v1/agents", "/v1/sessions", "/v1/runs"):
        assert (await client.get(path, headers=headers("empty-key"))).json() == {
            "items": [], "next_cursor": None,
        }


async def test_overview_recent_runs_are_bounded_with_id_tiebreaker(client):
    async with console.get_session_factory()() as db, db.begin():
        for number in range(12):
            db.add(Run(
                id=f"tie-{number:02}", tenant_id="ta", session_id="s1", agent_version_id="v2",
                status="completed", task="tie", limits={}, idempotency_key=f"tie-{number}",
                fingerprint="tie", reserved_usd=0, created_at=datetime(2027, 1, 1, tzinfo=UTC),
            ))
    result = (await client.get("/v1/console/overview", headers=headers())).json()
    assert result["counts"]["runs"] == 17
    assert [row["id"] for row in result["recent_runs"]] == [
        f"tie-{number:02}" for number in range(11, 1, -1)
    ]


async def test_new_resources_ahead_of_cursor_do_not_shift_subsequent_pages(client):
    first = (await client.get("/v1/agents?limit=2", headers=headers())).json()
    assert first["next_cursor"] == "a2"
    async with console.get_session_factory()() as db, db.begin():
        db.add(Agent(id="a9", tenant_id="ta", name="New agent"))
    second = (await client.get(
        "/v1/agents", params={"limit": 2, "after": first["next_cursor"]}, headers=headers()
    )).json()
    assert [row["id"] for row in second["items"]] == ["a1"]
    assert second["next_cursor"] is None


@pytest.mark.parametrize("run_id", ["r1", "r3", "r4"])
async def test_console_run_detail_extends_existing_public_envelope_safely(client, run_id):
    original = (await client.get(f"/v1/runs/{run_id}", headers=headers())).json()
    response = await client.get(f"/v1/console/runs/{run_id}", headers=headers())
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    detail = response.json()
    assert detail == {
        **original,
        "task": "T" * 500 + "hidden-tail",
        "limits": {"cpus": 1, "max_cost_usd": 2, "timeout_seconds": 60},
        "finished_at": None if run_id == "r1" else "2026-11-18T00:00:00",
        "agent_id": "a2",
        "agent_name": "Alpha",
    }
    assert not {"task", "limits", "finished_at", "agent_id", "agent_name"}.intersection(original)
    assert not any(secret in response.text for secret in (
        "private-token", "private-execution", "private-fingerprint", "private/workspace",
        "sdk-secret", "key_hash", "execution_attempt_token", "execution_id", "workspace_key",
        "idempotency_key", "fingerprint",
    ))
    if run_id == "r4":
        assert detail["result"]["cost_usd"] is None
        assert detail["result"]["cost_status"] == "unknown"
        assert detail["result"]["budget_reservation"] == "held"
    elif run_id == "r3":
        assert detail["result"] == {"cost_usd": 0.125, "output": "private-full-output"}


async def test_console_detail_cannot_select_tenant_from_query_parameters(client):
    response = await client.get(
        "/v1/console/runs/foreign-run?tenant_id=tb", headers=headers()
    )
    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-store"
    response = await client.get("/v1/console/runs/foreign-run", headers=headers("foreign"))
    assert response.status_code == 200
    assert response.json()["task"] == "Foreign task"
    assert (await client.get("/v1/console/runs/r3", headers=headers("foreign"))).status_code == 404


async def test_execution_events_include_durable_timestamp(client):
    response = await client.get("/v1/runs/r3/events", headers=headers())
    assert response.status_code == 200
    import json

    data = next(line[6:] for line in response.text.splitlines() if line.startswith("data: "))
    event = json.loads(data)
    assert event["created_at"] == "2026-11-18T00:00:00+00:00"
    assert event["sequence"] == 1



class DownloadBody(io.BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.read_sizes = []
        self.failure = None

    def read(self, size=-1):
        self.read_sizes.append(size)
        if self.failure:
            raise self.failure
        return super().read(size)


@pytest.fixture
async def download_store(client, monkeypatch):
    body = DownloadBody(b"<html>report</html>")
    state = SimpleNamespace(body=body, content_length=18, failure=None, calls=[], closed=False)

    def get_object(**kwargs):
        state.calls.append(kwargs)
        if state.failure:
            raise state.failure
        return {"Body": state.body, "ContentLength": state.content_length}

    def close():
        state.closed = True

    state.get_object = get_object
    state.close = close
    store = SimpleNamespace(client=state, bucket="internal-reports")
    monkeypatch.setattr(console.S3ReportStore, "from_settings", lambda: store)
    async with console.get_session_factory()() as db, db.begin():
        db.add_all([
            Artifact(id="download", tenant_id="ta", run_id="r3", object_key="ta/r3/report.json",
                     filename="report.json", media_type="text/html", size_bytes=18),
            Artifact(id="other-run-artifact", tenant_id="ta", run_id="r4",
                     object_key="ta/r4/report.json", filename="other.json",
                     media_type="application/json", size_bytes=18),
            Artifact(id="foreign-artifact", tenant_id="tb", run_id="foreign-run",
                     object_key="tb/foreign-run/report.json", filename="foreign.json",
                     media_type="application/json", size_bytes=18),
        ])
    yield state
    if not state.body.closed:
        state.body.close()


DOWNLOAD = "/v1/console/runs/r3/artifacts/download/download"


async def test_artifact_download_auth_roles_and_attachment_safety(client, download_store):
    for token, expected in ((None, 401), ("invalid", 401), ("revoked", 401), ("unsupported", 403)):
        response = await client.get(DOWNLOAD, headers=headers(token) if token else {})
        assert response.status_code == expected
        assert response.headers["cache-control"] == "no-store"
    assert download_store.calls == []
    for role in ("viewer", "runner", "deployer", "admin"):
        download_store.body = DownloadBody(b"<html>report</html>")
        response = await client.get(DOWNLOAD, headers=headers(role))
        assert response.status_code == 200
        assert response.content == b"<html>report</html>"
        assert response.headers["content-type"] == "application/octet-stream"
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["content-disposition"] == (
            'attachment; filename="report.json"; filename*=UTF-8\'\'report.json'
        )
        assert download_store.body.closed
        assert download_store.body.read_sizes == [console.ARTIFACT_MAX_BYTES + 1]
    assert download_store.calls == [
        {"Bucket": "internal-reports", "Key": "ta/r3/report.json"}
    ] * 4
    assert download_store.closed


@pytest.mark.parametrize("path,token", [
    (DOWNLOAD, "foreign"),
    ("/v1/console/runs/r3/artifacts/foreign-artifact/download", "viewer"),
    ("/v1/console/runs/foreign-run/artifacts/foreign-artifact/download", "viewer"),
    ("/v1/console/runs/r3/artifacts/other-run-artifact/download", "viewer"),
    ("/v1/console/runs/r4/artifacts/download/download", "viewer"),
    ("/v1/console/runs/r3/artifacts/missing/download", "viewer"),
])
async def test_artifact_download_scopes_tenant_run_and_id_before_storage(
    client, download_store, path, token,
):
    response = await client.get(path, headers=headers(token))
    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-store"
    assert download_store.calls == []


@pytest.mark.parametrize("key", [
    "tb/r3/report.json", "ta/r30/report.json", "ta/r3/../secret", "ta/r3/reports/../../secret",
    "https://outside.invalid/ta/r3/report.json",
])
async def test_artifact_bad_object_scope_is_rejected_before_storage(client, download_store, key):
    async with console.get_session_factory()() as db, db.begin():
        artifact = await db.get(Artifact, "download")
        artifact.object_key = key
    response = await client.get(DOWNLOAD, headers=headers())
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "artifact_scope"
    assert download_store.calls == []


@pytest.mark.parametrize("source", ["database", "storage", "actual"])
async def test_artifact_download_size_limits_always_close_open_body(client, download_store, source):
    if source == "database":
        async with console.get_session_factory()() as db, db.begin():
            artifact = await db.get(Artifact, "download")
            artifact.size_bytes = console.ARTIFACT_MAX_BYTES + 1
    elif source == "storage":
        download_store.content_length = console.ARTIFACT_MAX_BYTES + 1
    else:
        download_store.body.close()
        download_store.body = DownloadBody(b"x" * (console.ARTIFACT_MAX_BYTES + 2))
    response = await client.get(DOWNLOAD, headers=headers())
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "artifact_too_large"
    assert response.headers["cache-control"] == "no-store"
    if source == "database":
        assert download_store.calls == []
    else:
        assert download_store.body.closed
        assert download_store.closed
        assert download_store.body.read_sizes == (
            [] if source == "storage" else [console.ARTIFACT_MAX_BYTES + 1]
        )


async def test_artifact_exact_size_limit_is_accepted(client, download_store):
    download_store.body.close()
    download_store.body = DownloadBody(b"x" * console.ARTIFACT_MAX_BYTES)
    download_store.content_length = console.ARTIFACT_MAX_BYTES
    response = await client.get(DOWNLOAD, headers=headers())
    assert response.status_code == 200
    assert len(response.content) == console.ARTIFACT_MAX_BYTES
    assert download_store.body.closed


@pytest.mark.parametrize("failure", [
    ClientError({"Error": {"Code": "AccessDenied", "Message": "secret bucket and key"}}, "GetObject"),
    ReadTimeoutError(endpoint_url="http://private-storage/secret"),
    OSError("private storage credentials"),
])
@pytest.mark.parametrize("stage", ["get", "read"])
async def test_storage_failures_are_safe_and_close_resources(client, download_store, failure, stage):
    if stage == "get":
        download_store.failure = failure
    else:
        download_store.body.failure = failure
    response = await client.get(DOWNLOAD, headers=headers())
    assert response.status_code == 502
    assert response.json() == {"error": {
        "code": "artifact_unavailable", "message": "Artifact download is unavailable",
    }}
    assert response.headers["cache-control"] == "no-store"
    assert download_store.closed
    if stage == "read":
        assert download_store.body.closed


async def test_artifact_timeout_returns_safely_and_worker_still_closes_body(
    client, download_store, monkeypatch,
):
    release, closed = threading.Event(), threading.Event()
    original_get = download_store.get_object
    original_close = download_store.close

    def slow_get(**kwargs):
        release.wait(1)
        return original_get(**kwargs)

    def close():
        original_close()
        closed.set()

    download_store.get_object = slow_get
    download_store.close = close
    monkeypatch.setattr(console, "ARTIFACT_TIMEOUT_SECONDS", 0.01)
    try:
        response = await client.get(DOWNLOAD, headers=headers())
        assert response.status_code == 504
        assert response.json()["error"]["code"] == "artifact_timeout"
        assert response.headers["cache-control"] == "no-store"
    finally:
        release.set()
        assert await asyncio.to_thread(closed.wait, 1)
    assert download_store.body.closed


@pytest.mark.parametrize("filename", [
    '../path/über "report".html\r\nX-Injected: true', r"C:\private\report.html", "...",
])
async def test_artifact_filename_is_sanitized_and_rfc5987_encoded(client, download_store, filename):
    async with console.get_session_factory()() as db, db.begin():
        artifact = await db.get(Artifact, "download")
        artifact.filename = filename
    response = await client.get(DOWNLOAD, headers=headers())
    assert response.status_code == 200
    disposition = response.headers["content-disposition"]
    assert disposition.startswith('attachment; filename="')
    assert "filename*=UTF-8''" in disposition
    assert not any(c in disposition for c in ("\r", "\n", "\\", "/", "über"))
    assert "x-injected" not in response.headers
    if "über" in filename:
        assert "%C3%BCber%20%22report%22.htmlX-Injected%3A%20true" in disposition
    elif filename == "...":
        assert 'filename="artifact.bin"' in disposition
    else:
        assert 'filename="report.html"' in disposition


async def test_artifact_storage_initialization_failure_is_safe(client, download_store, monkeypatch):
    def unavailable():
        raise OSError("private endpoint and credentials")

    monkeypatch.setattr(console.S3ReportStore, "from_settings", unavailable)
    response = await client.get(DOWNLOAD, headers=headers())
    assert response.status_code == 502
    assert response.json() == {"error": {
        "code": "artifact_unavailable", "message": "Artifact download is unavailable",
    }}
    assert download_store.calls == []


async def test_local_owner_session_uses_real_tenant_checks(client, tmp_path, monkeypatch):
    credential = tmp_path / "owner.json"
    credential.write_text('{"api_key":"admin"}')
    monkeypatch.setenv("DXSCALE_CONSOLE_ADMIN_CREDENTIAL_FILE", str(credential))
    monkeypatch.setenv("DXSCALE_CONSOLE_ORIGIN", "http://localhost:58001")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:58001") as browser:
        assert (await browser.post("/v1/console/session", headers={"Origin": "http://localhost:58001"})).status_code == 200
        overview = await browser.get("/v1/console/overview")
        assert overview.status_code == 200 and overview.json()["tenant"]["id"] == "ta"
        assert (await browser.get("/v1/console/runs/r3")).status_code == 200
        assert (await browser.get("/v1/console/runs/foreign-run")).status_code == 404
        assert (await browser.get("/v1/agents/foreign-agent")).status_code == 404
        assert (await browser.get("/v1/api-keys")).status_code == 401
