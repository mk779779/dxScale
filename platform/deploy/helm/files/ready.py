"""Read-only readiness checks using the engine's configured dependency clients."""

import asyncio
import os
import sys
from urllib.request import urlopen

from sqlalchemy import text

from dxscale.api.operations import probe_s3, probe_temporal
from dxscale.db.session import get_session_factory


async def database_ready():
    async with get_session_factory()() as session:
        revisions = (await session.scalars(text("SELECT version_num FROM alembic_version"))).all()
    return revisions == [os.environ["DXSCALE_CHART_SCHEMA_REVISION"]]


def http_ready():
    with urlopen("http://127.0.0.1:8000/livez", timeout=2) as response:
        return response.status == 200


async def ready(role):
    checks = [database_ready(), probe_temporal()]
    if role in {"api", "worker"}:
        checks.append(probe_s3())
    if role == "api":
        checks.append(asyncio.to_thread(http_ready))
    async with asyncio.timeout(5):
        return all(await asyncio.gather(*checks))


if __name__ == "__main__":
    try:
        healthy = asyncio.run(ready(sys.argv[1]))
    except Exception:  # noqa: BLE001 -- redact connection errors.
        healthy = False
    if not healthy:
        sys.exit("dxScale readiness check failed.")
