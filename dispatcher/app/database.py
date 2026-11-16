"""Async SQLAlchemy setup — only the dispatcher uses this.

Supports two modes:
  1. DATABASE_URL env var (preferred) — e.g. sqlite+aiosqlite:///test.db
  2. mysql_* fields (fallback) — builds a mysql+asyncmy URL

MySQL connections are regional: HK first with SVRSt as standby for wuzhuCloud
(`MYSQL_REGION=hk`), reversed for US nodes. Each connection is pinned to one
endpoint and gets the endpoint's physical auto-increment parity through a
driver-level `init_command`, so ids stay interleaved (HK odd / US even) without
touching GLOBAL server variables. Only transport failures move a connection to
the other endpoint; a transaction that may have committed is never replayed.
"""
from __future__ import annotations

import logging

from sqlalchemy import URL, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import NullPool

from . import db_regional
from .config import settings

logger = logging.getLogger(__name__)


def _build_url(host: str | None = None) -> str | URL:
    """Return the database URL to use (`host` overrides the configured one)."""
    if settings.database_url:
        if host is None:
            return settings.database_url
        return None  # an explicit DSN is a single endpoint; regional mode is off
    return URL.create(
        "mysql+asyncmy",
        username=settings.mysql_user,
        password=settings.mysql_password,
        host=host or settings.mysql_host,
        port=(settings.mysql_secondary_port if host and host == settings.mysql_secondary_host else settings.mysql_port),
        database=settings.mysql_database,
    )


def _regional_hosts() -> dict[str, str]:
    """Map endpoint name -> host, keeping the configured host's own alias."""
    configured = (settings.mysql_host or "").strip()
    standby = (settings.mysql_secondary_host or "").strip()
    if not standby:
        return {}
    try:
        primary_endpoint = db_regional.endpoint_of(configured)
        standby_endpoint = db_regional.endpoint_of(standby)
    except db_regional.UnknownEndpoint:
        raise
    if primary_endpoint == standby_endpoint:
        raise ValueError("MYSQL_HOST and MYSQL_SECONDARY_HOST resolve to the same endpoint")
    return {primary_endpoint: configured, standby_endpoint: standby}


_REGIONAL_HOSTS = {} if settings.database_url else _regional_hosts()
_REGIONAL = bool(_REGIONAL_HOSTS)


def _asyncmy_connect_args(endpoint: str | None) -> dict:
    args: dict = {"charset": "utf8mb4", "connect_timeout": 8}
    if endpoint:
        # Driver-level session setup: applies to every pooled connection once,
        # before any statement of the transaction runs.
        args["init_command"] = db_regional.session_init_command(endpoint)
    return args


def _create_engine(host: str | None, endpoint: str | None, *, pool: bool):
    url = _build_url(host)
    if isinstance(url, str) and "sqlite" in url:
        return create_async_engine(url, echo=False)
    kwargs: dict = {"echo": False, "connect_args": _asyncmy_connect_args(endpoint),
                    "pool_pre_ping": True, "pool_recycle": 300}
    if pool:
        kwargs.update(pool_size=10, max_overflow=20)
    else:
        kwargs['poolclass'] = NullPool
    return create_async_engine(url, **kwargs)


DATABASE_URL = _build_url()

# SQLite does not support pool_size / max_overflow
_is_sqlite = isinstance(DATABASE_URL, str) and "sqlite" in DATABASE_URL

standby_engine = None
_PRIMARY_ENDPOINT: str | None = None
_STANDBY_ENDPOINT: str | None = None

if _is_sqlite:
    engine = create_async_engine(DATABASE_URL, echo=False)
elif _REGIONAL:
    # The named engine carries the region's first endpoint; the standby engine is
    # used only when a connection attempt fails at the transport level.
    _order = db_regional.endpoint_order(settings.mysql_region)
    _PRIMARY_ENDPOINT = _order[0]
    _STANDBY_ENDPOINT = _order[1]
    engine = _create_engine(_REGIONAL_HOSTS[_PRIMARY_ENDPOINT], _PRIMARY_ENDPOINT, pool=True)
    standby_engine = _create_engine(_REGIONAL_HOSTS[_STANDBY_ENDPOINT], _STANDBY_ENDPOINT, pool=False)
else:
    engine = _create_engine(None, None, pool=True)

async_session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

standby_session_factory = (
    async_sessionmaker(standby_engine, class_=AsyncSession, expire_on_commit=False)
    if standby_engine is not None
    else None
)


class Base(DeclarativeBase):
    pass


def _endpoint_name(active_engine) -> str | None:
    if not _REGIONAL:
        return None
    host = active_engine.url.host
    try:
        return db_regional.endpoint_of(host)
    except db_regional.UnknownEndpoint:  # pragma: no cover - defensive
        return None


def session_factory_for(endpoint: str | None = None):
    """Return the session factory pinned to `endpoint` (None = region default)."""
    if not _REGIONAL:
        return async_session_factory
    endpoint = endpoint or db_regional.health.order(settings.mysql_region)[0]
    if endpoint == _STANDBY_ENDPOINT and standby_session_factory is not None:
        return standby_session_factory
    return async_session_factory


async def open_session():
    """Open an AsyncSession on the first reachable endpoint of this region.

    A transport failure before the session is handed out is the only reason to
    try the standby. Callers own the session and must not retry a failed
    transaction on the other endpoint.
    """
    if not _REGIONAL:
        return async_session_factory()
    last_error: Exception | None = None
    for endpoint in db_regional.health.order(settings.mysql_region):
        factory = session_factory_for(endpoint)
        session = factory()
        try:
            await session.connection()
            await session.rollback()  # Return the original no-active-transaction contract.
        except Exception as exc:  # noqa: BLE001 - classified below
            await session.close()
            if not db_regional._connectivity_error(exc):
                raise
            db_regional.health.observe(endpoint, False)
            last_error = exc
            logger.warning("MySQL endpoint %s unreachable, trying standby", endpoint)
            continue
        db_regional.health.observe(endpoint, True)
        return session
    raise last_error or RuntimeError("No reachable MySQL endpoint")


async def get_db():
    """FastAPI dependency — yields an async DB session."""
    session = await open_session()
    try:
        yield session
    finally:
        await session.close()


async def init_db():
    """Create tables and apply small additive compatibility migrations."""
    session = await open_session()
    try:
        conn = await session.connection()
        await conn.run_sync(Base.metadata.create_all)
        if conn.dialect.name == "mysql":
            # Older deployments created `sessions` before the request-fingerprint
            # fields were added to the ORM model. `create_all()` does not alter
            # existing tables, so ensure those nullable columns exist before the
            # login endpoint tries to insert a session.
            result = await conn.execute(text(
                "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'sessions'"
            ))
            columns = {row[0] for row in result}
            migrations = {
                "ip_address": "VARCHAR(64) NULL",
                "user_agent": "VARCHAR(512) NULL",
            }
            for column, definition in migrations.items():
                if column not in columns:
                    await conn.execute(text(
                        f"ALTER TABLE sessions ADD COLUMN {column} {definition}"
                    ))
        await session.commit()
    finally:
        await session.close()
