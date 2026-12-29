"""Immutable capability publication contracts; local fakes and SQLite only."""

from types import SimpleNamespace

import pytest
import pytest_asyncio
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from dxscale.api.schemas import VersionCreate
from dxscale.cli.manifest import Manifest
from dxscale.contracts.capabilities import COMPLETED_TURN_HISTORY
from dxscale.db.models import Agent, AgentVersion, Base, Tenant
from dxscale.services import registry
from dxscale.services.errors import ServiceError

IMAGE = "approved/agent@sha256:" + "a" * 64
BAD = [
    None,
    "completed-turn-history-v1",
    {},
    ["unknown"],
    [COMPLETED_TURN_HISTORY, COMPLETED_TURN_HISTORY],
    [True],
    [42],
    [[COMPLETED_TURN_HISTORY]],
]


@pytest.mark.parametrize("value", BAD)
def test_cli_and_api_reject_malformed_or_unsupported_capability_lists(value):
    with pytest.raises(ValidationError):
        Manifest(schema_version=1, name="agent", image=IMAGE, capabilities=value)
    with pytest.raises(ValidationError):
        VersionCreate(image=IMAGE, entrypoint=["agent"], manifest={"capabilities": value})


@pytest.mark.parametrize("value", BAD)
async def test_direct_publication_rejects_bad_capabilities_before_db_or_policy_access(
    value, monkeypatch
):
    monkeypatch.setattr(
        registry, "get_session_factory", lambda: pytest.fail("invalid capabilities cannot reach DB")
    )
    monkeypatch.setattr(
        registry,
        "get_settings",
        lambda: pytest.fail("invalid capabilities cannot reach image policy"),
    )
    with pytest.raises(ServiceError) as exc:
        await registry.publish_version(
            "tenant", "agent", IMAGE, ["agent"], [], manifest={"capabilities": value}
        )
    assert exc.value.status_code == 422
    assert exc.value.code == "invalid_capabilities"


def test_cli_typed_capability_roundtrip_is_inside_immutable_manifest():
    opted = Manifest(
        schema_version=1, name="agent", image=IMAGE, capabilities=[COMPLETED_TURN_HISTORY]
    )
    payload = opted.version_payload()
    assert "capabilities" not in {key for key in payload if key != "manifest"}
    assert VersionCreate.model_validate(payload).manifest["capabilities"] == [
        COMPLETED_TURN_HISTORY
    ]
    assert Manifest(schema_version=1, name="agent", image=IMAGE).capabilities == []
    assert VersionCreate(image=IMAGE, entrypoint=["agent"]).manifest == {}


@pytest_asyncio.fixture
async def store(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'capabilities.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(registry, "get_session_factory", lambda: factory)
    monkeypatch.setattr(
        registry, "get_settings", lambda: SimpleNamespace(approved_agent_images=[IMAGE])
    )
    async with factory() as db, db.begin():
        db.add(Tenant(id="tenant", name="tenant"))
        await db.flush()
        db.add(Agent(id="agent", tenant_id="tenant", name="agent"))
    yield factory
    await engine.dispose()


async def test_capability_is_saved_by_server_publication_and_legacy_remains_absent(store):
    version = await registry.publish_version(
        "tenant", "agent", IMAGE, ["agent"], [], manifest={"capabilities": [COMPLETED_TURN_HISTORY]}
    )
    legacy = await registry.publish_version("tenant", "agent", IMAGE, ["agent"], [])
    async with store() as db:
        opted = await db.get(AgentVersion, version["id"])
        old = await db.get(AgentVersion, legacy["id"])
        assert opted.manifest["capabilities"] == [COMPLETED_TURN_HISTORY]
        assert old.manifest == {}


@pytest.mark.parametrize("value", [[], "manifest", 42, False])
async def test_direct_publication_requires_manifest_object(value):
    with pytest.raises(ServiceError) as exc:
        await registry.publish_version("tenant", "agent", IMAGE, ["agent"], [], manifest=value)
    assert exc.value.status_code == 422 and exc.value.code == "invalid_manifest"
