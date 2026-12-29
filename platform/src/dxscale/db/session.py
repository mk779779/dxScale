"""Process-local async engine; transactions are owned by services."""

from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

_engine: AsyncEngine | None = None
_factory: async_sessionmaker | None = None


def configure_database(url: str) -> async_sessionmaker:
    global _engine, _factory
    _engine = create_async_engine(url, pool_pre_ping=True)
    _factory = async_sessionmaker(_engine, expire_on_commit=False)
    return _factory


def get_session_factory() -> async_sessionmaker:
    if _factory is None:
        from dxscale.settings import get_settings

        configure_database(get_settings().database_url)
    assert _factory is not None
    return _factory


async def dispose_database() -> None:
    global _engine, _factory
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _factory = None
