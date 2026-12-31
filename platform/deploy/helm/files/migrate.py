"""Serialize metadata migrations and verify the engine image's pinned revision."""

import asyncio
import os

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

# Stable across instances of this chart that might briefly share a database.
MIGRATION_LOCK = 2728882150


async def migrate():
    config = Config("/app/alembic.ini")
    revision = os.environ["DXSCALE_CHART_SCHEMA_REVISION"]
    if ScriptDirectory.from_config(config).get_heads() != [revision]:
        raise RuntimeError("unexpected migration head in the engine image")

    engine = create_async_engine(os.environ["DXSCALE_DATABASE_URL"], poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text("SELECT pg_advisory_xact_lock(:lock)"), {"lock": MIGRATION_LOCK}
            )
            # Alembic's async env runs its own event loop and connects using the same DSN.
            await asyncio.to_thread(command.upgrade, config, revision)
            versions = (await connection.scalars(text("SELECT version_num FROM alembic_version"))).all()
            if versions != [revision]:
                raise RuntimeError("unexpected schema revision")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(migrate())
    except Exception as exc:  # noqa: BLE001 -- redact connection errors.
        raise SystemExit(f"dxScale migration failed ({type(exc).__name__}).") from None
