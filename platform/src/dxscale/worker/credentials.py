"""Worker-only immutable-package credential grants, never workflow inputs."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

from dxscale.contracts.execution import ExecutionRequest

GENERIC_FIELDS = frozenset(
    {
        "OPENROUTER_API_KEY",
        "DATABASE_URL",
        "WREN_READER_PROFILE",
        "OPENROUTER_MODEL",
        "APP_BASE_URL",
        "WREN_ENABLED",
        "DATABASE_SCHEMA",
        "DXSCALE_DEAL_ID",
    }
)


LIFECYCLE_FIELDS = frozenset({"not_before", "expires_at", "revoked"})


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _grant_timestamp(value: object) -> datetime:
    # Require an unambiguous RFC3339 instant, including seconds and a known
    # timezone. Do not coerce numbers, naive local times, or null values.
    if (
        not isinstance(value, str)
        or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)",
            value,
        )
        or value.endswith("-00:00")
    ):
        raise ValueError
    return datetime.fromisoformat(value).astimezone(UTC)


def _validate_lifecycle(grant: dict, clock: Callable[[], datetime]) -> None:
    if "revoked" in grant and type(grant["revoked"]) is not bool:
        raise TypeError
    if grant.get("revoked", False):
        raise ValueError
    start = _grant_timestamp(grant["not_before"]) if "not_before" in grant else None
    end = _grant_timestamp(grant["expires_at"]) if "expires_at" in grant else None
    if start is not None and end is not None and start >= end:
        raise ValueError
    if start is not None or end is not None:
        now = clock()
        if not isinstance(now, datetime) or now.utcoffset() is None:
            raise ValueError
        if (start is not None and now < start) or (end is not None and now >= end):
            raise ValueError


def load_generic_grant(
    path: Path, request: ExecutionRequest, *, clock: Callable[[], datetime] | None = None
) -> dict[str, str]:
    """Configured broker is authoritative: unknown/mismatched scopes never fall back."""
    try:
        # Read one bounded snapshot through a fresh descriptor each time. Atomic
        # replacement affects future resolutions; no stat/read race or cache.
        with path.open("rb") as stream:
            data = stream.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ValueError
        grants = json.loads(data, object_pairs_hook=_unique_object)
        if not isinstance(grants, dict):
            raise TypeError
        grant = grants.get(request.tenant_id)
        required = {"image", "agent_version_id", "values"}
        if (
            not isinstance(grant, dict)
            or not required <= grant.keys()
            or set(grant) - required - LIFECYCLE_FIELDS
        ):
            raise ValueError
        _validate_lifecycle(grant, _utc_now if clock is None else clock)
        if not isinstance(grant["image"], str) or not re.fullmatch(
            r"[^\s@]+@sha256:[a-f0-9]{64}", grant["image"]
        ):
            raise ValueError
        if grant["image"] != request.image or grant["agent_version_id"] != request.agent_version_id:
            raise ValueError
        values = grant["values"]
        if (
            not isinstance(values, dict)
            or set(values) - GENERIC_FIELDS
            or any(
                not isinstance(value, str) or len(value.encode()) > 65536 or "\0" in value
                for value in values.values()
            )
        ):
            raise ValueError
        if "DATABASE_URL" in values:
            dsn = values["DATABASE_URL"]
            if not dsn.startswith(("postgresql://", "postgres://")) or any(
                c.isspace() for c in dsn
            ):
                raise ValueError
            parsed = urlsplit(dsn)
            if (
                not parsed.hostname
                or not parsed.username
                or not unquote(parsed.username).strip()
                or parsed.fragment
            ):
                raise ValueError
            if not re.fullmatch(r"[A-Za-z0-9_.:-]+", parsed.hostname) or any(
                c.isspace() or not c.isprintable() for c in unquote(parsed.username)
            ):
                raise ValueError
            # Validate the optional port and prevent libpq query overrides from
            # moving authentication outside the userinfo handled by redaction.
            if parsed.port is not None and not 1 <= parsed.port <= 65535:
                raise ValueError
            if any(
                name.lower()
                in {"password", "passfile", "service", "user", "host", "hostaddr", "port", "dbname"}
                for name, _value in parse_qsl(parsed.query)
            ):
                raise ValueError
        return dict(values)
    except (OSError, ValueError, TypeError, OverflowError):
        # Neither paths nor supplied grant/credential values belong in activity errors.
        raise RuntimeError("generic_credential_grant_unavailable") from None


async def request_credentials(request: ExecutionRequest) -> dict[str, str]:
    path = os.environ.get("DXSCALE_GENERIC_CREDENTIALS_FILE")
    if path:
        return load_generic_grant(Path(path), request)
    # Import lazily to preserve the existing tenant-provider callback unchanged.
    from dxscale.worker.main import credentials

    return await credentials(request.tenant_id)
