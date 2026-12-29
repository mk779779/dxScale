"""Defensive projection redaction for explicitly named workload secrets."""

from __future__ import annotations

import json
from urllib.parse import unquote, urlsplit

SECRET_FIELDS = {"OPENROUTER_API_KEY", "DATABASE_URL", "WREN_READER_PROFILE"}
NESTED_SECRET_FIELDS = {
    "password",
    "token",
    "secret",
    "api_key",
    "access_key",
    "dsn",
    "connection_url",
}


def workload_secrets(grant: dict[str, str]) -> tuple[str, ...]:
    secrets = {value for name, value in grant.items() if name in SECRET_FIELDS and value}
    dsn = grant.get("DATABASE_URL")
    if dsn:
        try:
            password = urlsplit(dsn).password
            if password:
                secrets.add(password)
                secrets.add(unquote(password))
        except ValueError:
            pass
    profile = grant.get("WREN_READER_PROFILE")
    if profile:

        def collect(value):
            if isinstance(value, dict):
                for name, nested in value.items():
                    if name.lower() in NESTED_SECRET_FIELDS and isinstance(nested, str) and nested:
                        secrets.add(nested)
                    else:
                        collect(nested)
            elif isinstance(value, list):
                for nested in value:
                    collect(nested)

        try:
            collect(json.loads(profile))
        except (ValueError, TypeError):
            pass
    return tuple(sorted(secrets, key=len, reverse=True))


def redact_projection(value, secrets: tuple[str, ...]):
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "[REDACTED]")
        return value
    if isinstance(value, dict):
        return {
            redact_projection(key, secrets): redact_projection(item, secrets)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_projection(item, secrets) for item in value]
    return value
