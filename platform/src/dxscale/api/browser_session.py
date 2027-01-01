"""Opt-in loopback owner sessions, limited to developer-console operations."""

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from dxscale.api.schemas import ServiceFailure
from dxscale.services import auth
from dxscale.services.errors import ServiceError

router = APIRouter(tags=["Console session"])
COOKIE = "dxscale_console_session"
MAX_AGE = 28800
_SECRET = secrets.token_bytes(32)
_ID = r"[A-Za-z0-9_-]{1,128}"
_READ = re.compile(
    rf"/v1/(?:console/(?:overview|samples)|console/runs/{_ID}(?:/artifacts/{_ID}/download)?|"
    rf"agents(?:/{_ID}(?:/versions)?)?|sessions(?:/{_ID})?|"
    rf"runs(?:/{_ID}(?:/events|/artifacts)?)?)"
)
_WRITE = re.compile(
    rf"/v1/(?:agents(?:/{_ID}/versions)?|sessions(?:/{_ID}/runs)?|"
    rf"runs/{_ID}/cancel|console/samples/{_ID}/deploy)"
)
_MANAGE_AGENT = re.compile(rf"/v1/agents/{_ID}")


def configured():
    return bool(os.environ.get("DXSCALE_CONSOLE_ADMIN_CREDENTIAL_FILE")
                and os.environ.get("DXSCALE_CONSOLE_ORIGIN"))


def trusted(request):
    if not configured():
        raise ServiceError(401, "unauthorized", "Authentication required")
    origin = os.environ["DXSCALE_CONSOLE_ORIGIN"].rstrip("/")
    parsed = urlsplit(origin)
    if (parsed.scheme not in {"http", "https"}
            or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
            or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment
            or request.headers.get("host", "").lower() != parsed.netloc.lower()):
        raise ServiceError(403, "console_origin", "Local console origin required")
    supplied = request.headers.get("origin")
    if ((supplied is not None and supplied != origin)
            or (request.method not in {"GET", "HEAD"} and supplied != origin)
            or request.headers.get("sec-fetch-site", "same-origin") not in {"same-origin", "none"}):
        raise ServiceError(403, "console_origin", "Local console origin required")
    return parsed


def _read_key():
    try:
        with Path(os.environ["DXSCALE_CONSOLE_ADMIN_CREDENTIAL_FILE"]).open("rb") as stream:
            data = stream.read(65537)
        if len(data) > 65536:
            raise ValueError
        key = json.loads(data)["api_key"]
        if not isinstance(key, str) or not key or len(key) > 4096 or any(c.isspace() for c in key):
            raise ValueError
    except (OSError, KeyError, TypeError, ValueError):
        raise ServiceError(503, "console_unavailable", "Workspace is unavailable") from None
    return key


async def owner_key():
    key = await asyncio.to_thread(_read_key)
    principal = await auth.authenticate(key)
    if "admin" not in principal.roles:
        raise ServiceError(403, "forbidden", "Admin access required")
    return key


def sign(value, key):
    bound = value + ":" + hashlib.sha256(key.encode()).hexdigest()
    return hmac.new(_SECRET, bound.encode(), hashlib.sha256).hexdigest()


def valid(token, key):
    try:
        expiry, nonce, signature = token.split(".")
        return (len(nonce) == 32 and int(expiry) > time.time()
                and int(expiry) <= time.time() + MAX_AGE + 5
                and hmac.compare_digest(signature, sign(expiry + "." + nonce, key)))
    except (ValueError, TypeError):
        return False


@router.post("/v1/console/session", responses={
    200: {
        "description": "Loopback operator session opened",
        "content": {"application/json": {"schema": {
            "type": "object",
            "required": ["mode"],
            "properties": {"mode": {"type": "string", "const": "local_admin"}},
        }}},
        "headers": {"Set-Cookie": {"schema": {"type": "string"}}},
    },
    401: {"model": ServiceFailure, "description": "Loopback session unavailable or credentials invalid"},
    403: {"model": ServiceFailure, "description": "Origin or workspace admin role denied"},
    503: {"model": ServiceFailure, "description": "Configured workspace credential unavailable"},
})
async def open_session(request: Request):
    """Open the configured workspace's same-origin loopback browser session."""
    parsed = trusted(request)
    key = await owner_key()
    value = str(int(time.time()) + MAX_AGE) + "." + secrets.token_hex(16)
    response = JSONResponse({"mode": "local_admin"}, headers={"Cache-Control": "no-store"})
    response.set_cookie(COOKIE, value + "." + sign(value, key), max_age=MAX_AGE,
                        httponly=True, secure=parsed.scheme == "https",
                        samesite="strict", path="/v1")
    return response


class LocalAdminSession:
    """Adapt an approved browser session to existing bearer/role/tenant checks.

    No network proxying, global auth bypass, API-key lifecycle or arbitrary routes.
    Services without the explicit local-owner configuration behave unchanged.
    """
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not configured():
            return await self.app(scope, receive, send)
        request = Request(scope)
        allowed = ((request.method == "GET" and _READ.fullmatch(scope["path"]))
                   or (request.method == "POST" and _WRITE.fullmatch(scope["path"]))
                   or (request.method in {"PATCH", "DELETE"} and _MANAGE_AGENT.fullmatch(scope["path"])))
        if not allowed or request.headers.get("authorization") or COOKIE not in request.cookies:
            return await self.app(scope, receive, send)
        try:
            trusted(request)
            key = await owner_key()
            if not valid(request.cookies[COOKIE], key):
                raise ServiceError(401, "console_session_expired", "Workspace session expired")
        except ServiceError as exc:
            response = JSONResponse({"error": {"code": exc.code, "message": exc.message}},
                                    status_code=exc.status_code, headers={"Cache-Control": "no-store"})
            return await response(scope, receive, send)
        inner = dict(scope)
        inner["headers"] = [*scope["headers"], (b"authorization", ("Bearer " + key).encode())]
        await self.app(inner, receive, send)
