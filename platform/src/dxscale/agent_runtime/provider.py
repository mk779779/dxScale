"""Explicit provider boundary shared by worker grants and the container adapter."""

from __future__ import annotations

import re

OPENROUTER_BASE_URL = "https://openrouter.ai/api"
PROVIDER_FIELDS = {
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_MODEL",
}
CREDENTIAL_FIELDS = PROVIDER_FIELDS | {"DXSCALE_SQL_DSN", "DXSCALE_SQL_TABLES"}


def provider_environment(credentials: dict[str, str]) -> dict[str, str]:
    """Return only verified provider fields; errors never contain supplied values."""
    if (
        not isinstance(credentials, dict)
        or set(credentials) - CREDENTIAL_FIELDS
        or any(not isinstance(value, str) for value in credentials.values())
    ):
        raise ValueError("invalid_credential_grant")
    gateway = "ANTHROPIC_BASE_URL" in credentials or "ANTHROPIC_AUTH_TOKEN" in credentials
    if gateway:
        if credentials.get("ANTHROPIC_BASE_URL") != OPENROUTER_BASE_URL:
            raise ValueError("unsupported_provider_endpoint")
        if credentials.get("ANTHROPIC_API_KEY") != "":
            raise ValueError("mixed_or_missing_provider_auth")
        token = credentials.get("ANTHROPIC_AUTH_TOKEN", "")
        if not token or len(token) > 4096 or any(c.isspace() or not c.isprintable() for c in token):
            raise ValueError("missing_or_invalid_provider_token")
        model = credentials.get("ANTHROPIC_MODEL", "")
        if not re.fullmatch(
            r"[a-z0-9][a-z0-9._-]{0,63}/[A-Za-z0-9][A-Za-z0-9._-]{0,127}(?::free)?", model
        ) or (model.startswith("openrouter/") or "latest" in model.lower()):
            raise ValueError("explicit_provider_model_required")
        return {key: credentials[key] for key in PROVIDER_FIELDS}
    key = credentials.get("ANTHROPIC_API_KEY")
    if not key or len(key) > 4096 or any(c.isspace() or not c.isprintable() for c in key):
        raise ValueError("model_credential_unavailable")
    # Explicit overrides prevent image-level gateway/auth settings from changing
    # the direct-provider path when the SDK merges subprocess environment.
    env = {
        "ANTHROPIC_API_KEY": key,
        "ANTHROPIC_AUTH_TOKEN": "",
        "ANTHROPIC_BASE_URL": "https://api.anthropic.com",
        "ANTHROPIC_MODEL": "",
    }
    if "ANTHROPIC_MODEL" in credentials:
        model = credentials["ANTHROPIC_MODEL"]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,191}", model):
            raise ValueError("invalid_provider_model")
        env["ANTHROPIC_MODEL"] = model
    return env
