"""Compiled console isolation and missing-build behavior."""

import httpx
import pytest
from fastapi import FastAPI

from dxscale.api.console_static import install_console


@pytest.fixture
async def client(tmp_path):
    root = tmp_path / "dist"
    root.mkdir()
    (root / "index.html").write_text("<!doctype html><html><head><title>dxScale</title></head><body></body></html>")
    (root / "assets").mkdir()
    (root / "assets" / "app.js").write_text("console.log('compiled')")
    (tmp_path / "secret.txt").write_text("must-not-be-served")
    (root / "escape.txt").symlink_to(tmp_path / "secret.txt")
    app = FastAPI()
    install_console(app, root)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                base_url="http://test") as client:
        yield client


async def test_root_and_compiled_assets(client):
    assert (await client.get("/")).headers["location"] == "/console/"
    r = await client.get("/console/")
    assert r.status_code == 200 and "dxScale" in r.text
    assert r.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert (await client.get("/console/assets/app.js")).status_code == 200


async def test_browser_route_fallback_and_missing_asset(client):
    assert (await client.get("/console/runs/abc", headers={"Accept": "text/html"})).status_code == 200
    assert (await client.get("/console/assets/missing.js")).status_code == 404
    assert (await client.get("/console/not-a-resource")).status_code == 404


async def test_private_paths_and_symlinks_not_served(client):
    for path in ("/console/escape.txt", "/console/%2e%2e/secret.txt", "/console/.env"):
        r = await client.get(path)
        assert r.status_code == 404
        assert "must-not-be-served" not in r.text


async def test_missing_build_does_not_crash_api(tmp_path):
    app = FastAPI()
    install_console(app, tmp_path / "not-built")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                base_url="http://test") as client:
        r = await client.get("/console/")
        assert r.status_code == 503
        assert r.json()["error"]["code"] == "console_not_built"


async def test_console_csp_permits_only_same_origin_connections(client):
    response = await client.get("/console/")
    assert "connect-src 'self';" in response.headers["content-security-policy"]
    assert "http:" not in response.headers["content-security-policy"]


async def test_owner_mode_is_announced_without_credential_exposure(client, monkeypatch, tmp_path):
    credential = tmp_path / "owner.json"
    credential.write_text('{"api_key":"private-never-in-html"}')
    monkeypatch.setenv("DXSCALE_CONSOLE_ADMIN_CREDENTIAL_FILE", str(credential))
    monkeypatch.setenv("DXSCALE_CONSOLE_ORIGIN", "http://localhost:58001")
    response = await client.get("/console/")
    assert response.status_code == 200
    assert 'name="dxscale-auth" content="local-admin"' in response.text
    assert "private-never-in-html" not in response.text
