"""Async SQLAlchemy setup — only the dispatcher uses this.

Supports two modes:
  1. DATABASE_URL env var (preferred for tests/dev) — e.g. sqlite+aiosqlite:///test.db
  2. Directory mode (production) — one engine per endpoint listed in
     ``proxies.db_endpoints``, tried in ``priority`` order.

**Why directories instead of two env hosts.** The previous version pinned exactly
two endpoints from ``MYSQL_HOST`` / ``MYSQL_SECONDARY_HOST`` and their order came
from ``MYSQL_REGION``. Changing the primary therefore meant editing ``.env`` and
restarting every service on every host. Now the order comes from the database
itself, refreshed every 5 minutes by ``db-endpoints-refresh.timer``:

    db_endpoints.priority ASC  ->  connection order
    priority rank (1-based)    ->  auto_increment_offset for that endpoint

Each connection is pinned to one endpoint and gets its parity through a
driver-level ``init_command``, so ids stay interleaved (rank 1 odd, rank 2 even)
without touching GLOBAL server variables. Only transport failures move a
connection to the next endpoint; a transaction that may have committed is never
replayed elsewhere.
"""
from __future__ import annotations

import logging
import threading

from sqlalchemy import URL, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import NullPool

from . import db_regional
from .config import settings

logger = logging.getLogger(__name__)


def _build_url(host: str | None = None, port: int | None = None) -> str | URL | None:
    """Return the database URL to use (`host`/`port` override the configured one)."""
    if settings.database_url:
        if host is None:
            return settings.database_url
        return None  # an explicit DSN is a single endpoint; directory mode is off
    return URL.create(
        "mysql+asyncmy",
        username=settings.mysql_user,
        password=settings.mysql_password,
        host=host or settings.mysql_host,
        port=port or settings.mysql_port,
        database=settings.mysql_database,
    )


def _asyncmy_connect_args(endpoint: str | None) -> dict:
    args: dict = {"charset": "utf8mb4", "connect_timeout": 8}
    if endpoint:
        # Driver-level session setup: applies to every pooled connection once,
        # before any statement of the transaction runs.
        args["init_command"] = db_regional.session_init_command(endpoint)
    return args


def _create_engine(host: str | None, port: int | None, endpoint: str | None, *,
                   pool: bool, pooled_primary: bool = False):
    url = _build_url(host, port)
    if url is None:
        raise RuntimeError("no database URL: an explicit DSN cannot be used with a host override")
    if isinstance(url, str) and "sqlite" in url:
        return create_async_engine(url, echo=False)
    kwargs: dict = {"echo": False, "connect_args": _asyncmy_connect_args(endpoint),
                    "pool_pre_ping": True, "pool_recycle": 300}
    if pool:
        kwargs.update(pool_size=10, max_overflow=20)
    else:
        kwargs["poolclass"] = NullPool
    return create_async_engine(url, **kwargs)


DATABASE_URL = _build_url()
_is_sqlite = isinstance(DATABASE_URL, str) and "sqlite" in DATABASE_URL
_DIRECTORY_MODE = not settings.database_url and not _is_sqlite

# endpoint name -> (engine, session factory, host, port)
_ENGINES: dict[str, dict] = {}
_ENGINE_LOCK = threading.Lock()


def _register(row: dict) -> dict:
    """Create (or reuse) the engine for one directory endpoint."""
    name = row["name"]
    key = f"{row['host']}:{row['port']}"
    entry = _ENGINES.get(name)
    if entry and entry["key"] == key:
        return entry
    if entry:  # host/port changed: retire the old engine
        engines_to_dispose.append(entry["engine"])
    engine = _create_engine(row["host"], row["port"], name, pool=False)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    entry = {"key": key, "engine": engine, "factory": factory,
             "host": row["host"], "port": row["port"]}
    _ENGINES[name] = entry
    return entry


engines_to_dispose: list = []


def _sync_engines() -> None:
    """Reconcile engines with the current directory (adds new, retires gone)."""
    with _ENGINE_LOCK:
        live = {row["name"] for row in db_regional.endpoints()}
        for stale in [name for name in _ENGINES if name not in live]:
            engines_to_dispose.append(_ENGINES.pop(stale)["engine"])
        for row in db_regional.endpoints():
            _register(row)


if _is_sqlite:
    engine = create_async_engine(DATABASE_URL, echo=False)
    async_session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    standby_engine = None
    standby_session_factory = None
elif _DIRECTORY_MODE:
    _sync_engines()
    _first = db_regional.endpoints()[0]["name"]
    # The default engine carries the highest-priority endpoint.
    engine = _ENGINES[_first]["engine"]
    async_session_factory = _ENGINES[_first]["factory"]
    standby_engine = None
    standby_session_factory = None
else:
    engine = _create_engine(None, None, None, pool=True)
    async_session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    standby_engine = None
    standby_session_factory = None


class Base(DeclarativeBase):
    pass


def _endpoint_name(active_engine) -> str | None:
    if not _DIRECTORY_MODE:
        return None
    host = getattr(active_engine.url, "host", None)
    if host is None:
        return None
    try:
        return db_regional.endpoint_of(host)
    except db_regional.UnknownEndpoint:  # pragma: no cover - defensive
        return None


def session_factory_for(endpoint: str | None = None):
    """Return the session factory pinned to `endpoint` (None = highest priority)."""
    if not _DIRECTORY_MODE:
        return async_session_factory
    _sync_engines()
    name = endpoint or db_regional.health.order(settings.mysql_region)[0]
    entry = _ENGINES.get(name)
    if entry is None:
        raise RuntimeError(f"endpoint {name!r} is not in the database directory")
    return entry["factory"]


async def open_session():
    """Open an AsyncSession on the first reachable endpoint of the directory.

    A transport failure before the session is handed out is the only reason to
    try the next endpoint. Callers own the session and must not retry a failed
    transaction on another endpoint.
    """
    if not _DIRECTORY_MODE:
        return async_session_factory()
    last_error: Exception | None = None
    for name in db_regional.health.order(settings.mysql_region):
        factory = session_factory_for(name)
        session = factory()
        try:
            await session.connection()
            await session.rollback()  # Return the original no-active-transaction contract.
        except Exception as exc:  # noqa: BLE001 - classified below
            await session.close()
            if not db_regional._connectivity_error(exc):
                raise
            db_regional.health.observe(name, False)
            last_error = exc
            logger.warning("MySQL endpoint %s unreachable, trying next", name)
            continue
        db_regional.health.observe(name, True)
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
