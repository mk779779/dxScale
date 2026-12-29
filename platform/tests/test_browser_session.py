"""Local-owner UX never exposes an API key or enables unrelated admin routes."""

import json
import time
from unittest.mock import AsyncMock

import httpx
import pytest

from dxscale.api import browser_session as session
from dxscale.api.main import app
from dxscale.services import auth, registry, runs
from dxscale.services.auth import Principal
from dxscale.services.errors import ServiceError

ORIGIN = "http://localhost:58001"


@pytest.fixture
async def owner(tmp_path, monkeypatch):
    file = tmp_path / "admin.json"
    file.write_text(json.dumps({"api_key": "private-admin-fixture"}))
    monkeypatch.setenv("DXSCALE_CONSOLE_ADMIN_CREDENTIAL_FILE", str(file))
    monkeypatch.setenv("DXSCALE_CONSOLE_ORIGIN", ORIGIN)
    authenticate = AsyncMock(return_value=Principal("tenant-a", frozenset({"admin"})))
    monkeypatch.setattr(auth, "authenticate", authenticate)
    monkeypatch.setattr(runs, "get_run", AsyncMock(return_value={"id": "run", "status": "completed"}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        yield client, authenticate, file


async def bootstrap(client):
    return await client.post("/v1/console/session", headers={"Origin": ORIGIN})


async def test_bootstrap_is_opaque_and_cookie_authenticates_existing_read_routes(owner):
    client, authenticate, _ = owner
    assert (await client.get("/v1/runs/run")).status_code == 401
    response = await bootstrap(client)
    assert response.status_code == 200 and response.json() == {"mode": "local_admin"}
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/v1" in cookie
    assert "private-admin-fixture" not in response.text + cookie
    assert response.headers["cache-control"] == "no-store"
    assert (await client.get("/v1/runs/run")).status_code == 200
    runs.get_run.assert_awaited_once_with("tenant-a", "run")
    authenticate.assert_awaited_with("private-admin-fixture")


async def test_browser_can_deploy_and_launch_with_existing_authorization_checks(owner, monkeypatch):
    client, _, _ = owner
    await bootstrap(client)
    create = AsyncMock(return_value={"id": "agent"})
    monkeypatch.setattr(registry, "create_agent", create)
    assert (await client.post("/v1/agents", json={"name": "agent"}, headers={"Origin": ORIGIN})).status_code == 201
    create.assert_awaited_once_with("tenant-a", "agent")
    assert (await client.post("/v1/agents", json={"name": "agent"})).status_code == 403
    create.assert_awaited_once()


@pytest.mark.parametrize("headers", [
    {}, {"Origin": "https://evil.invalid"},
    {"Origin": ORIGIN, "Host": "evil.invalid:58001"},
    {"Origin": ORIGIN, "Sec-Fetch-Site": "cross-site"},
    {"Origin": ORIGIN, "Sec-Fetch-Site": "same-site"},
])
async def test_untrusted_bootstrap_does_not_read_credentials(owner, headers):
    client, authenticate, _ = owner
    assert (await client.post("/v1/console/session", headers=headers)).status_code == 403
    authenticate.assert_not_awaited()


async def test_cookie_does_not_unlock_key_management_or_other_admin_routes(owner):
    client, _, _ = owner
    await bootstrap(client)
    for path in ["/v1/api-keys", "/readyz", "/v1/operations/metrics"]:
        assert (await client.get(path)).status_code == 401
    assert (await client.post("/v1/api-keys", headers={"Origin": ORIGIN}, json={"roles": ["admin"]})).status_code == 401


async def test_foreign_origin_cannot_use_an_existing_cookie(owner):
    client, _, _ = owner
    await bootstrap(client)
    assert (await client.get("/v1/runs/run", headers={"Origin": "https://evil.invalid"})).status_code == 403
    assert (await client.get("/v1/runs/run", headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403


async def test_revocation_or_nonadmin_role_fails_closed(owner):
    client, authenticate, _ = owner
    await bootstrap(client)
    authenticate.side_effect = ServiceError(401, "invalid_credentials", "Invalid API credentials")
    assert (await client.get("/v1/runs/run")).status_code == 401
    authenticate.side_effect = None
    authenticate.return_value = Principal("tenant-a", frozenset({"viewer"}))
    assert (await bootstrap(client)).status_code == 403


async def test_expiry_tampering_key_rotation_and_disabled_profile(owner, monkeypatch):
    client, _, file = owner
    await bootstrap(client)
    good = client.cookies.get(session.COOKIE)
    client.cookies.clear()
    client.cookies.set(session.COOKIE, good + "bad", domain="console.example.test", path="/v1")
    assert (await client.get("/v1/runs/run")).status_code == 401
    await bootstrap(client)
    file.write_text(json.dumps({"api_key": "rotated-admin-fixture"}))
    assert (await client.get("/v1/runs/run")).status_code == 401
    key = "rotated-admin-fixture"
    value = str(int(time.time()) - 1) + "." + "a" * 32
    client.cookies.clear()
    client.cookies.set(session.COOKIE, value + "." + session.sign(value, key), domain="console.example.test", path="/v1")
    assert (await client.get("/v1/runs/run")).status_code == 401
    monkeypatch.delenv("DXSCALE_CONSOLE_ADMIN_CREDENTIAL_FILE")
    assert (await bootstrap(client)).status_code == 401
    assert (await client.get("/v1/runs/run")).status_code == 401


async def test_bad_file_returns_safe_error_and_bearer_clients_stay_unchanged(owner):
    client, _, file = owner
    file.write_text("not-json-private-data")
    r = await bootstrap(client)
    assert r.status_code == 503 and "private-data" not in r.text
    assert (await client.get("/v1/runs/run", headers={"Authorization": "Bearer existing-key"})).status_code == 200
