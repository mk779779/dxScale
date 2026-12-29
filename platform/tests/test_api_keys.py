"""Isolated local key lifecycle tests; never read/change configured live keys."""

from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from dxscale.api.main import app
from dxscale.db.models import APIKey, Base, Tenant
from dxscale.services import api_keys, auth
from dxscale.services.auth import Principal, hash_key
from dxscale.services.errors import ServiceError

ADMIN = {"Authorization": "Bearer test-admin-a"}
RUNNER = {"Authorization": "Bearer test-runner-a"}
OTHER = {"Authorization": "Bearer test-admin-b"}


@pytest_asyncio.fixture
async def store(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'keys.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(auth, "get_session_factory", lambda: factory)
    monkeypatch.setattr(api_keys, "get_session_factory", lambda: factory)
    async with factory() as db, db.begin():
        db.add_all([Tenant(id="tenant-a", name="A"), Tenant(id="tenant-b", name="B")])
        await db.flush()
        db.add_all(
            [
                APIKey(
                    id="admin-a",
                    tenant_id="tenant-a",
                    roles=["admin"],
                    key_hash=hash_key("test-admin-a"),
                ),
                APIKey(
                    id="runner-a",
                    tenant_id="tenant-a",
                    roles=["runner"],
                    key_hash=hash_key("test-runner-a"),
                ),
                APIKey(
                    id="admin-b",
                    tenant_id="tenant-b",
                    roles=["admin"],
                    key_hash=hash_key("test-admin-b"),
                ),
            ]
        )
    yield factory
    await engine.dispose()


@pytest_asyncio.fixture
async def client(store):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


@pytest.mark.parametrize(
    "method,path",
    [("GET", "/v1/api-keys"), ("POST", "/v1/api-keys"), ("POST", "/v1/api-keys/runner-a/revoke")],
)
async def test_every_key_route_requires_existing_tenant_admin(client, method, path):
    kwargs = {"json": {"roles": ["viewer"]}} if path == "/v1/api-keys" and method == "POST" else {}
    response = await client.request(method, path, **kwargs)
    assert response.status_code == 401
    response = await client.request(method, path, headers=RUNNER, **kwargs)
    assert response.status_code == 403


async def test_issue_returns_once_never_stores_or_lists_plaintext(client, store):
    response = await client.post(
        "/v1/api-keys", headers=ADMIN, json={"roles": ["runner", "viewer"]}
    )
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"
    issued = response.json()
    plaintext = issued["api_key"]
    assert plaintext.startswith("dxs_") and len(plaintext) >= 45
    principal = await auth.authenticate(plaintext)
    assert principal.tenant_id == "tenant-a"
    assert principal.key_id == issued["key_id"]
    assert principal.roles == frozenset({"runner", "viewer"})
    async with store() as db:
        key = await db.get(APIKey, issued["key_id"])
        assert key.key_hash == hash_key(plaintext)
        persisted = repr(
            [dict(row) for row in (await db.execute(select(APIKey.__table__))).mappings()]
        )
        assert plaintext not in persisted
    listed = await client.get("/v1/api-keys", headers=ADMIN)
    assert listed.status_code == 200
    assert listed.headers["cache-control"] == "no-store"
    assert plaintext not in listed.text and issued["key_id"] in listed.text
    assert "key_hash" not in listed.text and "api_key" not in listed.text
    assert hash_key(plaintext) not in listed.text
    assert all(set(row) == {"key_id", "roles", "revoked"} for row in listed.json()["keys"])


async def test_list_and_revoke_cannot_cross_tenant_boundary(client):
    listed = (await client.get("/v1/api-keys?tenant_id=tenant-b", headers=ADMIN)).json()
    assert {row["key_id"] for row in listed["keys"]} == {"admin-a", "runner-a"}
    for target in ("admin-b", "does-not-exist"):
        response = await client.post(f"/v1/api-keys/{target}/revoke", headers=ADMIN)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"
    other = await client.get("/v1/api-keys", headers=OTHER)
    assert [row["key_id"] for row in other.json()["keys"]] == ["admin-b"]
    assert (await auth.authenticate("test-admin-b")).tenant_id == "tenant-b"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"roles": []},
        {"roles": ["superadmin"]},
        {"roles": ["operator"]},
        {"roles": ["viewer"], "tenant_id": "tenant-b"},
        {"roles": ["viewer"], "api_key": "chosen-token"},
    ],
)
async def test_issuance_requires_explicit_supported_roles_and_forbids_overrides(client, body):
    response = await client.post("/v1/api-keys", headers=ADMIN, json=body)
    assert response.status_code == 422


async def test_last_admin_protection_ignores_other_tenant_admin(client):
    response = await client.post("/v1/api-keys/admin-a/revoke", headers=ADMIN)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "last_admin_key"
    assert (await auth.authenticate("test-admin-a")).key_id == "admin-a"


async def test_rotation_overlap_then_self_revoke_immediately_rejects_auth(client):
    new = (await client.post("/v1/api-keys", headers=ADMIN, json={"roles": ["admin"]})).json()
    new_headers = {"Authorization": f"Bearer {new['api_key']}"}
    assert (await client.get("/v1/api-keys", headers=ADMIN)).status_code == 200
    assert (await client.get("/v1/api-keys", headers=new_headers)).status_code == 200
    response = await client.post("/v1/api-keys/admin-a/revoke", headers=ADMIN)
    assert response.status_code == 200 and response.json()["revoked"] is True
    assert "api_key" not in response.json()
    assert (await client.get("/v1/api-keys", headers=ADMIN)).status_code == 401
    assert (await client.get("/v1/api-keys", headers=new_headers)).status_code == 200
    assert (
        await client.post(f"/v1/api-keys/{new['key_id']}/revoke", headers=new_headers)
    ).status_code == 409


async def test_revocation_is_idempotent_and_rejects_token_next_authentication(client):
    first = await client.post("/v1/api-keys/runner-a/revoke", headers=ADMIN)
    second = await client.post("/v1/api-keys/runner-a/revoke", headers=ADMIN)
    assert first.json() == second.json()
    assert second.status_code == 200
    with pytest.raises(ServiceError) as exc:
        await auth.authenticate("test-runner-a")
    assert exc.value.status_code == 401


async def test_active_key_cap_and_revocation_releases_capacity(client, monkeypatch):
    monkeypatch.setattr(api_keys, "MAX_ACTIVE_KEYS", 3)
    assert (
        await client.post("/v1/api-keys", headers=ADMIN, json={"roles": ["viewer"]})
    ).status_code == 201
    limited = await client.post("/v1/api-keys", headers=ADMIN, json={"roles": ["viewer"]})
    assert limited.status_code == 409
    assert limited.json()["error"]["code"] == "active_key_limit"
    assert (await client.post("/v1/api-keys/runner-a/revoke", headers=ADMIN)).status_code == 200
    assert (
        await client.post("/v1/api-keys", headers=ADMIN, json={"roles": ["viewer"]})
    ).status_code == 201


async def test_service_authorization_rechecks_actor_and_rejects_stale_context(store):
    runner = await auth.authenticate("test-runner-a")
    with pytest.raises(ServiceError) as exc:
        await api_keys.issue_key(runner, ["admin"])
    assert exc.value.status_code == 403
    forged = Principal(runner.tenant_id, frozenset({"admin"}), key_id=runner.key_id)
    with pytest.raises(ServiceError) as exc:
        await api_keys.issue_key(forged, ["admin"])
    assert exc.value.status_code == 403
    actor = await auth.authenticate("test-admin-a")
    await api_keys.issue_key(actor, ["admin"])
    await api_keys.revoke_key(actor, actor.key_id)
    with pytest.raises(ServiceError) as exc:
        await api_keys.issue_key(actor, ["viewer"])
    assert exc.value.status_code == 401
    with pytest.raises(ServiceError):
        await api_keys.issue_key(Principal("tenant-a", frozenset({"admin"})), ["viewer"])


async def test_service_role_taxonomy_cannot_be_bypassed(store):
    actor = await auth.authenticate("test-admin-a")
    for roles in ([], ["root"], ["viewer", 1], "admin", {"admin"}):
        with pytest.raises(ServiceError) as exc:
            await api_keys.issue_key(actor, roles)
        assert exc.value.status_code == 422


async def test_list_pagination_keeps_scope_and_safe_metadata(client, monkeypatch):
    monkeypatch.setattr(api_keys, "PAGE_SIZE", 1)
    page1 = (await client.get("/v1/api-keys", headers=ADMIN)).json()
    assert page1["keys"][0]["key_id"] == "admin-a"
    assert page1["next_cursor"] == "admin-a"
    page2 = (
        await client.get("/v1/api-keys", headers=ADMIN, params={"after": page1["next_cursor"]})
    ).json()
    assert page2["keys"][0]["key_id"] == "runner-a"
    assert page2["next_cursor"] is None


async def test_no_token_generated_for_rejected_actor_or_capacity(store, monkeypatch):
    generate = AsyncMock()
    # A synchronous guard deliberately fails if reached; denied operations never
    # generate credential material or insert a key.
    monkeypatch.setattr(api_keys.secrets, "token_urlsafe", generate)
    actor = await auth.authenticate("test-admin-a")
    monkeypatch.setattr(api_keys, "MAX_ACTIVE_KEYS", 2)
    with pytest.raises(ServiceError):
        await api_keys.issue_key(actor, ["viewer"])
    generate.assert_not_called()
