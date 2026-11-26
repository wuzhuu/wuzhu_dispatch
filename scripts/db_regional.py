"""Endpoint selection for the retention job's native pymysql connection.

pymysql is kept as the driver (no SQL-manager objects). Only the host choice and
the per-session auto-increment parity are handled here, and both now come from
the endpoint directory (``proxies.db_endpoints`` by ``priority``) instead of a
compiled-in HK/US host list:

  * A connection is pinned to one endpoint for its whole transaction and gets
    SESSION ``auto_increment_increment=2`` with that endpoint's priority rank
    as offset (rank 1 -> 1, rank 2 -> 2).
  * Only transport failures fall through to the next endpoint. Any SQL error is
    raised so a possibly-committed transaction is never replayed elsewhere.

The previous version hardcoded ``HK_HOSTS = {223.254.145.145, mysql.31411414.xyz}``
which stopped matching reality when the writable primary moved to
100.105.186.31 — ``endpoint_of()`` then raised and this job could not run at all.
"""
from __future__ import annotations

import logging
import os
import sys
import time

import pymysql

logger = logging.getLogger(__name__)

CONNECTIVITY_ERRORS = {2002, 2003, 2006, 2013, 2055}
DIRECTORY_PATH = os.environ.get("DB_ENDPOINTS_PATH", "/opt/db-endpoints")

BOOTSTRAP = (
    {"name": "wuzhucloud-hk", "host": "100.105.186.31", "port": 3306, "priority": 10, "id": 1},
    {"name": "svrst", "host": "100.107.56.36", "port": 3306, "priority": 20, "id": 3},
)


def _directory():
    if DIRECTORY_PATH not in sys.path:
        sys.path.insert(0, DIRECTORY_PATH)
    try:
        import db_endpoints  # noqa: PLC0415 - optional dependency by design
        return db_endpoints
    except Exception as exc:  # noqa: BLE001
        logger.warning("endpoint directory unavailable (%s); using bootstrap order",
                       type(exc).__name__)
        return None


_DIRECTORY = _directory()


def endpoints(dataset: str | None = None) -> list[dict]:
    """Endpoints in the order *this host* should try them (nearest first).

    ``offset`` is the endpoint's caller-independent identity rank, so the same
    database gets the same offset on every host.
    """
    if not _DIRECTORY:
        return [{"name": row["name"], "host": row["host"], "port": int(row["port"]),
                 "priority": row["priority"], "offset": rank + 1,
                 "distance_km": None, "local": False}
                for rank, row in enumerate(BOOTSTRAP)]
    return [{"name": row["name"], "host": row["host"], "port": int(row["port"]),
             "priority": row["priority"], "offset": _DIRECTORY.offset_for(row["host"]),
             "distance_km": row.get("distance_km"), "local": bool(row.get("local"))}
            for row in _DIRECTORY.ordered(dataset)]


def increment() -> int:
    """``auto_increment_increment`` — one slot per active peer."""
    return _DIRECTORY.increment() if _DIRECTORY else len(BOOTSTRAP)


def endpoint_of(host: str) -> str:
    probe = (_DIRECTORY.canonical_host(host) if _DIRECTORY
             else (host or "").strip().rstrip(".").lower())
    for row in endpoints():
        if row["host"] == probe:
            return row["name"]
    raise ValueError(f"Unknown physical database endpoint: {host!r}")


def endpoint_order(region: str | None = None) -> tuple[str, ...]:
    rows = endpoints()
    if _DIRECTORY is None and (region or "hk").strip().lower() == "us":
        return tuple(row["name"] for row in reversed(rows))
    return tuple(row["name"] for row in rows)


class EndpointHealth:
    def __init__(self, cooldown: int = 30):
        self.cooldown = cooldown
        self._down: dict[str, float] = {}

    def order(self, region: str | None = None) -> tuple[str, ...]:
        preferred = endpoint_order(region)
        alive = tuple(e for e in preferred if self._down.get(e, 0.0) <= time.monotonic())
        return alive or preferred

    def observe(self, endpoint: str, healthy: bool) -> None:
        if healthy:
            self._down.pop(endpoint, None)
        else:
            self._down[endpoint] = time.monotonic() + self.cooldown


health = EndpointHealth()


def connect():
    """Return a pymysql connection to the first reachable endpoint."""
    settings = _settings()
    last_error: Exception | None = None
    by_name = {row["name"]: row for row in settings["endpoints"]}
    for name in health.order(settings["region"]):
        row = by_name.get(name)
        if row is None:
            continue
        conn = None
        try:
            conn = pymysql.connect(
                host=row["host"],
                port=row["port"],
                user=settings["user"],
                password=settings["password"],
                database=settings["database"],
                charset="utf8mb4",
                autocommit=False,
                connect_timeout=10,
                read_timeout=30,
                write_timeout=30,
            )
            with conn.cursor() as cur:
                cur.execute("SET SESSION auto_increment_increment=%d, "
                            "auto_increment_offset=%d, time_zone='+08:00'"
                            % (increment(), row["offset"]))
            conn.commit()
        except Exception as exc:
            if conn is not None:
                conn.close()
            code = exc.args[0] if exc.args else None
            if not isinstance(exc, pymysql.err.OperationalError) or code not in CONNECTIVITY_ERRORS:
                raise
            health.observe(name, False)
            last_error = exc
            logger.warning("MySQL endpoint %s (%s) unreachable (%s), trying next",
                           name, row["host"], code)
            continue
        health.observe(name, True)
        return conn
    raise last_error or RuntimeError("No reachable MySQL endpoint")


def _settings() -> dict:
    region = os.environ.get("REGION") or os.environ.get("MYSQL_REGION") or "hk"
    return {
        "region": region,
        "endpoints": endpoints(),
        "user": os.environ.get("MYSQL_USER", "root"),
        "password": os.environ.get("MYSQL_PASSWORD", ""),
        "database": os.environ.get("MYSQL_DATABASE", "wuzhu_dispatch"),
    }
