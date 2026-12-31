"""Exercise the v1 engine as a bearer-authenticated HTTP consumer without providers."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from dxscale.api.main import app
from dxscale.contracts.execution import ExecutionEvent, ExecutionResult
from dxscale.contracts.source_provenance import SourceBuildBinding
from dxscale.db import session as database
from dxscale.db.models import APIKey, Base, Tenant
from dxscale.services import registry, runs
from dxscale.services.auth import hash_key
from dxscale.settings import Settings

FIRST_IMAGE = "registry.example.invalid/fixture@sha256:" + "a" * 64
SECOND_IMAGE = "registry.example.invalid/fixture@sha256:" + "b" * 64
UNAPPROVED_IMAGE = "registry.example.invalid/fixture@sha256:" + "c" * 64
ENTRYPOINT = ["python", "fixture.py"]
RUN_HEADERS = {"Idempotency-Key": "fixture-first-request"}
SAMPLES = "/v1/console/samples"
SAMPLE_DEPLOY = f"{SAMPLES}/langgraph/deploy"
WORKSPACE_A = {"X-DxScale-Expected-Workspace": "workspace-a"}
WORKSPACE_B = {"X-DxScale-Expected-Workspace": "workspace-b"}
TASK = "Summarize the synthetic inventory."
SOURCE_BUILD = {
    "repository_id": "repository-fixture",
    "commit_sha": "a1" * 20,
    "build_id": "build-fixture",
    "image_digest": FIRST_IMAGE.split("@")[1],
}


@pytest.fixture
async def engine_api(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'engine-api.db'}")

    @event.listens_for(engine.sync_engine, "connect")
    def enable_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(database, "_factory", factory)
    settings = SimpleNamespace(
        approved_agent_images=[FIRST_IMAGE, SECOND_IMAGE],
        approved_source_builds=[],
        console_sample_image=None,
    )
    monkeypatch.setattr(registry, "get_settings", lambda: settings)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with factory() as db, db.begin():
            db.add_all([Tenant(id=scope, name=scope) for scope in ("workspace-a", "workspace-b")])
            await db.flush()
            for token, scope, roles in (
                ("fixture-a", "workspace-a", ["deployer", "runner"]),
                ("fixture-b", "workspace-b", ["deployer", "runner"]),
                ("fixture-viewer", "workspace-a", ["viewer"]),
                ("fixture-admin-a", "workspace-a", ["admin"]),
                ("fixture-admin-b", "workspace-b", ["admin"]),
            ):
                db.add(APIKey(tenant_id=scope, key_hash=hash_key(token), roles=roles))
        yield settings
    finally:
        await engine.dispose()


def client(token):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://engine.test",
        headers={"Authorization": f"Bearer {token}"},
    )


def response_json(response, status):
    assert response.status_code == status, response.text
    return response.json()


def assert_error(response, status, code):
    assert response_json(response, status)["error"]["code"] == code


async def create_agent(api):
    return response_json(await api.post("/v1/agents", json={"name": "fixture"}), 201)["id"]


async def publish(api, agent_id, image):
    return await api.post(
        f"/v1/agents/{agent_id}/versions",
        json={"image": image, "entrypoint": ENTRYPOINT},
    )


async def create_session(api):
    return response_json(await api.post("/v1/sessions", json={}), 201)["id"]


def source_binding(workspace_id="workspace-a", image=FIRST_IMAGE, source_build=SOURCE_BUILD):
    return SourceBuildBinding(workspace_id=workspace_id, image=image, source_build=source_build)


def test_source_build_bindings_validate_operator_configuration(monkeypatch):
    config = source_binding().model_dump()
    monkeypatch.setenv("DXSCALE_APPROVED_SOURCE_BUILDS", json.dumps([config]))
    assert Settings(_env_file=None).approved_source_builds == [source_binding()]

    monkeypatch.setenv("DXSCALE_APPROVED_SOURCE_BUILDS", json.dumps([config, config]))
    with pytest.raises(ValidationError, match="one binding per workspace"):
        Settings(_env_file=None)

    invalid = {**config, "image": SECOND_IMAGE}
    monkeypatch.setenv("DXSCALE_APPROVED_SOURCE_BUILDS", json.dumps([invalid]))
    with pytest.raises(ValidationError, match="digest must match the bound image"):
        Settings(_env_file=None)


async def test_v1_source_publication_requires_exact_binding_and_image_approval(engine_api):
    engine_api.approved_source_builds = [source_binding()]
    async with client("fixture-a") as owner, client("fixture-b") as foreign:
        owner_path = f"/v1/agents/{await create_agent(owner)}/versions"
        foreign_path = f"/v1/agents/{await create_agent(foreign)}/versions"
        body = {"image": FIRST_IMAGE, "entrypoint": ENTRYPOINT, "source_build": SOURCE_BUILD}

        assert_error(await foreign.post(owner_path, json=body), 404, "not_found")
        assert_error(await foreign.post(foreign_path, json=body), 422, "unapproved_source_build")
        assert_error(await owner.post(owner_path, json={
            **body, "source_build": {**SOURCE_BUILD, "commit_sha": "b2" * 20},
        }), 422, "unapproved_source_build")
        same_digest = FIRST_IMAGE.replace("/fixture@", "/different@")
        engine_api.approved_agent_images.append(same_digest)
        assert_error(await owner.post(owner_path, json={**body, "image": same_digest}),
                     422, "unapproved_source_build")
        assert_error(await owner.post(owner_path, json={**body, "image": SECOND_IMAGE}),
                     422, "source_digest_mismatch")
        engine_api.approved_agent_images.remove(FIRST_IMAGE)
        assert_error(await owner.post(owner_path, json=body), 422, "unapproved_image")
        assert response_json(await owner.get(owner_path), 200)["items"] == []

        engine_api.approved_agent_images.append(FIRST_IMAGE)
        engine_api.approved_source_builds.append(source_binding("workspace-b"))
        local = response_json(await owner.post(owner_path, json=body), 201)
        other = response_json(await foreign.post(foreign_path, json=body), 201)
        assert local["id"] != other["id"]
        assert local["source_build"] == other["source_build"] == SOURCE_BUILD
        assert_error(await foreign.get(owner_path), 404, "not_found")


@pytest.mark.parametrize(("field", "value"), [
    ("commit_sha", "main"),
    ("commit_sha", "a" * 39),
    ("commit_sha", "0" * 40),
    ("image_digest", "sha256:" + "a" * 63),
    ("repository_id", "https://source.example.invalid/repository"),
    ("build_id", ""),
    ("workspace_id", "workspace-b"),
])
async def test_v1_source_publication_rejects_invalid_identity(engine_api, field, value):
    async with client("fixture-a") as owner:
        path = f"/v1/agents/{await create_agent(owner)}/versions"
        result = await owner.post(path, json={
            "image": FIRST_IMAGE,
            "entrypoint": ENTRYPOINT,
            "source_build": {**SOURCE_BUILD, field: value},
        })
        assert any(issue["loc"] == ["body", "source_build", field]
                   for issue in response_json(result, 422)["detail"])


async def test_v1_source_publication_replays_and_keeps_persisted_provenance(engine_api):
    engine_api.approved_source_builds = [source_binding()]
    async with client("fixture-a") as owner:
        path = f"/v1/agents/{await create_agent(owner)}/versions"
        body = {
            "image": FIRST_IMAGE,
            "entrypoint": ENTRYPOINT,
            "source_build": SOURCE_BUILD,
            "manifest": {"fixture": "synthetic", "flag": True},
            "limits": {"timeout_seconds": 120},
        }
        first, second = await asyncio.gather(*(owner.post(path, json=body) for _ in range(2)))
        version = response_json(first, 201)
        assert response_json(second, 201) == version
        assert version["id"] == version["agent_version_id"]

        for change in (
            {"entrypoint": ["python", "different.py"]},
            {"limits": {"timeout_seconds": 240}},
            {"manifest": {"fixture": "synthetic", "flag": 1}},
            {"source_build": {**SOURCE_BUILD, "commit_sha": "b2" * 20}},
        ):
            assert_error(await owner.post(path, json={**body, **change}),
                         409, "source_build_conflict")

        engine_api.approved_source_builds = []
        assert_error(await owner.post(path, json=body), 422, "unapproved_source_build")

    async with client("fixture-a") as reopened:
        saved, = response_json(await reopened.get(path), 200)["items"]
        assert saved["id"] == version["id"]
        assert saved["source_build"] == SOURCE_BUILD
        assert saved["manifest"]["fixture"] == "synthetic"
        assert saved["manifest"]["limits"]["timeout_seconds"] == 120
        assert registry.SOURCE_BUILD_MANIFEST_KEY not in saved["manifest"]


async def test_v1_source_publication_concurrent_conflict_keeps_one_version(engine_api):
    engine_api.approved_source_builds = [source_binding()]
    async with client("fixture-a") as owner:
        path = f"/v1/agents/{await create_agent(owner)}/versions"
        body = {"image": FIRST_IMAGE, "entrypoint": ENTRYPOINT, "source_build": SOURCE_BUILD}
        requests = (body, {**body, "entrypoint": ["python", "different.py"]})
        outcomes = await asyncio.gather(*(owner.post(path, json=payload) for payload in requests))
        assert sorted(response.status_code for response in outcomes) == [201, 409]
        success, conflict = sorted(outcomes, key=lambda response: response.status_code)
        assert_error(conflict, 409, "source_build_conflict")
        saved, = response_json(await owner.get(path), 200)["items"]
        assert saved["id"] == success.json()["id"]
        assert saved["entrypoint"] == success.json()["entrypoint"]


async def test_v1_image_publication_keeps_legacy_manifest_and_separate_versions(engine_api):
    engine_api.approved_source_builds = [source_binding()]
    async with client("fixture-a") as owner:
        path = f"/v1/agents/{await create_agent(owner)}/versions"
        body = {
            "image": FIRST_IMAGE,
            "entrypoint": ENTRYPOINT,
            "manifest": {registry.SOURCE_BUILD_MANIFEST_KEY: SOURCE_BUILD},
        }
        first = response_json(await owner.post(path, json=body), 201)
        second = response_json(await owner.post(path, json=body), 201)
        assert first["id"] != second["id"]
        assert "source_build" not in first
        assert_error(await owner.post(path, json={**body, "source_build": SOURCE_BUILD}),
                     422, "invalid_manifest")
        saved = response_json(await owner.get(path), 200)["items"]
        assert {version["id"] for version in saved} == {first["id"], second["id"]}
        assert all("source_build" not in version for version in saved)
        assert all(version["manifest"][registry.SOURCE_BUILD_MANIFEST_KEY] == SOURCE_BUILD
                   for version in saved)


async def test_v1_admission_replays_within_the_workspace(engine_api):
    async with client("fixture-a") as owner, client("fixture-b") as foreign:
        owner_agent = await create_agent(owner)
        refused = await publish(owner, owner_agent, UNAPPROVED_IMAGE)
        assert_error(refused, 422, "unapproved_image")
        approved = response_json(await publish(owner, owner_agent, FIRST_IMAGE), 201)
        assert approved["image"] == FIRST_IMAGE
        assert approved["entrypoint"] == ENTRYPOINT
        owner_session = await create_session(owner)
        path = f"/v1/sessions/{owner_session}/runs"
        body = {"agent_version_id": approved["id"], "task": TASK}

        first = response_json(await owner.post(path, json=body, headers=RUN_HEADERS), 202)
        replay = response_json(await owner.post(path, json=body, headers=RUN_HEADERS), 202)
        assert first["status"] == "queued"
        assert replay == first
        defaults = {
            "timeout_seconds": 3600,
            "memory_mb": 2048,
            "cpus": 1,
            "max_cost_usd": 5,
            "pids_limit": 128,
        }
        explicit_replay = await owner.post(
            path, json={**body, "limits": defaults}, headers=RUN_HEADERS
        )
        assert response_json(explicit_replay, 202)["id"] == first["id"]
        conflict = await owner.post(
            path,
            json={**body, "task": "Changed task"},
            headers=RUN_HEADERS,
        )
        assert_error(conflict, 409, "idempotency_conflict")
        second_session = await create_session(owner)
        conflict = await owner.post(
            f"/v1/sessions/{second_session}/runs",
            json=body,
            headers=RUN_HEADERS,
        )
        assert_error(conflict, 409, "idempotency_conflict")

        denied = await foreign.post(path, json=body, headers=RUN_HEADERS)
        assert_error(denied, 404, "not_found")
        foreign_version = response_json(
            await publish(foreign, await create_agent(foreign), FIRST_IMAGE),
            201,
        )
        foreign_session = await create_session(foreign)
        foreign_path = f"/v1/sessions/{foreign_session}/runs"
        denied = await foreign.post(foreign_path, json=body, headers=RUN_HEADERS)
        assert_error(denied, 404, "not_found")
        foreign_body = {**body, "agent_version_id": foreign_version["id"]}
        conflict = await owner.post(foreign_path, json=foreign_body, headers=RUN_HEADERS)
        assert_error(conflict, 409, "idempotency_conflict")
        independent = response_json(
            await foreign.post(foreign_path, json=foreign_body, headers=RUN_HEADERS),
            202,
        )
        assert independent["id"] != first["id"]
        assert independent["status"] == "queued"

        for api, expected in ((owner, first), (foreign, independent)):
            history = response_json(await api.get("/v1/runs", params={"status": "queued"}), 200)
            assert [item["id"] for item in history["items"]] == [expected["id"]]
            assert history["next_cursor"] is None
        filtered = await foreign.get("/v1/runs", params={"session_id": owner_session})
        assert response_json(filtered, 200) == {"items": [], "next_cursor": None}


async def test_v1_saved_run_can_be_reopened_after_publishing_a_new_version(engine_api, monkeypatch):
    async with client("fixture-a") as owner:
        agent_id = await create_agent(owner)
        version = response_json(await publish(owner, agent_id, FIRST_IMAGE), 201)
        session_id = await create_session(owner)
        path = f"/v1/sessions/{session_id}/runs"
        body = {"agent_version_id": version["id"], "task": TASK}
        queued = response_json(await owner.post(path, json=body, headers=RUN_HEADERS), 202)
        run_id = queued["id"]
        run_path = f"/v1/runs/{run_id}"

        # Simulate trusted worker persistence without containers, object storage, or a provider.
        assert await runs.mark_running("workspace-a", run_id, "fixture-execution")
        result = {"summary": "Three synthetic items"}
        await runs.append_execution_event(
            "workspace-a",
            run_id,
            ExecutionEvent(event_key="fixture:summary", type="message", payload=result),
        )
        artifact = await runs.register_artifact(
            "workspace-a",
            run_id,
            object_key=f"workspace-a/{run_id}/summary.txt",
            filename="summary.txt",
            media_type="text/plain",
            size_bytes=21,
        )
        await runs.finish_run(
            "workspace-a",
            run_id,
            ExecutionResult(status="completed", cost_usd=0.25, result=result),
        )
        saved = response_json(await owner.get(run_path), 200)
        assert saved["status"] == "completed"
        assert saved["result"]["result"] == result
        assert saved["result"]["cost_usd"] == 0.25

        newer = response_json(await publish(owner, agent_id, SECOND_IMAGE), 201)
        assert newer["id"] != version["id"]
        versions = response_json(await owner.get(f"/v1/agents/{agent_id}/versions"), 200)
        assert {item["id"]: item["image"] for item in versions["items"]} == {
            version["id"]: FIRST_IMAGE,
            newer["id"]: SECOND_IMAGE,
        }
        repin = await owner.post(
            path,
            json={**body, "agent_version_id": newer["id"]},
            headers={"Idempotency-Key": "fixture-new-version"},
        )
        assert_error(repin, 409, "session_version_conflict")
        session = response_json(await owner.get(f"/v1/sessions/{session_id}"), 200)
        assert session["agent_version_id"] == version["id"]
        assert session["run_count"] == 1
        replay = response_json(await owner.post(path, json=body, headers=RUN_HEADERS), 202)
        assert replay == saved
        history_filter = {"session_id": session_id, "status": "completed"}
        saved_history = response_json(await owner.get("/v1/runs", params=history_filter), 200)

    artifacts_path = f"{run_path}/artifacts"
    artifact_path = f"{artifacts_path}/{artifact['id']}"
    console_path = f"/v1/console/runs/{run_id}"
    async with client("fixture-viewer") as reader:
        assert response_json(await reader.get(run_path), 200) == saved
        detail = response_json(await reader.get(console_path), 200)
        assert detail["result"] == saved["result"]
        assert detail["task"] == TASK
        assert detail["finished_at"] is not None
        history = response_json(await reader.get("/v1/runs", params=history_filter), 200)
        assert history == saved_history
        assert [item["id"] for item in history["items"]] == [run_id]
        assert history["items"][0]["agent_version_id"] == version["id"]
        assert history["items"][0]["cost_usd"] == 0.25
        listing = response_json(await reader.get(artifacts_path), 200)
        assert [(item["id"], item["download_url"]) for item in listing] == [
            (artifact["id"], artifact_path),
        ]
        async with asyncio.timeout(5):
            stream = await reader.get(saved["events_url"], headers={"Last-Event-ID": "1"})
        assert stream.status_code == 200, stream.text
        assert stream.headers["content-type"].startswith("text/event-stream")
        events = [
            json.loads(line.removeprefix("data: "))
            for line in stream.text.splitlines()
            if line.startswith("data: ")
        ]
        assert [(item["sequence"], item["type"]) for item in events] == [
            (2, "run.running"),
            (3, "message"),
            (4, "run.completed"),
        ]
        assert events[1]["payload"] == result

    storage_client = Mock(
        side_effect=AssertionError("Foreign reads must not access object storage"),
    )
    monkeypatch.setattr("boto3.client", storage_client)
    async with client("fixture-b") as foreign:
        for denied_path in (
            run_path,
            console_path,
            artifacts_path,
            artifact_path,
            f"{console_path}/artifacts/{artifact['id']}/download",
        ):
            assert_error(await foreign.get(denied_path), 404, "not_found")
    storage_client.assert_not_called()


async def test_v1_sample_deploy_uses_current_approved_image_and_workspace(engine_api):
    async with (
        client("fixture-a") as owner,
        client("fixture-b") as foreign,
        client("fixture-viewer") as reader,
    ):
        absent = await owner.get(SAMPLES, headers=WORKSPACE_A)
        assert response_json(absent, 200) == {"items": []}
        assert absent.headers["cache-control"] == "no-store"
        assert_error(
            await owner.post(SAMPLE_DEPLOY, json={}, headers=WORKSPACE_A), 404, "not_found",
        )
        engine_api.console_sample_image = UNAPPROVED_IMAGE
        assert response_json(await owner.get(SAMPLES, headers=WORKSPACE_A), 200) == {"items": []}
        assert_error(
            await owner.post(SAMPLE_DEPLOY, json={}, headers=WORKSPACE_A), 422, "unapproved_image",
        )
        malformed = "registry.example.invalid/fixture!@sha256:" + "a" * 64
        engine_api.approved_agent_images.append(malformed)
        engine_api.console_sample_image = malformed
        assert response_json(await owner.get(SAMPLES, headers=WORKSPACE_A), 200) == {"items": []}
        assert_error(
            await owner.post(SAMPLE_DEPLOY, json={}, headers=WORKSPACE_A), 422, "unapproved_image",
        )

        engine_api.console_sample_image = FIRST_IMAGE
        assert (await owner.get(SAMPLES)).status_code == 422
        assert (await owner.post(SAMPLE_DEPLOY, json={})).status_code == 422
        override = await owner.post(SAMPLE_DEPLOY, headers=WORKSPACE_A, json={"image": SECOND_IMAGE})
        assert override.status_code == 422
        assert_error(
            await reader.post(SAMPLE_DEPLOY, json={}, headers=WORKSPACE_A), 403, "forbidden",
        )
        assert_error(
            await owner.get(SAMPLES, headers=WORKSPACE_B), 409, "workspace_mismatch",
        )
        assert_error(
            await owner.post(SAMPLE_DEPLOY, headers=WORKSPACE_B, json={}), 409, "workspace_mismatch",
        )
        assert_error(
            await owner.post(f"{SAMPLES}/unknown/deploy", headers=WORKSPACE_A, json={}),
            404, "not_found",
        )

        listing = response_json(await reader.get(SAMPLES, headers=WORKSPACE_A), 200)
        (sample,) = listing["items"]
        assert sample["id"] == "langgraph"
        assert json.loads(sample["example_task"]) == {"a": 2, "b": 40}
        assert sample["agent_id"] is None
        assert sample["agent_version_id"] is None

        first = response_json(await owner.post(SAMPLE_DEPLOY, headers=WORKSPACE_A, json={}), 200)
        repeat = response_json(await owner.post(SAMPLE_DEPLOY, headers=WORKSPACE_A, json={}), 200)
        assert repeat == first
        listing = response_json(await owner.get(SAMPLES, headers=WORKSPACE_A), 200)
        assert listing == {"items": [{**sample, **first}]}
        assert response_json(await foreign.get(SAMPLES, headers=WORKSPACE_B), 200) == {"items": [sample]}
        foreign_deployment = response_json(
            await foreign.post(SAMPLE_DEPLOY, headers=WORKSPACE_B, json={}), 200,
        )
        assert all(foreign_deployment[key] != value for key, value in first.items())

        session = response_json(await owner.post("/v1/sessions", headers=WORKSPACE_A, json={}), 201)
        session_id = session["session_id"]
        queued = response_json(await owner.post(
            f"/v1/sessions/{session_id}/runs",
            headers={**RUN_HEADERS, **WORKSPACE_A},
            json={"agent_version_id": first["agent_version_id"], "task": sample["example_task"],
                  "limits": sample["limits"]},
        ), 202)
        assert queued["agent_version_id"] == first["agent_version_id"]

        engine_api.console_sample_image = SECOND_IMAGE
        assert response_json(await owner.get(SAMPLES, headers=WORKSPACE_A), 200) == {"items": [sample]}
        second = response_json(await owner.post(SAMPLE_DEPLOY, headers=WORKSPACE_A, json={}), 200)
        assert second["agent_id"] == first["agent_id"]
        assert second["agent_version_id"] != first["agent_version_id"]
        agent_id = first["agent_id"]
        history = response_json(await owner.get(f"/v1/agents/{agent_id}/versions"), 200)
        assert {version["id"]: version["image"] for version in history["items"]} == {
            first["agent_version_id"]: FIRST_IMAGE,
            second["agent_version_id"]: SECOND_IMAGE,
        }
        pinned = response_json(await owner.get(f"/v1/sessions/{session_id}"), 200)
        assert pinned["agent_version_id"] == first["agent_version_id"]


async def test_v1_sample_deploy_keeps_existing_agent_with_the_same_name(engine_api):
    engine_api.console_sample_image = FIRST_IMAGE
    async with client("fixture-a") as owner, client("fixture-b") as foreign:
        body = {"name": "langgraph-sample"}
        existing = response_json(await owner.post("/v1/agents", json=body), 201)
        assert_error(
            await owner.post(SAMPLE_DEPLOY, headers=WORKSPACE_A, json={}), 409, "sample_name_conflict",
        )
        agent_id = existing["agent_id"]
        history = response_json(await owner.get(f"/v1/agents/{agent_id}/versions"), 200)
        assert history["items"] == []
        response_json(await foreign.post(SAMPLE_DEPLOY, headers=WORKSPACE_B, json={}), 200)
        assert_error(await foreign.post("/v1/agents", json=body), 409, "sample_name_conflict")


async def test_loopback_workspace_rotation_rejects_stale_console_writes(engine_api, tmp_path, monkeypatch):
    engine_api.console_sample_image = FIRST_IMAGE
    origin = "http://127.0.0.1:58000"
    file = tmp_path / "console-admin.json"
    file.write_text(json.dumps({"api_key": "fixture-admin-a"}))
    monkeypatch.setenv("DXSCALE_CONSOLE_ADMIN_CREDENTIAL_FILE", str(file))
    monkeypatch.setenv("DXSCALE_CONSOLE_ORIGIN", origin)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=origin, headers={"Origin": origin},
    ) as browser:
        response_json(await browser.post("/v1/console/session"), 200)
        overview = response_json(await browser.get("/v1/console/overview"), 200)
        assert overview["tenant"]["id"] == WORKSPACE_A["X-DxScale-Expected-Workspace"]
        first = response_json(await browser.post(SAMPLE_DEPLOY, headers=WORKSPACE_A, json={}), 200)
        original_session = response_json(await browser.post("/v1/sessions", headers=WORKSPACE_A, json={}), 201)

        file.write_text(json.dumps({"api_key": "fixture-admin-b"}))
        response_json(await browser.post("/v1/console/session"), 200)
        overview = response_json(await browser.get("/v1/console/overview"), 200)
        assert overview["tenant"]["id"] == WORKSPACE_B["X-DxScale-Expected-Workspace"]
        assert_error(await browser.get(SAMPLES, headers=WORKSPACE_A), 409, "workspace_mismatch")
        for path, payload, headers in (
            (SAMPLE_DEPLOY, {}, WORKSPACE_A),
            ("/v1/sessions", {}, WORKSPACE_A),
            (f"/v1/sessions/{original_session['id']}/runs", {
                "agent_version_id": first["agent_version_id"], "task": TASK,
            }, {**RUN_HEADERS, **WORKSPACE_A}),
        ):
            assert_error(await browser.post(path, headers=headers, json=payload), 409, "workspace_mismatch")
        untouched = response_json(await browser.get(SAMPLES, headers=WORKSPACE_B), 200)
        assert untouched["items"][0]["agent_id"] is None
        assert response_json(await browser.get("/v1/sessions"), 200)["items"] == []
        second = response_json(await browser.post(SAMPLE_DEPLOY, headers=WORKSPACE_B, json={}), 200)
        assert second["agent_version_id"] != first["agent_version_id"]
