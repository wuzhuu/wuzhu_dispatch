"""Async SQLAlchemy setup backed by the signed SQL-manager directory."""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from sql_manager_client import create_service_async_engine

SERVICE_DATABASE = "wuzhu_dispatch"


class Base(DeclarativeBase):
    pass


# The signed three-member directory and the unit's LoadCredential JSON are the
# only production routing source. No explicit DSN or endpoint override exists.
engine = create_service_async_engine(
    SERVICE_DATABASE,
    pool_size=3,
    max_overflow=3,
    pool_timeout=5,
    pool_recycle=120,
    pool_use_lifo=True,
)

async_session_factory = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)

# Retained for callers that imported these names during the regional rollout.
standby_engine = None
standby_session_factory = None


def session_factory_for(endpoint: str | None = None):
    """Return the routed factory; physical endpoint pinning is not supported."""
    if endpoint is not None:
        raise ValueError("SQL-manager routing does not support endpoint pinning")
    return async_session_factory


async def open_session():
    """Open an AsyncSession on a verified writable SQL-manager endpoint."""
    return async_session_factory()


async def get_db():
    """FastAPI dependency - yields an async DB session."""
    async with async_session_factory() as session:
        yield session


async def database_health() -> dict:
    """Return a lightweight database and pool health snapshot."""
    async with async_session_factory() as session:
        await session.execute(text("SELECT 1"))
    return {"status": "ok", "pool": engine.pool.status()}


async def close_db() -> None:
    """Close all pooled database connections during application shutdown."""
    await engine.dispose()


async def init_db():
    """Create tables and apply small additive compatibility migrations."""
    session = await open_session()
    try:
        conn = await session.connection()
        await conn.run_sync(Base.metadata.create_all)
        if conn.dialect.name == "mysql":
            result = await conn.execute(
                text(
                    "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'sessions'"
                )
            )
            columns = {row[0] for row in result}
            migrations = {
                "ip_address": "VARCHAR(64) NULL",
                "user_agent": "VARCHAR(512) NULL",
            }
            for column, definition in migrations.items():
                if column not in columns:
                    await conn.execute(
                        text(f"ALTER TABLE sessions ADD COLUMN {column} {definition}")
                    )
        await session.commit()
    finally:
        await session.close()
